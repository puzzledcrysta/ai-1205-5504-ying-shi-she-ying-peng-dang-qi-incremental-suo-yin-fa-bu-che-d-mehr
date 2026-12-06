# 架构与核心设计 · Studio Bay Index (`studio_bay_index`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）
- **核心机制**：接入摄影棚档期流并执行半开区间 `[start_utc, end_utc)` 撞期校验与 `as_of_utc` 未来档期防穿越屏蔽；围绕层高、电力、隔音与天幕构建不可变倒排段并结合位图墓碑及合并压缩消除撤档；通过 SQLite WAL 乐观锁切换活跃世代指针，支持置景超时半开窗自动撤档回滚及 SHA-256 凭证签发；检索阶段采用 BM25 与吊装适配打分、稳定 Softmax、零命中 MRR/NDCG 防除零守护以及 `batch=1` 与 `batch=N` 不变性，并由世代 `config_hash` 联动刷新三下游模块缓存。
- **业务场景**：制片组摄影棚空档实时检索、置景超时自动撤档回滚与活跃索引视图对账。

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `bay_event_ingestor` | 半开档期区间撞期校验与 `as_of_utc` 未来档期防穿越过滤 | `src/studio_bay_index/bay_event_ingestor/contracts.py` `src/studio_bay_index/bay_event_ingestor/slot_stream.py` `src/studio_bay_index/bay_event_ingestor/service.py` | `tests/test_bay_event_ingestor.py` |
| `rigging_seg_builder` | 层高/电力/NC/天幕倒排索引段构建与世代绑定段缓存 | `src/studio_bay_index/rigging_seg_builder/contracts.py` `src/studio_bay_index/rigging_seg_builder/inverted_segment.py` `src/studio_bay_index/rigging_seg_builder/service.py` | `tests/test_rigging_seg_builder.py` |
| `bay_tombstone_gc` | 档期位图墓碑标记、活跃文档过滤与防复活段合并压缩 | `src/studio_bay_index/bay_tombstone_gc/contracts.py` `src/studio_bay_index/bay_tombstone_gc/tombstone_compactor.py` `src/studio_bay_index/bay_tombstone_gc/service.py` | `tests/test_bay_tombstone_gc.py` |
| `stage_epoch_pointer` | SQLite WAL 乐观锁世代指针原子切换、回滚与 `config_hash` 广播 | `src/studio_bay_index/stage_epoch_pointer/contracts.py` `src/studio_bay_index/stage_epoch_pointer/epoch_pointer_store.py` `src/studio_bay_index/stage_epoch_pointer/service.py` | `tests/test_stage_epoch_pointer.py` |
| `shoot_slot_retriever` | BM25+吊装适配检索、稳定 `softmax`、零命中 MRR/NDCG 保护与批大小不变性 | `src/studio_bay_index/shoot_slot_retriever/contracts.py` `src/studio_bay_index/shoot_slot_retriever/slot_bm25_ranker.py` `src/studio_bay_index/shoot_slot_retriever/service.py` | `tests/test_shoot_slot_retriever.py` |
| `hold_rollback_ctrl` | 半开置景超时窗检测、撤档标记墓碑、世代回滚与凭证持久化 | `src/studio_bay_index/hold_rollback_ctrl/contracts.py` `src/studio_bay_index/hold_rollback_ctrl/rollback_manager.py` `src/studio_bay_index/hold_rollback_ctrl/service.py` | `tests/test_hold_rollback_ctrl.py` |
| `bay_index_reconciler` | 活跃索引视图与 WAL 档期账本一致性核验及原子 JSON 快照导出 | `src/studio_bay_index/bay_index_reconciler/contracts.py` `src/studio_bay_index/bay_index_reconciler/reconcile_ledger.py` `src/studio_bay_index/bay_index_reconciler/service.py` | `tests/test_bay_index_reconciler.py` |
| `slot_page_cursor` | 锚点世代冻结的键集分页、HMAC 翻页凭据签发/校验与并发撤档/新发档期变化裁定 | `src/studio_bay_index/slot_page_cursor/contracts.py` `src/studio_bay_index/slot_page_cursor/page_cursor_codec.py` `src/studio_bay_index/slot_page_cursor/service.py` | `tests/test_slot_page_cursor.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | `bay_event_ingestor`：同棚连续档期 `[08:00, 12:00)` 与 `[12:00, 16:00)` 误报撞期：严格按半开区间 `a_start < b_end and b_start < a_end` 判定重叠，并拒绝零长或倒置区间 | `src/studio_bay_index/bay_event_ingestor/slot_stream.py:18` | `tests/test_bay_event_ingestor.py::TestBayEventIngestor::test_half_open_adjacent_vs_overlapping_intervals` |
| INV-02 | `hold_rollback_ctrl`：置景锁档到期临界点 `[hold_start, hold_expire)` 撤档滞后：按半开区间 `start <= now < expire`，在 `now >= expire` 瞬间触发超时撤档 | `src/studio_bay_index/hold_rollback_ctrl/rollback_manager.py:44` | `tests/test_hold_rollback_ctrl.py::TestHoldRollbackCtrl::test_half_open_hold_timeout_boundaries` |
| INV-03 | `stage_epoch_pointer`：并发发布新索引段或撤档回滚时旧世代覆写活跃指针：SQLite WAL `BEGIN IMMEDIATE` 校验 `expected_gen`，冲突即回滚并抛出 `PointerCasConflict` | `src/studio_bay_index/stage_epoch_pointer/epoch_pointer_store.py:125` | `tests/test_stage_epoch_pointer.py::TestStageEpochPointer::test_cas_optimistic_lock_rejects_stale_pointer_switch` |
| INV-04 | `shoot_slot_retriever`：棚期打分 logits 跨 `±500` 极端区间时 Softmax 溢出：局部最大值平移 `logsumexp` 与 `math.fsum` 求和，与 60 位 `Decimal` 误差 `<1e-6` | `src/studio_bay_index/shoot_slot_retriever/slot_bm25_ranker.py:20` | `tests/test_shoot_slot_retriever.py::TestShootSlotRetriever::test_extreme_logits_softmax_decimal_parity` |
| INV-05 | `bay_event_ingestor`：历史或当前检索视图混入尚未公告的未来新增档期：接入阶段强制按 `as_of_utc` 水位屏蔽未来公告事件并记录屏蔽列表 | `src/studio_bay_index/bay_event_ingestor/slot_stream.py:59` | `tests/test_bay_event_ingestor.py::TestBayEventIngestor::test_future_schedule_leakage_shield` |
| INV-06 | `shoot_slot_retriever`：严苛层高/电力过滤后候选棚期为空或无正例标注：显式返回 `EMPTY_STAGE_POOL` / `ZERO_RELEVANT_SLOTS` 且标记 `zero_div_guarded=True` | `src/studio_bay_index/shoot_slot_retriever/slot_bm25_ranker.py:38` | `tests/test_shoot_slot_retriever.py::TestShootSlotRetriever::test_zero_hit_empty_pool_and_zero_relevant_mrr_guard` |
| INV-07 | `shoot_slot_retriever`：`batch=1` 单条检索与 `batch=N` 批量检索排序概率不一致：每条查询独立构建局部 TF 映射并单独计算 Softmax，严格保证批大小不变性 | `src/studio_bay_index/shoot_slot_retriever/service.py:76` | `tests/test_shoot_slot_retriever.py::TestShootSlotRetriever::test_batch_1_vs_batch_n_retrieval_invariance` |
| INV-08 | `shoot_slot_retriever`：索引世代发布或撤档回滚后下游段、检索与对账仍读旧视图：世代切换广播清理三模块缓存，且每次检索核对 `(active_gen, config_hash)` | `src/studio_bay_index/shoot_slot_retriever/service.py:45` | `tests/test_shoot_slot_retriever.py::TestShootSlotRetriever::test_generation_switch_invalidates_retriever_cache` |
| INV-09 | `slot_page_cursor`：翻页途中并发发布/撤档导致前后页对不上或同页两版：首页钉住锚点世代，续页经 `pointer_at_generation` 重放不可变快照，键集游标 `(-probability, slot_id)` / `(start_utc, slot_id)` 切页；撤档槽原位 `WITHDRAWN` 不消失，新槽只进变化回执不插入序列 | `src/studio_bay_index/slot_page_cursor/service.py` | `tests/test_slot_page_cursor.py::TestSlotPageCursorSearch::test_concurrent_publish_cannot_split_a_page_and_anchor_order_stays_frozen` `tests/test_slot_page_cursor.py::TestSlotPageCursorSearch::test_withdrawn_slot_is_marked_in_place_not_silently_dropped` |
| INV-10 | `slot_page_cursor`：翻页凭据被跨剧组/跨筛选/跨 scope 复用、篡改或过期使用：HMAC-SHA256 签名信封绑定 `crew_id`+`scope`+`filter_hash`+`page_size`+`anchor_gen`+TTL，逐一声明校验并返回明确错误码（403/410/400），密钥按 SQLite 库独立持久化 | `src/studio_bay_index/slot_page_cursor/page_cursor_codec.py` | `tests/test_slot_page_cursor.py::TestSlotPageCursorSearch::test_cursor_rejects_cross_crew_cross_filter_cross_scope_and_tampering` `tests/test_slot_page_cursor.py::TestSlotPageCursorSearch::test_expired_cursor_is_explicitly_rejected_but_fresh_first_page_works` |
| INV-11 | `slot_page_cursor`：同一页重复请求结果漂移：同凭据在冻结锚点上回放保证确定性切片，另以有界指纹缓存对重复请求置 `replayed=true` 并回传 `page_fingerprint` | `src/studio_bay_index/slot_page_cursor/service.py` | `tests/test_slot_page_cursor.py::TestSlotPageCursorSearch::test_repeated_request_for_same_page_returns_identical_result` |
