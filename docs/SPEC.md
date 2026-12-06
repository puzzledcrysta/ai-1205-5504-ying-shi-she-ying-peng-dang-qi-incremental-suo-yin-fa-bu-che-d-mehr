# 技术契约规范 · `studio_bay_index`

## 1. 模块有向无环图（DAG）

```
bay_event_ingestor (M1) ──▶ rigging_seg_builder (M2) ──▶ bay_tombstone_gc (M3) ──┐
                                                                                  ├──▶ shoot_slot_retriever (M5) ──┐
stage_epoch_pointer (M4) ─────────────────────────────────────────────────────────┼──▶ hold_rollback_ctrl (M6) ────┴──▶ bay_index_reconciler (M7)
```

## 2. 索引世代原子切换与撤档回滚

- `stage_epoch_pointer` 在 SQLite WAL 中维护 `active_gen`、`config_hash` 与历史世代快照；切流时通过 `BEGIN IMMEDIATE` 校验 `expected_gen`，不匹配则抛出 `PointerCasConflict`。
- 置景超时撤档由 `hold_rollback_ctrl` 依据半开窗口 `[hold_start_utc, hold_expire_utc)` 判定：当 `now_utc >= hold_expire_utc` 时撤销锁档、记录墓碑并将世代指针切换至清理后世代或回退基准世代。
- 每次世代切换或撤档回滚都会产生新的 `config_hash` 并联动刷新 `rigging_seg_builder`、`shoot_slot_retriever` 与 `bay_index_reconciler` 缓存。

## 3. 核心契约

- `BaySlotEvent`: `slot_id`, `bay_code`, `start_utc`, `end_utc`, `announced_utc`, `hold_expire_utc`, `grid_height_m`, `power_kva`, `nc_rating`, `cyc_wall`, `truss_ton`, `status`
- `RiggingIndexSegment`: `seg_id`, `gen_id`, `postings`, `doc_meta`, `doc_count`
- `TombstoneBitset`: `seg_id`, `deleted_mask`, `deleted_slot_ids`
- `StageGenerationPointer`: `active_gen`, `parent_gen`, `config_hash`, `segment_ids`, `switched_utc`
- `SlotRetrievalResult`: `query_id`, `active_gen`, `config_hash`, `ranked_slots`, `probabilities`, `mrr`, `ndcg`, `zero_div_guarded`
- `HoldRollbackVoucher`: `voucher_id`, `revoked_slot_ids`, `from_gen`, `to_gen`, `config_hash`, `issued_utc`
- `ReconcileReport`: `active_gen`, `config_hash`, `ledger_live_count`, `index_live_count`, `parity_ok`, `overlap_conflicts`
