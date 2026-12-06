from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from studio_bay_index.bay_event_ingestor import BayEventIngestorService
from studio_bay_index.bay_tombstone_gc import BayTombstoneGcService
from studio_bay_index.core import PointerCasConflict, StageWalEngine
from studio_bay_index.hold_rollback_ctrl import HoldRollbackCtrlService
from studio_bay_index.stage_epoch_pointer import StageEpochPointerService


class TestHoldRollbackCtrl(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.wal = StageWalEngine(Path(self._tmp.name) / "hold.db")
        self.ingestor = BayEventIngestorService()
        self.pointer = StageEpochPointerService(self.wal)
        self.gc = BayTombstoneGcService()
        self.snap = Path(self._tmp.name) / "voucher.json"
        self.ctrl = HoldRollbackCtrlService(
            self.wal, self.ingestor, self.pointer, self.gc, voucher_snapshot=str(self.snap)
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_half_open_hold_timeout_boundaries(self) -> None:
        # SLOT-STAGE-B-03 has hold [07:00Z, 11:00Z); 10:59:59Z is active, 11:00:00Z is expired
        before_exp = self.ctrl.inspect_active_holds("2026-12-05T10:59:59Z")
        at_exp = self.ctrl.inspect_active_holds("2026-12-05T11:00:00Z")
        self.assertEqual(len(before_exp), 1)
        self.assertFalse(before_exp[0].is_expired)
        self.assertTrue(at_exp[0].is_expired)

    def test_revoke_expired_holds_switches_generation_and_marks_tombstone(self) -> None:
        ptr = self.pointer.active_pointer()
        voucher = self.ctrl.revoke_expired_holds(expected_gen=ptr.active_gen, now_utc="2026-12-05T11:00:00Z")
        self.assertIsNotNone(voucher)
        assert voucher is not None
        self.assertEqual(voucher.from_gen, 1)
        self.assertEqual(voucher.to_gen, 2)
        self.assertIn("SLOT-STAGE-B-03", voucher.revoked_slot_ids)
        self.assertIn("SLOT-STAGE-B-03", self.gc.revoked_slot_ids())

    def test_no_expired_holds_returns_none_and_keeps_gen(self) -> None:
        ptr = self.pointer.active_pointer()
        voucher = self.ctrl.revoke_expired_holds(expected_gen=ptr.active_gen, now_utc="2026-12-05T09:00:00Z")
        self.assertIsNone(voucher)
        self.assertEqual(self.pointer.active_pointer().active_gen, 1)

    def test_rollback_to_generation_issues_voucher(self) -> None:
        p1 = self.pointer.active_pointer()
        self.ctrl.revoke_expired_holds(expected_gen=p1.active_gen, now_utc="2026-12-05T12:00:00Z")
        rb = self.ctrl.rollback_to_generation(expected_gen=2, target_gen=1, reason_slots=["SLOT-STAGE-B-03"])
        self.assertEqual(rb.from_gen, 2)
        self.assertEqual(rb.to_gen, 1)
        self.assertEqual(self.pointer.active_pointer().active_gen, 1)

    def test_stale_expected_gen_during_revoke_raises_cas_conflict(self) -> None:
        with self.assertRaises(PointerCasConflict):
            self.ctrl.revoke_expired_holds(expected_gen=99, now_utc="2026-12-05T12:00:00Z")

    def test_voucher_persisted_in_wal_and_atomic_json(self) -> None:
        ptr = self.pointer.active_pointer()
        voucher = self.ctrl.revoke_expired_holds(expected_gen=ptr.active_gen, now_utc="2026-12-05T12:00:00Z")
        assert voucher is not None
        vouchers = self.ctrl.recent_vouchers(limit=5)
        self.assertEqual(len(vouchers), 1)
        self.assertEqual(vouchers[0].voucher_id, voucher.voucher_id)
        self.assertTrue(self.snap.is_file())
        parsed = json.loads(self.snap.read_text(encoding="utf-8"))
        self.assertEqual(parsed["voucher_id"], voucher.voucher_id)


if __name__ == "__main__":
    unittest.main()
