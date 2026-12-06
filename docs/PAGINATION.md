# 候选棚期分批翻看（键集分页）设计依据 · `slot_page_cursor` (M8)

## 1. 需求与冲突点

棚期检索（`shoot_slot_retriever`）与对账（`bay_index_reconciler`）两个入口需要支持分批翻看候选棚期，且翻看途中后台可能并发发布新档期或撤掉棚期。直接套用两种朴素策略都会破坏一致性：

| 朴素策略 | 失效原因 |
| --- | --- |
| 每页都切到最新世代（立即换最新版） | 排序基线在翻页中途变化：同一棚期可能换页位置，前后页对不上；新棚期插入序列还会把后页整体后移，造成重复或漏看 |
| offset 分页 + 实时数据 | offset 只是位置数字，并发写入会让同一 offset 在不同请求指向不同棚期，一页可能被拆成两版 |
| 全程沿用开翻时原版快照、无视撤档 | 已撤棚期继续以可租身份返回，剧组点进去才发现不可租，属于"无声消失"的反面——陈旧可租假象 |

## 2. 裁定原则：锚点冻结排序，活跃世代裁定存活

系统在**首页请求时把当时的活跃世代钉为锚点世代（anchor generation）**，之后整次翻看都在该不可变世代快照上重放排序与切页；当前活跃世代只用于逐槽比对存活状态。规则编号 `ARBITRATION_POLICY`：

> `ANCHOR_ORDER_FROZEN`：锚点世代冻结排序与翻页边界，活跃世代仅逐槽裁定存活状态；新档期不插入本次翻看序列，已撤棚期原位标记不静默消失。

### 2.1 三类变化范围的裁定结果

对锚点快照与当前活跃快照分别按同一 `as_of_utc` 水位求"可见且未撤"棚期集合，做集合差：

| 变化范围 | 裁定 | 客户端可见形式 |
| --- | --- | --- |
| 锚点有、活跃仍在（稳定槽） | 保留锚点排序中的原位置，正常返回 | `lifecycle_state=LIVE` |
| 锚点有、活跃已无（撤档槽） | **不从序列删除**，原位返回并显式标记 | `lifecycle_state=WITHDRAWN` + `withdrawn_reason`（`REVOKED` / `SCHEDULE_WITHDRAWN`），同时进入 `change.withdrawn_slot_ids` |
| 锚点无、活跃新增（新档期） | **不插入**本次翻看序列（插入会移动后续页边界），只在变化回执中告知 | `change.new_slot_ids`、`change.refresh_available=true`；剧组需新开一次查询获取新档期 |

依据：位置与排序只由锚点决定，所以"后一页不能重复已看过的棚期"和"前后页对得上"由构造保证；存活状态每页实时核对，所以开翻时可租、途中被撤的棚期不会无声消失，也不会伪装成仍可租。

### 2.2 键集游标而非 offset

- 检索入口的排序键是稳定全序 `(-probability, slot_id)`（`slot_bm25_ranker.py` 本就以 `slot_id` 做并列决胜），游标携带末条排序键 `(after_probability, after_slot_id)`，下页用严格比较 `prob < after_prob OR (prob == after_prob AND slot_id > after_slot_id)` 取窗口。
- 对账入口的账本键是 `(start_utc, slot_id)` 全序，游标携带复合键 `start_utc|slot_id`。
- 键集游标在**冻结快照**上回放，无论后台并发多少次发布，同一次翻看的每一页都只有唯一一切片——并发发布不可能把同一页拆成两版。

## 3. 翻页凭据（不透明令牌）的绑定与拒绝

### 3.1 结构与签名

- 凭据为不透明字符串 `<base64url(claims)>.<base64url(HMAC-SHA256)>`，对称密钥是**每个 SQLite 库独立生成、落表 `page_cursor_secrets` 持久化**的 256-bit 随机值（`StageWalEngine.get_or_create_cursor_secret`），重启不变、跨库不通用。
- claims 至少包含：`cursor_id`、`scope`（`SEARCH`/`RECONCILE`）、`crew_id`、`filter_hash`（筛选条件规范化 JSON 的 SHA-256 前 24 位）、`filters`、`page_size`、`anchor_gen`、`anchor_config_hash`、`as_of_utc`、`page_index`、键集续翻字段、`expires_utc`、版本号。
- 签名用 `hmac.compare_digest` 常量时间比较；任何字节篡改都会触发 `PAGE_CURSOR_TAMPERED`。

### 3.2 显式拒绝矩阵

