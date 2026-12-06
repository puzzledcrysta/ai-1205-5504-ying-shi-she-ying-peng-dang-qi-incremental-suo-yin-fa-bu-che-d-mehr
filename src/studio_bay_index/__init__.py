from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .bay_event_ingestor import BayEventIngestorService, BaySlotEvent
from .bay_index_reconciler import BayIndexReconcilerService
from .bay_tombstone_gc import BayTombstoneGcService
from .core import StageWalEngine, load_studio_defaults
from .hold_rollback_ctrl import HoldRollbackCtrlService
from .rigging_seg_builder import RiggingSegBuilderService
from .shoot_slot_retriever import ShootSlotQuery, ShootSlotRetrieverService
from .slot_page_cursor import ReconcileCursorPage, SlotCursorPage, SlotPageCursorService
from .stage_epoch_pointer import StageEpochPointerService


def load_sample_schedule_events(events_file: str | Path | None = None) -> list[BaySlotEvent]:
    path = Path(events_file) if events_file else (
        Path(__file__).resolve().parents[2] / "sample_data" / "bay_schedule_events.json"
    )
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [BaySlotEvent(**item) for item in raw]


class StudioBayIndexEngine:
    """Top-level orchestrator for soundstage incremental indexing, hold rollback, and retrieval."""

    def __init__(
        self,
        db_path: str | Path,
        snapshot_dir: str | Path | None = None,
        cfg_override: str | Path | None = None,
    ) -> None:
        self.cfg = load_studio_defaults(cfg_override)
        self.wal = StageWalEngine(db_path)
        snap = Path(snapshot_dir) if snapshot_dir else Path(db_path).parent
        self.ingestor = BayEventIngestorService()
        self.pointer = StageEpochPointerService(
            self.wal, snapshot_file=str(snap / "active_generation.json")
        )
        self.seg_builder = RiggingSegBuilderService(
            ingestor=self.ingestor,
            pointer_service=self.pointer,
        )
        self.tombstone_gc = BayTombstoneGcService(
            compaction_threshold=float(self.cfg.get("compaction_tombstone_ratio", 0.35))
        )
        self.retriever = ShootSlotRetrieverService(
            pointer_service=self.pointer,
            seg_builder=self.seg_builder,
            tombstone_gc=self.tombstone_gc,
            k1=float(self.cfg.get("bm25_k1", 1.4)),
            b=float(self.cfg.get("bm25_b", 0.72)),
            temperature=float(self.cfg.get("softmax_temperature", 1.10)),
        )
        self.hold_ctrl = HoldRollbackCtrlService(
            wal_engine=self.wal,
            ingestor=self.ingestor,
            pointer_service=self.pointer,
            tombstone_gc=self.tombstone_gc,
            voucher_snapshot=str(snap / "hold_rollback_voucher.json"),
        )
        self.reconciler = BayIndexReconcilerService(
            wal_engine=self.wal,
            ingestor=self.ingestor,
            pointer_service=self.pointer,
            retriever=self.retriever,
            snapshot_path=str(snap / "reconcile_report.json"),
        )
        self.page_cursor = SlotPageCursorService(
            wal_engine=self.wal,
            pointer_service=self.pointer,
            retriever=self.retriever,
            ingestor=self.ingestor,
            ttl_seconds=int(self.cfg.get("page_cursor_ttl_seconds", 900)),
        )

    def search_bays(
        self,
        query: ShootSlotQuery,
        as_of_utc: str | None = None,
    ) -> dict[str, Any]:
        eff_as_of = as_of_utc or str(self.cfg.get("default_as_of_utc", "2026-12-05T12:00:00Z"))
        retrieval = self.retriever.retrieve_single(query, as_of_utc=eff_as_of)
        report = self.reconciler.run_reconcile(as_of_utc=eff_as_of)
        return {
            "retrieval": retrieval.as_dict(),
            "reconcile": report.as_dict(),
        }

    def search_bays_page(
        self,
        *,
        crew_id: str,
        query: ShootSlotQuery,
        page_size: int,
        cursor: str | None = None,
        now_utc: str | None = None,
        as_of_utc: str | None = None,
    ) -> SlotCursorPage:
        return self.page_cursor.open_search_page(
            crew_id=crew_id,
            query=query,
            page_size=page_size,
            cursor=cursor,
            now_utc=now_utc,
            as_of_utc=as_of_utc,
        )

    def reconcile_page(
        self,
        *,
        crew_id: str,
        page_size: int,
        cursor: str | None = None,
        now_utc: str | None = None,
        as_of_utc: str | None = None,
    ) -> ReconcileCursorPage:
        return self.page_cursor.open_reconcile_page(
            crew_id=crew_id,
            page_size=page_size,
            cursor=cursor,
            now_utc=now_utc,
            as_of_utc=as_of_utc,
        )


__all__ = ["StudioBayIndexEngine", "load_sample_schedule_events"]
