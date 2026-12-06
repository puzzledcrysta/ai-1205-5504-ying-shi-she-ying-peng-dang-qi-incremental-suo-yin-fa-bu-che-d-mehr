from __future__ import annotations

from ..rigging_seg_builder import BayDocRecord, RiggingIndexSegment
from .contracts import CompactionStats, TombstoneBitset
from .tombstone_compactor import TombstoneCompactor


class BayTombstoneGcService:
    """Public service managing per-segment tombstones and segment GC compaction."""

    def __init__(self, compaction_threshold: float = 0.35) -> None:
        self._compactor = TombstoneCompactor()
        self._threshold = compaction_threshold
        self._revoked_slots: set[str] = set()

    def mark_revoked(self, slot_ids: list[str]) -> None:
        self._revoked_slots.update(s.strip() for s in slot_ids if s.strip())

    def clear_revoked_registry(self) -> None:
        self._revoked_slots.clear()

    def revoked_slot_ids(self) -> set[str]:
        return set(self._revoked_slots)

    def build_segment_bitset(
        self, segment: RiggingIndexSegment, extra_deleted: set[str] | None = None
    ) -> TombstoneBitset:
        merged = set(self._revoked_slots)
        if extra_deleted:
            merged.update(extra_deleted)
        return self._compactor.build_bitset(segment, merged)

    def filter_live_docs(
        self, segment: RiggingIndexSegment, bitset: TombstoneBitset
    ) -> list[BayDocRecord]:
        return self._compactor.live_documents(segment, bitset)

    def needs_compaction(self, bitset: TombstoneBitset) -> bool:
        return bitset.deleted_ratio() >= self._threshold

    def compact_segments(
        self,
        segments_with_bitsets: list[tuple[RiggingIndexSegment, TombstoneBitset]],
        target_seg_id: str,
        target_gen_id: int,
        target_config_hash: str,
    ) -> tuple[RiggingIndexSegment, CompactionStats]:
        return self._compactor.compact(
            segments_with_bitsets=segments_with_bitsets,
            target_seg_id=target_seg_id,
            target_gen_id=target_gen_id,
            target_config_hash=target_config_hash,
            global_tombstones=self._revoked_slots,
        )
