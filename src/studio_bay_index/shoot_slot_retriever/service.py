from __future__ import annotations

from ..bay_event_ingestor import BaySlotEvent
from ..bay_tombstone_gc import BayTombstoneGcService, TombstoneBitset
from ..rigging_seg_builder import RiggingIndexSegment, RiggingSegBuilderService
from ..stage_epoch_pointer import StageEpochPointerService, StageGenerationPointer
from .contracts import ShootSlotQuery, SlotRetrievalResult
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

    def _active_view(self, as_of_utc: str) -> tuple[RiggingIndexSegment, TombstoneBitset, bool]:
        ptr = self._pointer.active_pointer()
        key = (ptr.active_gen, ptr.config_hash, as_of_utc)
        cached = self._view_cache.get(key)
        if cached is not None:
            return cached[0], cached[1], True

        # Drop stale view entries when active_gen/config_hash changed
        self._view_cache.clear()
        raw_events = [BaySlotEvent(**ev) for ev in ptr.events_payload]
        seg_id = ptr.segment_ids[0] if ptr.segment_ids else f"SEG-GEN{ptr.active_gen}"
        segment, _, _ = self._seg_builder.build_active_segment(
            seg_id=seg_id,
            gen_id=ptr.active_gen,
            config_hash=ptr.config_hash,
            raw_events=raw_events,
            as_of_utc=as_of_utc,
        )
        bitset = self._gc.build_segment_bitset(segment)
        self._view_cache[key] = (segment, bitset)
        return segment, bitset, False

    def retrieve_single(
        self, query: ShootSlotQuery, as_of_utc: str = "2026-12-05T12:00:00Z"
    ) -> SlotRetrievalResult:
        segment, bitset, hit = self._active_view(as_of_utc)
        terms = self._seg_builder.tokenize_query(query.keywords)
        return self._ranker.score_single_query(
            query=query,
            query_terms=terms,
            segment=segment,
            bitset=bitset,
            cache_hit=hit,
        )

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

    def stable_softmax(self, logits: list[float], temperature: float = 1.0) -> list[float]:
        return stable_softmax_probs(logits, temperature=temperature)

    def logsumexp(self, values: list[float]) -> float:
        return logsumexp_shifted(values)
