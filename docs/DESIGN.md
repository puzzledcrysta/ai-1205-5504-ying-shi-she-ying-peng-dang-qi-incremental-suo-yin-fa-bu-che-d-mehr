# 系统设计文档 · 影视摄影棚档期增量索引发布与撤档回滚（`studio_bay_index`）

## 1. 系统定位与架构概览

- **领域**：AI/ML - 搜索与推荐
- **核心机制**：接入摄影棚档期流并执行半开区间 `[start_utc, end_utc)` 撞期校验与 `as_of_utc` 未来档期防穿越屏蔽；围绕层高、电力、隔音与天幕构建不可变倒排段并结合位图墓碑及合并压缩消除撤档；通过 SQLite WAL 乐观锁切换活跃世代指针，支持置景超时半开窗自动撤档回滚及 SHA-256 凭证签发；检索阶段采用 BM25 与吊装适配打分、稳定 Softmax、零命中 MRR/NDCG 防除零守护以及 `batch=1` 与 `batch=N` 不变性，并由世代 `config_hash` 联动刷新三下游模块缓存。
- **使用场景**：制片组摄影棚空档实时检索、置景超时自动撤档回滚与活跃索引视图对账。
- **业务对象与输出**：对象：制片组摄影棚空档变更流与层高电力倒排索引段；结果：原子可租棚期活跃索引视图与置景超时撤档回滚凭证
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `bay_event_ingestor` | 半开档期区间撞期校验与 `as_of_utc` 未来档期防穿越过滤 | 模块门面 `service.py` | `src/studio_bay_index/bay_event_ingestor/contracts.py` `src/studio_bay_index/bay_event_ingestor/slot_stream.py` `src/studio_bay_index/bay_event_ingestor/service.py` | `tests/test_bay_event_ingestor.py` |
| `rigging_seg_builder` | 层高/电力/NC/天幕倒排索引段构建与世代绑定段缓存 | 模块门面 `service.py` | `src/studio_bay_index/rigging_seg_builder/contracts.py` `src/studio_bay_index/rigging_seg_builder/inverted_segment.py` `src/studio_bay_index/rigging_seg_builder/service.py` | `tests/test_rigging_seg_builder.py` |
| `bay_tombstone_gc` | 档期位图墓碑标记、活跃文档过滤与防复活段合并压缩 | 模块门面 `service.py` | `src/studio_bay_index/bay_tombstone_gc/contracts.py` `src/studio_bay_index/bay_tombstone_gc/tombstone_compactor.py` `src/studio_bay_index/bay_tombstone_gc/service.py` | `tests/test_bay_tombstone_gc.py` |
| `stage_epoch_pointer` | SQLite WAL 乐观锁世代指针原子切换、回滚与 `config_hash` 广播 | 模块门面 `service.py` | `src/studio_bay_index/stage_epoch_pointer/contracts.py` `src/studio_bay_index/stage_epoch_pointer/epoch_pointer_store.py` `src/studio_bay_index/stage_epoch_pointer/service.py` | `tests/test_stage_epoch_pointer.py` |
| `shoot_slot_retriever` | BM25+吊装适配检索、稳定 `softmax`、零命中 MRR/NDCG 保护与批大小不变性 | 模块门面 `service.py` | `src/studio_bay_index/shoot_slot_retriever/contracts.py` `src/studio_bay_index/shoot_slot_retriever/slot_bm25_ranker.py` `src/studio_bay_index/shoot_slot_retriever/service.py` | `tests/test_shoot_slot_retriever.py` |
| `hold_rollback_ctrl` | 半开置景超时窗检测、撤档标记墓碑、世代回滚与凭证持久化 | 模块门面 `service.py` | `src/studio_bay_index/hold_rollback_ctrl/contracts.py` `src/studio_bay_index/hold_rollback_ctrl/rollback_manager.py` `src/studio_bay_index/hold_rollback_ctrl/service.py` | `tests/test_hold_rollback_ctrl.py` |
| `bay_index_reconciler` | 活跃索引视图与 WAL 档期账本一致性核验及原子 JSON 快照导出 | 模块门面 `service.py` | `src/studio_bay_index/bay_index_reconciler/contracts.py` `src/studio_bay_index/bay_index_reconciler/reconcile_ledger.py` `src/studio_bay_index/bay_index_reconciler/service.py` | `tests/test_bay_index_reconciler.py` |
| `slot_page_cursor` | 候选棚期键集分页、锚点世代快照重放、HMAC 翻页凭据签发校验与撤档/新发档期变化裁定 | 模块门面 `service.py` | `src/studio_bay_index/slot_page_cursor/contracts.py` `src/studio_bay_index/slot_page_cursor/page_cursor_codec.py` `src/studio_bay_index/slot_page_cursor/service.py` | `tests/test_slot_page_cursor.py` |

## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 半开时间与数值区间边界 (`bay_event_ingestor`) | 同棚连续档期 `[08:00, 12:00)` 与 `[12:00, 16:00)` 误报撞期；常见误区：使用闭区间 `<=` 判断导致首尾相接档期被误判冲突 | 严格按半开区间 `a_start < b_end and b_start < a_end` 判定重叠，并拒绝零长或倒置区间 | `src/studio_bay_index/bay_event_ingestor/slot_stream.py:18` | `tests/test_bay_event_ingestor.py::TestBayEventIngestor::test_half_open_adjacent_vs_overlapping_intervals` |
| 版本生效时间窗重叠控制 (`hold_rollback_ctrl`) | 置景锁档到期临界点 `[hold_start, hold_expire)` 撤档滞后；常见误区：用 `>` 比较截止时刻导致整点到期时仍算有效锁档 | 按半开区间 `start <= now < expire`，在 `now >= expire` 瞬间触发超时撤档 | `src/studio_bay_index/hold_rollback_ctrl/rollback_manager.py:44` | `tests/test_hold_rollback_ctrl.py::TestHoldRollbackCtrl::test_half_open_hold_timeout_boundaries` |
| 并发更新乐观锁冲突拦截 (`stage_epoch_pointer`) | 并发发布新索引段或撤档回滚时旧世代覆写活跃指针；常见误区：缺 `expected_gen` 校验直接修改活跃标志引发指针回退 | SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_gen`，冲突即回滚并抛出 `PointerCasConflict` | `src/studio_bay_index/stage_epoch_pointer/epoch_pointer_store.py:125` | `tests/test_stage_epoch_pointer.py::TestStageEpochPointer::test_cas_optimistic_lock_rejects_stale_pointer_switch` |
| 极端得分数值溢出稳定性 (`shoot_slot_retriever`) | 棚期打分 logits 跨 `±500` 极端区间时 Softmax 溢出；常见误区：直接 `math.exp(x)` 引发 `OverflowError` 或全零 NaN | 局部最大值平移 `logsumexp` 与 `math.fsum` 求和，与 60 位 `Decimal` 误差 `<1e-6` | `src/studio_bay_index/shoot_slot_retriever/slot_bm25_ranker.py:20` | `tests/test_shoot_slot_retriever.py::TestShootSlotRetriever::test_extreme_logits_softmax_decimal_parity` |
| 时序防穿越与折外隔离 (`bay_event_ingestor`) | 历史或当前检索视图混入尚未公告的未来新增档期；常见误区：直接全量读取事件表而忽略 `announced_utc <= as_of_utc` 水位 | 接入阶段强制按 `as_of_utc` 水位屏蔽未来公告事件并记录屏蔽列表 | `src/studio_bay_index/bay_event_ingestor/slot_stream.py:59` | `tests/test_bay_event_ingestor.py::TestBayEventIngestor::test_future_schedule_leakage_shield` |
| 空集与零正样本安全评测 (`shoot_slot_retriever`) | 严苛层高/电力过滤后候选棚期为空或无正例标注；常见误区：计算 MRR 或 `DCG / IDCG` 时分母为零抛出 `ZeroDivisionError` | 显式返回 `EMPTY_STAGE_POOL` / `ZERO_RELEVANT_SLOTS` 且标记 `zero_div_guarded=True` | `src/studio_bay_index/shoot_slot_retriever/slot_bm25_ranker.py:38` | `tests/test_shoot_slot_retriever.py::TestShootSlotRetriever::test_zero_hit_empty_pool_and_zero_relevant_mrr_guard` |
| 单条与拼批推理结果一致性 (`shoot_slot_retriever`) | `batch=1` 单条检索与 `batch=N` 批量检索排序概率不一致；常见误区：批内共享统计归一化或跨请求修改段评分状态 | 每条查询独立构建局部 TF 映射并单独计算 Softmax，严格保证批大小不变性 | `src/studio_bay_index/shoot_slot_retriever/service.py:76` | `tests/test_shoot_slot_retriever.py::TestShootSlotRetriever::test_batch_1_vs_batch_n_retrieval_invariance` |
| 版本与参数变更缓存自动失效 (`shoot_slot_retriever`) | 索引世代发布或撤档回滚后下游段、检索与对账仍读旧视图；常见误区：缓存键未绑定 `(active_gen, config_hash)` 或缺少切换通知 | 世代切换广播清理三模块缓存，且每次检索核对 `(active_gen, config_hash)` | `src/studio_bay_index/shoot_slot_retriever/service.py:45` | `tests/test_shoot_slot_retriever.py::TestShootSlotRetriever::test_generation_switch_invalidates_retriever_cache` |
| 翻页途中并发发布/撤档的视图裁定 (`slot_page_cursor`) | 立即换最新版会让前后页对不上，全程沿用原版又会留下已撤棚期；常见误区：用 offset 实时切页，并发写入把同一页拆成两版或让棚期无声消失 | 首页钉住锚点世代并在不可变快照上以键集游标 `(-probability, slot_id)` / `(start_utc, slot_id)` 切页；活跃世代仅逐槽裁定存活：撤档槽原位标 `WITHDRAWN` 不删除，新槽只进变化回执不插入序列（依据见 `docs/PAGINATION.md`） | `src/studio_bay_index/slot_page_cursor/service.py` | `tests/test_slot_page_cursor.py::TestSlotPageCursorSearch::test_concurrent_publish_cannot_split_a_page_and_anchor_order_stays_frozen` |
| 翻页凭据越权与过期复用 (`slot_page_cursor`) | 凭据被拿到别的剧组/筛选条件下复用，或过期后仍能翻页；常见误区：自增页码或可伪造 offset，服务端无法识别跨查询复用 | 不透明 HMAC-SHA256 信封绑定 `crew_id`+`scope`+`filter_hash`+`page_size`+`anchor_gen`+TTL，密钥按库独立持久化；任何绑定不符、篡改、过期均返回明确错误码（403/410/400） | `src/studio_bay_index/slot_page_cursor/page_cursor_codec.py` | `tests/test_slot_page_cursor.py::TestSlotPageCursorSearch::test_cursor_rejects_cross_crew_cross_filter_cross_scope_and_tampering` |
| 同页重复请求幂等 (`slot_page_cursor`) | 重复请求同一页时因实时数据变动返回不同切片；常见误区：把页码当幂等键而底层数据已漂移 | 同凭据在冻结锚点快照上回放得到确定性切片，有界指纹缓存对重复请求置 `replayed=true` 并回传 `page_fingerprint` | `src/studio_bay_index/slot_page_cursor/service.py` | `tests/test_slot_page_cursor.py::TestSlotPageCursorSearch::test_repeated_request_for_same_page_returns_identical_result` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。
- **翻页一致性**：分页以首页锚点世代为唯一排序与切页基线，并发发布不拆页、不重复；途中撤档原位显式标记不无声消失，新档期经变化回执告知且不插入本次翻看序列；翻页凭据仅对同剧组、同筛选、同 scope、同页大小且未过期的请求有效，违规一律显式拒绝（完整裁定依据见 `docs/PAGINATION.md`）。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
