from __future__ import annotations

from datetime import datetime, timezone

from ..core import IntervalCollisionError
from .contracts import BaySlotEvent, IngestedEventStream


def parse_utc(ts: str) -> datetime:
    cleaned = ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def half_open_overlap(a_start: datetime, a_end: datetime, b_start: datetime, b_end: datetime) -> bool:
    """Half-open interval [start, end) overlap check: adjacent boundaries do NOT collide."""
    return a_start < b_end and b_start < a_end


class BayScheduleStreamValidator:
    """Validates half-open soundstage booking intervals and shields future schedule leakage."""

    def validate_interval(self, start_utc: str, end_utc: str) -> tuple[datetime, datetime]:
        s_dt = parse_utc(start_utc)
        e_dt = parse_utc(end_utc)
        if e_dt <= s_dt:
            raise IntervalCollisionError(f"Invalid half-open interval [{start_utc}, {end_utc})")
        return s_dt, e_dt

    def check_overlap_pair(
        self,
        a_start_utc: str,
        a_end_utc: str,
        b_start_utc: str,
        b_end_utc: str,
    ) -> bool:
        a_s, a_e = self.validate_interval(a_start_utc, a_end_utc)
        b_s, b_e = self.validate_interval(b_start_utc, b_end_utc)
        return half_open_overlap(a_s, a_e, b_s, b_e)

    def ingest_stream(
        self,
        events: list[BaySlotEvent],
        as_of_utc: str,
        strict_no_overlap: bool = False,
    ) -> IngestedEventStream:
        watermark_dt = parse_utc(as_of_utc)
        visible: list[BaySlotEvent] = []
        masked_future: list[str] = []
        conflicts: list[dict[str, str]] = []
        per_bay_intervals: dict[str, list[tuple[str, datetime, datetime]]] = {}

        for ev in sorted(events, key=lambda item: (item.bay_code, item.start_utc, item.slot_id)):
            s_dt, e_dt = self.validate_interval(ev.start_utc, ev.end_utc)
            ann_dt = parse_utc(ev.announced_utc)

            # Future-schedule leakage shield: mask events announced after as_of_utc
            if ann_dt > watermark_dt:
                masked_future.append(ev.slot_id)
                continue

            if ev.status != "REVOKED":
                bay_existing = per_bay_intervals.setdefault(ev.bay_code, [])
                collided_with: str | None = None
                for other_id, os_dt, oe_dt in bay_existing:
                    if half_open_overlap(s_dt, e_dt, os_dt, oe_dt):
                        collided_with = other_id
                        break
                if collided_with is not None:
                    conflicts.append(
                        {
                            "bay_code": ev.bay_code,
                            "incoming_slot": ev.slot_id,
                            "conflicting_slot": collided_with,
                            "reason": "HALF_OPEN_INTERVAL_OVERLAP",
                        }
                    )
                    if strict_no_overlap:
                        raise IntervalCollisionError(
                            f"Bay {ev.bay_code} overlap between {ev.slot_id} and {collided_with}"
                        )
                    continue
                bay_existing.append((ev.slot_id, s_dt, e_dt))

            visible.append(ev)

        return IngestedEventStream(
            as_of_utc=as_of_utc,
            visible_events=tuple(visible),
            masked_future_slots=tuple(masked_future),
            overlap_conflicts=tuple(conflicts),
        )
