from __future__ import annotations

from pathlib import Path

from ..bay_event_ingestor import BayEventIngestorService
from ..core import StageWalEngine
from ..shoot_slot_retriever import ShootSlotRetrieverService
from ..stage_epoch_pointer import StageEpochPointerService, StageGenerationPointer
from .contracts import ReconcileReport
from .reconcile_ledger import BayParityReconciler


class BayIndexReconcilerService:
    """Public reconciliation service with generation-bound parity report caching."""

    def __init__(
        self,
        wal_engine: StageWalEngine,
        ingestor: BayEventIngestorService,
        pointer_service: StageEpochPointerService,
        retriever: ShootSlotRetrieverService,
        snapshot_path: str | Path | None = None,
    ) -> None:
        self._pointer = pointer_service
        self._reconciler = BayParityReconciler(
            wal_engine=wal_engine,
            ingestor=ingestor,
            retriever=retriever,
            snapshot_path=snapshot_path,
        )
        self._report_cache: dict[tuple[int, str, str], ReconcileReport] = {}
        self.reconcile_flushes: int = 0
        self._pointer.register_consumer("bay_index_reconciler", self.on_generation_updated)

    def on_generation_updated(self, pointer: StageGenerationPointer) -> None:
        self._report_cache.clear()
        self.reconcile_flushes += 1

    def cached_report_count(self) -> int:
        return len(self._report_cache)

    def run_reconcile(self, as_of_utc: str = "2026-12-05T12:00:00Z") -> ReconcileReport:
        ptr = self._pointer.active_pointer()
        key = (ptr.active_gen, ptr.config_hash, as_of_utc)
        cached = self._report_cache.get(key)
        if cached is not None:
            return ReconcileReport(
                report_id=cached.report_id,
                active_gen=cached.active_gen,
                config_hash=cached.config_hash,
                as_of_utc=cached.as_of_utc,
                ledger_live_count=cached.ledger_live_count,
                index_live_count=cached.index_live_count,
                masked_future_count=cached.masked_future_count,
                revoked_count=cached.revoked_count,
                overlap_conflicts=cached.overlap_conflicts,
                parity_ok=cached.parity_ok,
                cache_hit=True,
                checked_utc=cached.checked_utc,
            )
        # Purge stale reconcile reports when generation pointer or config_hash switches
        self._report_cache.clear()
        fresh = self._reconciler.reconcile(pointer=ptr, as_of_utc=as_of_utc, cache_hit=False)
        self._report_cache[key] = fresh
        return fresh

    def recent_reports(self, limit: int = 20) -> list[ReconcileReport]:
        return self._reconciler.list_reports(limit=limit)