| 违规用法 | 异常 / HTTP 状态 | 错误码 |
| --- | --- | --- |
| 未提供 `crew_id` | 400 | `PAGE_CREW_ID_REQUIRED` |
| 凭据不是合法信封 / 版本不符 / 载荷不可解码 | 400 | `PAGE_CURSOR_MALFORMED` |
| 签名不匹配（含篡改、跨库令牌） | 400 | `PAGE_CURSOR_TAMPERED` |
| 超过 `expires_utc`（TTL 默认 900s，配置项 `page_cursor_ttl_seconds`） | 410 | `PAGE_CURSOR_EXPIRED` |
| `crew_id` 与签发时不同剧组 | 403 | `PAGE_CURSOR_CREW_MISMATCH` |
| 任一筛选条件与 `filter_hash` 不符（跨查询复用） | 400 | `PAGE_CURSOR_FILTER_MISMATCH` |
| `SEARCH` 凭据用于对账入口或反之 | 400 | `PAGE_CURSOR_SCOPE_MISMATCH` |
| 翻页中途改 `page_size` | 400 | `PAGE_CURSOR_PAGE_SIZE_MISMATCH` |
| 锚点世代已被物理清理 / `config_hash` 对不上 | 410 | `PAGE_ANCHOR_GENERATION_MISSING` / `PAGE_CURSOR_INVALID` |
| `page_size <= 0` 或超过上限 100 | 400 | `PAGE_CURSOR_INVALID` |

即：凭据只对**同一剧组 + 同一筛选条件 + 同一 scope + 同一页大小 + 同一锚点世代**且**未过期**有效，其余全部明确拒绝，绝不静默按新条件重查。过期或想换条件时，重新发起首页请求即可得到新锚点。

## 4. 并发与幂等

- **并发发布不拆页**：世代指针切换本身由 SQLite WAL `BEGIN IMMEDIATE` + CAS 保护（INV-03）；分页读取只认凭据内 `anchor_gen`，通过 `EpochPointerStore.pointer_at_generation` 读取保留在 `stage_generations` 表中的历史快照，与活跃指针解耦。
- **同页重复请求结果不变**：同凭据 + 同键集位置在同一不可变快照上回放，输出确定；服务另维护有界（256 条）指纹缓存，对完全相同的重复请求在响应中置 `replayed=true` 并给出确定性 `page_fingerprint`，便于剧组侧与网关做幂等核对。
- 分页服务本身无状态会话，所有续翻状态都在签名凭据内，单机多线程（`ThreadingHTTPServer`）下安全。

## 5. 响应结构（变化回执随每页返回）

`SlotCursorPage` / `ReconcileCursorPage` 均携带：

- 页内数据：检索页 `slots`（含 `rank_position`、`lifecycle_state`、`withdrawn_reason`）；对账页 `rows`（含 `ledger_position`、`present_in_index` 逐行索引在位标记）。
- 翻页控制：`page_index`、`page_size`、`has_next`、`next_cursor`（末页为 `null`）、`expires_utc`。
- 世代定位：`anchor_gen`/`anchor_config_hash` 与 `active_gen`/`active_config_hash`。
- `change`（`SlotChangeReceipt`）：`withdrawn_slot_ids` + 原因、`new_slot_ids`、`changed`、`refresh_available`、`arbitration_policy`，把系统裁定依据直接写进响应。

## 6. 模块边界与 DAG

```
stage_epoch_pointer (M4) ──┐
shoot_slot_retriever (M5) ─┼──▶ slot_page_cursor (M8) ──▶ bay_index_reconciler 入口复用
bay_event_ingestor (M1) ───┘
```

M8 只依赖既有公开契约，不反向依赖；世代存储新增只读接口 `pointer_at_generation(gen_id)`，检索器新增 `ranked_view(query, pointer, as_of_utc)` 与纯函数 `page_ranked_slots(...)`，原有 `retrieve_single/retrieve_batch` 行为不变。

## 7. 验证清单（`tests/test_slot_page_cursor.py`）

1. 键集分页覆盖全部候选且每个棚期恰好出现一次，顺序与全量检索一致。
2. 同一页重复请求返回完全相同结果并标记 `replayed`、相同 `page_fingerprint`。
3. 翻页途中并发发布新档期：续页仍读锚点世代、页不被拆两版、新档期只进变化回执。
4. 翻页途中撤档：被撤棚期原位 `WITHDRAWN` 标记、不消失、其余位置不变。
5. 跨剧组 / 跨筛选 / 跨 scope / 改页大小 / 篡改 / 畸形凭据全部按拒绝矩阵报错。
6. 过期凭据 410 拒绝，新开首页正常。
7. 对账分页按账本全序遍历、逐行给出索引在位标记。
8. 每库独立 HMAC 密钥：A 库令牌在 B 库验签失败。
9. HTTP 层错误码映射（403/410/400）与两个分页路由可用。
