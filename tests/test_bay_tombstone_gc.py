from __future__ import annotations

import unittest

from studio_bay_index.bay_event_ingestor import BayEventIngestorService, BaySlotEvent
from studio_bay_index.bay_tombstone_gc import BayTombstoneGcService
from studio_bay_index.rigging_seg_builder import RiggingSegBuilderService


def _slot(slot_id: str, bay: str, start_hr: int, status: str = "AVAILABLE") -> BaySlotEvent:
    return BaySlotEvent(
        slot_id=slot_id,
        bay_code=bay,
        bay_title=f"Bay {slot_id}",
        start_utc=f"2026-12-10T{start_hr:02d}:00:00Z",
        end_utc=f"2026-12-10T{start_hr + 2:02d}:00:00Z",
        announced_utc="2026-12-05T08:00:00Z",
        hold_start_utc=None,
        hold_expire_utc=None,
        grid_height_m=15.0,
        power_kva=900,
        nc_rating=20,
        cyc_wall=True,
        truss_ton=15.0,
        status=status,
    )


class TestBayTombstoneGc(unittest.TestCase):
    def setUp(self) -> None:
        self.ingestor = BayEventIngestorService()
        self.seg_builder = RiggingSegBuilderService(self.ingestor)
        self.gc = BayTombstoneGcService(compaction_threshold=0.35)

    def test_bitset_marks_deleted_slots_accurately(self) -> None:
        seg, _, _ = self.seg_builder.build_active_segment(
            "SEG-1", 1, "h1", [_slot("S1", "A1", 8), _slot("S2", "A1", 10)], "2026-12-05T12:00:00Z"
        )
        self.gc.mark_revoked(["S1"])
        bs = self.gc.build_segment_bitset(seg)
        self.assertTrue(bs.is_deleted(0))
        self.assertFalse(bs.is_deleted(1))
        live = self.gc.filter_live_docs(seg, bs)
        self.assertEqual([d.slot_id for d in live], ["S2"])

    def test_compaction_purges_tombstones_without_resurrection(self) -> None:
        seg1, _, _ = self.seg_builder.build_active_segment(
            "SEG-1", 1, "h1", [_slot("S1", "A1", 8), _slot("S2", "A1", 10)], "2026-12-05T12:00:00Z"
        )
        seg2, _, _ = self.seg_builder.build_active_segment(
            "SEG-2", 2, "h2", [_slot("S1", "B2", 8), _slot("S3", "C3", 12)], "2026-12-05T12:00:00Z"
        )
        self.gc.mark_revoked(["S1"])
        bs1 = self.gc.build_segment_bitset(seg1)
        bs2 = self.gc.build_segment_bitset(seg2)
        compacted, stats = self.gc.compact_segments(
            [(seg1, bs1), (seg2, bs2)],
            target_seg_id="SEG-COMPACT",
            target_gen_id=3,
            target_config_hash="h3",
        )
        self.assertEqual([d.slot_id for d in compacted.docs], ["S2", "S3"])
        self.assertEqual(stats.docs_after, 2)
        self.assertEqual(stats.docs_purged, 2)

    def test_needs_compaction_threshold(self) -> None:
        seg, _, _ = self.seg_builder.build_active_segment(
            "SEG-1", 1, "h1", [_slot("S1", "A1", 8), _slot("S2", "A1", 10), _slot("S3", "B2", 8)], "2026-12-05T12:00:00Z"
        )
        bs_low = self.gc.build_segment_bitset(seg, extra_deleted=set())
        self.assertFalse(self.gc.needs_compaction(bs_low))
        bs_high = self.gc.build_segment_bitset(seg, extra_deleted={"S1", "S2"})
        self.assertTrue(self.gc.needs_compaction(bs_high))

    def test_compacted_postings_reindex_doc_indices(self) -> None:
        seg, _, _ = self.seg_builder.build_active_segment(
            "SEG-1", 1, "h1", [_slot("S1", "A1", 8), _slot("S2", "A1", 10)], "2026-12-05T12:00:00Z"
        )
        self.gc.mark_revoked(["S1"])
        bs = self.gc.build_segment_bitset(seg)
        compacted, _ = self.gc.compact_segments([(seg, bs)], "SEG-C", 2, "h2")
        self.assertEqual(compacted.docs[0].doc_idx, 0)
        for plist in compacted.postings.values():
            for idx, _ in plist:
                self.assertEqual(idx, 0)

    def test_clear_revoked_registry(self) -> None:
        self.gc.mark_revoked(["S1", "S2"])
        self.assertEqual(len(self.gc.revoked_slot_ids()), 2)
        self.gc.clear_revoked_registry()
        self.assertEqual(len(self.gc.revoked_slot_ids()), 0)

    def test_empty_segment_compaction_safe(self) -> None:
        seg, _, _ = self.seg_builder.build_active_segment("SEG-E", 1, "h1", [], "2026-12-05T12:00:00Z")
        bs = self.gc.build_segment_bitset(seg)
        compacted, stats = self.gc.compact_segments([(seg, bs)], "SEG-C", 2, "h2")
        self.assertEqual(len(compacted.docs), 0)
        self.assertEqual(stats.docs_purged, 0)


if __name__ == "__main__":
    unittest.main()
