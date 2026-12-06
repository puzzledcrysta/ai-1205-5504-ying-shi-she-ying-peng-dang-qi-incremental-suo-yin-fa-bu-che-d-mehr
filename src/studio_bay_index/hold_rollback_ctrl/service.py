from __future__ import annotations

from pathlib import Path
from typing import Any

from ..bay_event_ingestor import BayEventIngestorService
from ..bay_tombstone_gc import BayTombstoneGcService
from ..core import StageWalEngine
from ..stage_epoch_pointer import StageEpochPointerService
from .contracts import HoldExpirationDecision, HoldRollbackVoucher
from .rollback_manager import HoldRollbackManager


class HoldRollbackCtrlService:
    """Public service for rigging hold timeout revocation and generation rollback."""

    def __init__(
        self,
        wal_engine: StageWalEngine,
        ingestor: BayEventIngestorService,
        pointer_service: StageEpochPointerService,
        tombstone_gc: BayTombstoneGcService,
        voucher_snapshot: str | Path | None = None,
    ) -> None:
        self._pointer = pointer_service
        self._gc = tombstone_gc
        self._mgr = HoldRollbackManager(wal_engine, ingestor, voucher_snapshot=voucher_snapshot)

    def inspect_active_holds(self, now_utc: str) -> list[HoldExpirationDecision]:
        ptr = self._pointer.active_pointer()
        return self._mgr.inspect_holds(ptr.events_payload, now_utc=now_utc)

    def revoke_expired_holds(
        self, expected_gen: int, now_utc: str
    ) -> HoldRollbackVoucher | None:
        ptr = self._pointer.active_pointer()
        decisions = self._mgr.inspect_holds(ptr.events_payload, now_utc=now_utc)
        expired_ids = [d.slot_id for d in decisions if d.is_expired]
        if not expired_ids:
            return None

        expired_set = set(expired_ids)
        self._gc.mark_revoked(expired_ids)
        updated_events: list[dict[str, Any]] = []
        for ev in ptr.events_payload:
            copy_ev = dict(ev)
            if copy_ev.get("slot_id") in expired_set:
                copy_ev["status"] = "REVOKED"
            updated_events.append(copy_ev)

        outcome = self._pointer.publish_generation(
            expected_gen=expected_gen,
            segment_ids=[f"SEG-GEN{ptr.active_gen + 1}-REVOKED"],
            events_payload=updated_events,
        )
        return self._mgr.record_voucher(
            from_gen=outcome.previous_gen,
            to_gen=outcome.pointer.active_gen,
            config_hash=outcome.pointer.config_hash,
            revoked_slot_ids=expired_ids,
            invalidated_consumers=outcome.invalidated_consumers,
        )

    def rollback_to_generation(
        self, expected_gen: int, target_gen: int, reason_slots: list[str] | None = None
    ) -> HoldRollbackVoucher:
        outcome = self._pointer.rollback_generation(expected_gen=expected_gen, target_gen=target_gen)
        return self._mgr.record_voucher(
            from_gen=outcome.previous_gen,
            to_gen=outcome.pointer.active_gen,
            config_hash=outcome.pointer.config_hash,
            revoked_slot_ids=reason_slots or [],
            invalidated_consumers=outcome.invalidated_consumers,
        )

    def recent_vouchers(self, limit: int = 20) -> list[HoldRollbackVoucher]:
        return self._mgr.list_vouchers(limit=limit)
