from __future__ import annotations

from .contracts import BaySlotEvent, IngestedEventStream
from .slot_stream import BayScheduleStreamValidator, parse_utc


class BayEventIngestorService:
    """Public stream ingestor enforcing half-open intervals and temporal leakage shields."""

    def __init__(self) -> None:
        self._validator = BayScheduleStreamValidator()

    def ingest_events(
        self,
        events: list[BaySlotEvent],
        as_of_utc: str,
        strict_no_overlap: bool = False,
    ) -> IngestedEventStream:
        return self._validator.ingest_stream(
            events=events,
            as_of_utc=as_of_utc,
            strict_no_overlap=strict_no_overlap,
        )

    def intervals_collide(
        self,
        a_start_utc: str,
        a_end_utc: str,
        b_start_utc: str,
        b_end_utc: str,
    ) -> bool:
        return self._validator.check_overlap_pair(a_start_utc, a_end_utc, b_start_utc, b_end_utc)

    def parse_timestamp_utc(self, ts: str):
        return parse_utc(ts)
