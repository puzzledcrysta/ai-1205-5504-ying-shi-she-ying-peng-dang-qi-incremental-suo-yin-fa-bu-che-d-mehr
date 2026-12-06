> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# Studio Bay Index (`studio_bay_index`)

影视摄影棚档期增量索引发布与置景超时撤档回滚引擎（Python 3.11 纯标准库实现）。

## 领域子系统

1. `bay_event_ingestor`：校验并接入摄影棚档期与置景事件流，按半开时间区间 `[start_utc, end_utc)` 判定撞期并执行 `as_of_utc` 未来档期防穿越屏蔽。
2. `rigging_seg_builder`：围绕层高、三相电力 (kVA)、声学隔音 NC 值、天幕墙与吊重构建不可变倒排索引段。
3. `bay_tombstone_gc`：通过每段墓碑位掩码标记撤档或覆写文档，并在段合并压缩时消除过期文档且避免误复活。
4. `stage_epoch_pointer`：基于 SQLite WAL `BEGIN IMMEDIATE` 乐观锁实现活跃索引世代指针原子切换，并广播 `config_hash` 失效下游段缓存。
5. `shoot_slot_retriever`：基于 BM25 与吊装电力匹配度的可租棚期检索，含极端 logits 稳定 Softmax、零命中指标除零防护与 `batch=1` vs `batch=N` 检索不变性。
6. `hold_rollback_ctrl`：检测半开置景超时窗口 `[hold_start_utc, hold_expire_utc)`，自动触发撤档、生成墓碑并回滚世代指针，签发 SHA-256 回滚凭证。
7. `bay_index_reconciler`：核验活跃索引视图与 SQLite WAL 档期账本一致性，输出对账摘要并导出原子 JSON 快照。
8. `slot_page_cursor`：检索与对账入口的候选棚期键集分页；首页钉住锚点世代，续页在不可变快照上重放，途中撤档原位标记、新档期回执告知；HMAC-SHA256 翻页凭据绑定剧组、筛选、scope、页大小与 TTL（裁定依据见 [docs/PAGINATION.md](docs/PAGINATION.md)）。

## 运行命令

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
PYTHONPATH=src python3 -m studio_bay_index.cli demo
PYTHONPATH=src python3 -m studio_bay_index.cli degraded
PYTHONPATH=src python3 -m studio_bay_index.cli paged-search --crew-id CREW-001 --keywords 棚 --page-size 2
PYTHONPATH=src python3 -m studio_bay_index.server --host 0.0.0.0 --port 8000
```

分页 HTTP 入口（POST，翻页时回传上一页 `next_cursor`）：

- `/api/v1/studio/bays/search/pages`：检索分页，body 含 `crew_id`、筛选条件、`page_size`、可选 `cursor`。
- `/api/v1/studio/reconcile/pages`：对账分页，body 含 `crew_id`、`page_size`、可选 `cursor`。
