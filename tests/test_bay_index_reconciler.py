from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from studio_bay_index.bay_event_ingestor import BayEventIngestorService
from studio_bay_index.bay_index_reconciler import BayIndexReconcilerService
from studio_bay_index.bay_tombstone_gc import BayTombstoneGcService
from studio_bay_index.core import StageWalEngine
from studio_bay_index.rigging_seg_builder import RiggingSegBuilderService
from studio_bay_index.shoot_slot_retriever import ShootSlotRetrieverService
from studio_bay_index.stage_epoch_pointer import StageEpochPointerService


class TestBayIndexReconciler(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.wal = StageWalEngine(Path(self._tmp.name) / "rec.db")
        self.ingestor = BayEventIngestorService()
        self.pointer = StageEpochPointerService(self.wal)
        self.seg_builder = RiggingSegBuilderService(self.ingestor, self.pointer)
        self.gc = BayTombstoneGcService()
        self.retriever = ShootSlotRetrieverService(self.pointer, self.seg_builder, self.gc)
        self.snap = Path(self._tmp.name) / "reconcile.json"
        self.reconciler = BayIndexReconcilerService(
            self.wal, self.ingestor, self.pointer, self.retriever, snapshot_path=str(self.snap)
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reconcile_verifies_ledger_and_index_parity(self) -> None:
        rep = self.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z")
        self.assertTrue(rep.parity_ok)
        self.assertEqual(rep.ledger_live_count, 3)
        self.assertEqual(rep.index_live_count, 3)
        self.assertEqual(rep.masked_future_count, 1)

    def test_reconcile_cache_hit_and_generation_invalidation(self) -> None:
        r1 = self.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z")
        r2 = self.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)

        ptr = self.pointer.active_pointer()
        self.pointer.publish_generation(ptr.active_gen, ["SEG-2"], list(ptr.events_payload[:2]))
        self.assertEqual(self.reconciler.cached_report_count(), 0)
        r3 = self.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z")
        self.assertFalse(r3.cache_hit)
        self.assertEqual(r3.active_gen, 2)
        self.assertTrue(r3.parity_ok)

    def test_future_watermark_unlocks_future_event_when_time_advances(self) -> None:
        rep = self.reconciler.run_reconcile(as_of_utc="2026-12-06T10:00:00Z")
        self.assertEqual(rep.masked_future_count, 0)
        self.assertEqual(rep.ledger_live_count, 4)
        self.assertTrue(rep.parity_ok)

    def test_reconcile_reports_persisted_in_sqlite_and_json(self) -> None:
        rep = self.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z")
        history = self.reconciler.recent_reports(limit=5)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0].report_id, rep.report_id)
        self.assertTrue(self.snap.is_file())
        parsed = json.loads(self.snap.read_text(encoding="utf-8"))
        self.assertEqual(parsed["report_id"], rep.report_id)

    def test_revoked_event_counted_and_excluded_from_live_index(self) -> None:
        ptr = self.pointer.active_pointer()
        events = [dict(ev) for ev in ptr.events_payload]
        events[2]["status"] = "REVOKED"
        self.pointer.publish_generation(ptr.active_gen, ["SEG-2"], events)
        rep = self.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z")
        self.assertEqual(rep.revoked_count, 1)
        self.assertEqual(rep.ledger_live_count, 2)
        self.assertEqual(rep.index_live_count, 2)
        self.assertTrue(rep.parity_ok)

    def test_overlap_conflict_detected_when_corrupt_schedule_published(self) -> None:
        ptr = self.pointer.active_pointer()
        events = [dict(ev) for ev in ptr.events_payload]
        dup = dict(events[0])
        dup["slot_id"] = "SLOT-OVERLAP"
        events.append(dup)
        self.pointer.publish_generation(ptr.active_gen, ["SEG-CORRUPT"], events)
        rep = self.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z")
        self.assertEqual(rep.overlap_conflicts, 1)
        self.assertFalse(rep.parity_ok)


if __name__ == "__main__":
    unittest.main()
