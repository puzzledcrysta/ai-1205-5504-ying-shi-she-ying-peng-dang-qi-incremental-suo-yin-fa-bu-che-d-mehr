from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from studio_bay_index.bay_event_ingestor import BayEventIngestorService, BaySlotEvent
from studio_bay_index.core import StageWalEngine
from studio_bay_index.rigging_seg_builder import RiggingSegBuilderService
from studio_bay_index.stage_epoch_pointer import StageEpochPointerService


def _bay_ev(slot_id: str, title: str = "大型虚拟拍摄棚 天幕墙", cyc: bool = True, announced: str = "2026-12-05T08:00:00Z") -> BaySlotEvent:
    return BaySlotEvent(
        slot_id=slot_id,
        bay_code="STAGE-A1",
        bay_title=title,
        start_utc="2026-12-10T08:00:00Z",
        end_utc="2026-12-10T16:00:00Z",
        announced_utc=announced,
        hold_start_utc=None,
        hold_expire_utc=None,
        grid_height_m=16.5,
        power_kva=1200,
        nc_rating=20,
        cyc_wall=cyc,
        truss_ton=18.0,
        status="AVAILABLE",
    )


class TestRiggingSegBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.wal = StageWalEngine(Path(self._tmp.name) / "seg.db")
        self.pointer = StageEpochPointerService(self.wal)
        self.ingestor = BayEventIngestorService()
        self.builder = RiggingSegBuilderService(self.ingestor, self.pointer)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_builds_inverted_postings_for_rigging_facets(self) -> None:
        ev = _bay_ev("S-1")
        seg, _, hit = self.builder.build_active_segment("SEG-1", 1, "h1", [ev], "2026-12-05T12:00:00Z")
        self.assertFalse(hit)
        self.assertIn("cyc:yes", seg.postings)
        self.assertIn("height:high", seg.postings)
        self.assertIn("power:heavy", seg.postings)
        self.assertIn("虚拟", seg.postings)

    def test_excludes_revoked_and_future_events(self) -> None:
        ev_ok = _bay_ev("S-OK")
        ev_rev = BaySlotEvent("S-REV", "STAGE-B2", "Revoked", "2026-12-10T08:00:00Z", "2026-12-10T12:00:00Z", "2026-12-05T08:00:00Z", None, None, 12.0, 500, 20, False, 10.0, "REVOKED")
        ev_fut = BaySlotEvent("S-FUT", "STAGE-C3", "Future", "2026-12-10T08:00:00Z", "2026-12-10T12:00:00Z", "2026-12-06T08:00:00Z", None, None, 12.0, 500, 20, False, 10.0, "AVAILABLE")
        seg, masked, _ = self.builder.build_active_segment("SEG-1", 1, "h1", [ev_ok, ev_rev, ev_fut], "2026-12-05T12:00:00Z")
        self.assertEqual([d.slot_id for d in seg.docs], ["S-OK"])
        self.assertEqual(masked, ("S-FUT",))

    def test_segment_cache_hit_for_same_gen_and_hash(self) -> None:
        ev = _bay_ev("S-1")
        _, _, hit1 = self.builder.build_active_segment("SEG-1", 1, "h1", [ev], "2026-12-05T12:00:00Z")
        _, _, hit2 = self.builder.build_active_segment("SEG-1", 1, "h1", [ev], "2026-12-05T12:00:00Z")
        self.assertFalse(hit1)
        self.assertTrue(hit2)

    def test_generation_switch_invalidates_segment_cache(self) -> None:
        ev = _bay_ev("S-1")
        self.builder.build_active_segment("SEG-1", 1, "h1", [ev], "2026-12-05T12:00:00Z")
        self.assertEqual(self.builder.cached_segment_count(), 1)
        ptr = self.pointer.active_pointer()
        self.pointer.publish_generation(ptr.active_gen, ["SEG-2"], [ev.as_dict()])
        self.assertEqual(self.builder.cached_segment_count(), 0)
        self.assertEqual(self.builder.cache_flushes, 1)

    def test_tokenize_query_handles_cjk_bigrams_and_latin(self) -> None:
        toks = self.builder.tokenize_query("STAGE-A1 虚拟拍摄")
        self.assertIn("stage-a1", toks)
        self.assertIn("虚拟", toks)
        self.assertIn("拟拍", toks)

    def test_empty_event_list_produces_zero_avg_len(self) -> None:
        seg, _, _ = self.builder.build_active_segment("SEG-EMPTY", 1, "h1", [], "2026-12-05T12:00:00Z")
        self.assertEqual(len(seg.docs), 0)
        self.assertEqual(seg.avg_doc_len, 0.0)


if __name__ == "__main__":
    unittest.main()
