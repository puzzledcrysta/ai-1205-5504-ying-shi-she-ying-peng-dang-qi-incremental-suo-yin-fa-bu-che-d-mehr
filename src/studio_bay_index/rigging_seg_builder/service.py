from __future__ import annotations

from ..bay_event_ingestor import BayEventIngestorService, BaySlotEvent
from ..stage_epoch_pointer import StageEpochPointerService, StageGenerationPointer
from .contracts import RiggingIndexSegment
from .inverted_segment import InvertedRiggingSegmentBuilder, tokenize_rigging_text


class RiggingSegBuilderService:
    """Public inverted segment builder with generation-bound segment cache."""

    def __init__(
        self,
        ingestor: BayEventIngestorService,
        pointer_service: StageEpochPointerService | None = None,
    ) -> None:
        self._ingestor = ingestor
        self._builder = InvertedRiggingSegmentBuilder()
        self._seg_cache: dict[tuple[int, str, str], RiggingIndexSegment] = {}
        self.cache_flushes: int = 0
        if pointer_service is not None:
            pointer_service.register_consumer("rigging_seg_builder", self.on_generation_switched)

    def on_generation_switched(self, pointer: StageGenerationPointer) -> None:
        self._seg_cache.clear()
        self.cache_flushes += 1

    def cached_segment_count(self) -> int:
        return len(self._seg_cache)

    def build_active_segment(
        self,
        seg_id: str,
        gen_id: int,
        config_hash: str,
        raw_events: list[BaySlotEvent],
        as_of_utc: str,
    ) -> tuple[RiggingIndexSegment, tuple[str, ...], bool]:
        stream = self._ingestor.ingest_events(raw_events, as_of_utc=as_of_utc)
        live_events = [e for e in stream.visible_events if e.status != "REVOKED"]
        cache_key = (gen_id, config_hash, as_of_utc)
        cached = self._seg_cache.get(cache_key)
        if cached is not None:
            return cached, stream.masked_future_slots, True

        # Invalidate old generation segments when generation/config_hash changes
        self._seg_cache.clear()
        segment = self._builder.build_segment(
            seg_id=seg_id,
            gen_id=gen_id,
            config_hash=config_hash,
            events=live_events,
        )
        self._seg_cache[cache_key] = segment
        return segment, stream.masked_future_slots, False

    def tokenize_query(self, keywords: str) -> list[str]:
        return tokenize_rigging_text(keywords)
