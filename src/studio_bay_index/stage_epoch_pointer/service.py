from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..core import StageWalEngine
from .contracts import PointerSwitchOutcome, StageGenerationPointer
from .epoch_pointer_store import EpochPointerStore


class StageEpochPointerService:
    """Public generation pointer coordinator broadcasting config_hash invalidations."""

    def __init__(self, wal_engine: StageWalEngine, snapshot_file: str | None = None) -> None:
        self._store = EpochPointerStore(wal_engine, snapshot_file=snapshot_file)
        self._hooks: list[tuple[str, Callable[[StageGenerationPointer], None]]] = []
        self._store.ensure_bootstrapped()

    def register_consumer(
        self, consumer_name: str, hook: Callable[[StageGenerationPointer], None]
    ) -> None:
        self._hooks.append((consumer_name, hook))

    def active_pointer(self) -> StageGenerationPointer:
        return self._store.active_pointer()

    def pointer_at_generation(self, gen_id: int) -> StageGenerationPointer:
        return self._store.pointer_at_generation(gen_id)

    def publish_generation(
        self,
        expected_gen: int,
        segment_ids: list[str],
        events_payload: list[dict[str, Any]],
    ) -> PointerSwitchOutcome:
        ptr, prev = self._store.publish_generation(
            expected_gen=expected_gen,
            segment_ids=segment_ids,
            events_payload=events_payload,
        )
        notified: list[str] = []
        for name, cb in self._hooks:
            cb(ptr)
            notified.append(name)
        return PointerSwitchOutcome(
            pointer=ptr, previous_gen=prev, invalidated_consumers=tuple(notified)
        )

    def rollback_generation(self, expected_gen: int, target_gen: int) -> PointerSwitchOutcome:
        ptr, prev = self._store.switch_back_to_generation(
            expected_gen=expected_gen, target_gen=target_gen
        )
        notified: list[str] = []
        for name, cb in self._hooks:
            cb(ptr)
            notified.append(name)
        return PointerSwitchOutcome(
            pointer=ptr, previous_gen=prev, invalidated_consumers=tuple(notified)
        )
