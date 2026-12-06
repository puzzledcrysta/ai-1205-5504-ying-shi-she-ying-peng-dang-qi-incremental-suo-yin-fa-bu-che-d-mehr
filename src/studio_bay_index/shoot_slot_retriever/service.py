from __future__ import annotations

from ..bay_event_ingestor import BaySlotEvent
from ..bay_tombstone_gc import BayTombstoneGcService, TombstoneBitset
from ..rigging_seg_builder import RiggingIndexSegment, RiggingSegBuilderService
from ..stage_epoch_pointer import StageEpochPointerService, StageGenerationPointer
from .contracts import RankedBaySlot, ShootSlotQuery, SlotRetrievalResult
from .slot_bm25_ranker import SlotBm25Ranker, logsumexp_shifted, stable_softmax_probs


class ShootSlotRetrieverService:
    """Public shoot-slot retriever with generation-hash cache and batch=1 vs batch=N invariance."""

    def __init__(
        self,
        pointer_service: StageEpochPointerService,
        seg_builder: RiggingSegBuilderService,
        tombstone_gc: BayTombstoneGcService,
        k1: float = 1.4,
        b: float = 0.72,
        temperature: float = 1.10,
    ) -> None:
        self._pointer = pointer_service
        self._seg_builder = seg_builder
        self._gc = tombstone_gc
        self._ranker = SlotBm25Ranker(k1=k1, b=b, temperature=temperature)
        self._view_cache: dict[tuple[int, str, str], tuple[RiggingIndexSegment, TombstoneBitset]] = {}
        self.invalidation_count: int = 0
        self._pointer.register_consumer("shoot_slot_retriever", self.on_generation_change)

    def on_generation_change(self, pointer: StageGenerationPointer) -> None:
        self._view_cache.clear()
        self.invalidation_count += 1

    def cached_view_count(self) -> int:
        return len(self._view_cache)

    def _view_for_pointer(
        self, pointer: StageGenerationPointer, as_of_utc: str
    ) -> tuple[RiggingIndexSegment, TombstoneBitset, bool]:
        """Build (or replay from cache) the immutable segment+bitset view of one generation snapshot."""
        key = (pointer.active_gen, pointer.config_hash, as_of_utc)
        cached = self._view_cache.get(key)
        if cached is not None:
            return cached[0], cached[1], True

        # Drop stale view entries when active_gen/config_hash changed
        self._view_cache.clear()
        raw_events = [BaySlotEvent(**ev) for ev in pointer.events_payload]
        seg_id = pointer.segment_ids[0] if pointer.segment_ids else f"SEG-GEN{pointer.active_gen}"
        segment, _, _ = self._seg_builder.build_active_segment(
            seg_id=seg_id,
            gen_id=pointer.active_gen,
            config_hash=pointer.config_hash,
            raw_events=raw_events,
            as_of_utc=as_of_utc,
        )
        bitset = self._gc.build_segment_bitset(segment)
        self._view_cache[key] = (segment, bitset)
        return segment, bitset, False

    def _active_view(self, as_of_utc: str) -> tuple[RiggingIndexSegment, TombstoneBitset, bool]:
        return self._view_for_pointer(self._pointer.active_pointer(), as_of_utc)

    def ranked_view(
        self, query: ShootSlotQuery, pointer: StageGenerationPointer, as_of_utc: str
    ) -> SlotRetrievalResult:
        """Deterministic ranking against an arbitrary (possibly historical) generation snapshot."""
        segment, bitset, hit = self._view_for_pointer(pointer, as_of_utc)
        terms = self._seg_builder.tokenize_query(query.keywords)
        return self._ranker.score_single_query(
            query=query,
            query_terms=terms,
            segment=segment,
            bitset=bitset,
            cache_hit=hit,
        )

    def retrieve_single(
        self, query: ShootSlotQuery, as_of_utc: str = "2026-12-05T12:00:00Z"
    ) -> SlotRetrievalResult:
        return self.ranked_view(query, self._pointer.active_pointer(), as_of_utc)

    def retrieve_batch(
        self, queries: list[ShootSlotQuery], as_of_utc: str = "2026-12-05T12:00:00Z"
    ) -> list[SlotRetrievalResult]:
        """Evaluate each query independently so batch=1 and batch=N outputs match identically."""
        segment, bitset, hit = self._active_view(as_of_utc)
        results: list[SlotRetrievalResult] = []
        for q in queries:
            terms = self._seg_builder.tokenize_query(q.keywords)
            results.append(
                self._ranker.score_single_query(
                    query=q,
                    query_terms=terms,
                    segment=segment,
                    bitset=bitset,
                    cache_hit=hit,
                )
            )
        return results

    def page_ranked_slots(
        self,
        ranked_slots: tuple[RankedBaySlot, ...],
        page_size: int,
        after_probability: float | None = None,
        after_slot_id: str | None = None,
    ) -> tuple[tuple[RankedBaySlot, ...], bool]:
        """Keyset slice over the stable (-probability, slot_id) ordering.

        The cursor carries the last seen sort key rather than an offset, so concurrent
        publishes can never split one logical page into two versions and a replayed page
        always returns the identical slice of the frozen ranking.
        """
        if page_size <= 0:
            raise ValueError("page_size must be a positive integer")
        if after_slot_id is None:
            window = list(ranked_slots)
        else:
            if after_probability is None:
                raise ValueError("after_probability is required together with after_slot_id")
            window = [
                slot
                for slot in ranked_slots
                if slot.probability < after_probability
                or (slot.probability == after_probability and slot.slot_id > after_slot_id)
            ]
        page = tuple(window[:page_size])
        has_next = len(window) > page_size
        return page, has_next

    def stable_softmax(self, logits: list[float], temperature: float = 1.0) -> list[float]:
        return stable_softmax_probs(logits, temperature=temperature)

    def logsumexp(self, values: list[float]) -> float:
        return logsumexp_shifted(values)
