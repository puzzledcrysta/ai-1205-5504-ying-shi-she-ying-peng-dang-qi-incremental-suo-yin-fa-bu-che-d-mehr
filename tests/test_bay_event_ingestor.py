from __future__ import annotations

import unittest

from studio_bay_index.bay_event_ingestor import BayEventIngestorService, BaySlotEvent
from studio_bay_index.core import IntervalCollisionError


def _evt(
    slot_id: str,
    bay: str = "STAGE-A1",
    start: str = "2026-12-10T08:00:00Z",
    end: str = "2026-12-10T12:00:00Z",
    announced: str = "2026-12-05T08:00:00Z",
    status: str = "AVAILABLE",
) -> BaySlotEvent:
    return BaySlotEvent(
        slot_id=slot_id,
        bay_code=bay,
        bay_title="Soundstage Bay",
        start_utc=start,
        end_utc=end,
        announced_utc=announced,
        hold_start_utc=None,
        hold_expire_utc=None,
        grid_height_m=15.0,
        power_kva=1000,
        nc_rating=20,
        cyc_wall=True,
        truss_ton=16.0,
        status=status,
    )


class TestBayEventIngestor(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = BayEventIngestorService()

    def test_half_open_adjacent_vs_overlapping_intervals(self) -> None:
        # [08:00, 12:00) and [12:00, 16:00) are adjacent (no overlap); [11:00, 14:00) collides
        self.assertFalse(
            self.svc.intervals_collide(
                "2026-12-10T08:00:00Z",
                "2026-12-10T12:00:00Z",
                "2026-12-10T12:00:00Z",
                "2026-12-10T16:00:00Z",
            )
        )
        self.assertTrue(
            self.svc.intervals_collide(
                "2026-12-10T08:00:00Z",
                "2026-12-10T12:00:00Z",
                "2026-12-10T11:00:00Z",
                "2026-12-10T14:00:00Z",
            )
        )

    def test_future_schedule_leakage_shield(self) -> None:
        # events announced after as_of_utc watermark must be masked out
        ev_now = _evt("S-NOW", announced="2026-12-05T10:00:00Z")
        ev_future = _evt("S-FUTURE", bay="STAGE-B2", announced="2026-12-06T08:00:00Z")
        stream = self.svc.ingest_events([ev_now, ev_future], as_of_utc="2026-12-05T12:00:00Z")
        self.assertEqual([e.slot_id for e in stream.visible_events], ["S-NOW"])
        self.assertEqual(stream.masked_future_slots, ("S-FUTURE",))

    def test_strict_overlap_raises_collision_error(self) -> None:
        e1 = _evt("S1", start="2026-12-10T08:00:00Z", end="2026-12-10T12:00:00Z")
        e2 = _evt("S2", start="2026-12-10T10:00:00Z", end="2026-12-10T14:00:00Z")
        with self.assertRaises(IntervalCollisionError):
            self.svc.ingest_events([e1, e2], as_of_utc="2026-12-05T12:00:00Z", strict_no_overlap=True)

    def test_zero_length_or_inverted_interval_rejected(self) -> None:
        with self.assertRaises(IntervalCollisionError):
            self.svc.intervals_collide(
                "2026-12-10T12:00:00Z",
                "2026-12-10T12:00:00Z",
                "2026-12-10T14:00:00Z",
                "2026-12-10T16:00:00Z",
            )

    def test_different_bays_same_time_do_not_conflict(self) -> None:
        e1 = _evt("S1", bay="STAGE-A1")
        e2 = _evt("S2", bay="STAGE-B2")
        stream = self.svc.ingest_events([e1, e2], as_of_utc="2026-12-05T12:00:00Z", strict_no_overlap=True)
        self.assertEqual(len(stream.visible_events), 2)

    def test_revoked_event_does_not_block_new_slot(self) -> None:
        rev = _evt("S-OLD", status="REVOKED")
        new = _evt("S-NEW", status="AVAILABLE")
        stream = self.svc.ingest_events([rev, new], as_of_utc="2026-12-05T12:00:00Z", strict_no_overlap=True)
        self.assertEqual(len(stream.overlap_conflicts), 0)
        self.assertEqual(len(stream.visible_events), 2)


if __name__ == "__main__":
    unittest.main()
