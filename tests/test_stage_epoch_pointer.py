from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from studio_bay_index.core import (
    GenerationMissingError,
    PointerCasConflict,
    StageWalEngine,
)
from studio_bay_index.stage_epoch_pointer import StageEpochPointerService


class TestStageEpochPointer(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.wal = StageWalEngine(Path(self._tmp.name) / "ptr.db")
        self.snap = Path(self._tmp.name) / "active_gen.json"
        self.svc = StageEpochPointerService(self.wal, snapshot_file=str(self.snap))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_bootstrap_wal_mode_and_initial_gen(self) -> None:
        ptr = self.svc.active_pointer()
        self.assertEqual(ptr.active_gen, 1)
        self.assertEqual(len(ptr.config_hash), 64)
        conn = self.wal.connect()
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(str(mode).lower(), "wal")

    def test_cas_optimistic_lock_rejects_stale_pointer_switch(self) -> None:
        # stale expected_gen rejected atomically via BEGIN IMMEDIATE
        p1 = self.svc.active_pointer()
        out2 = self.svc.publish_generation(p1.active_gen, ["SEG-GEN2"], list(p1.events_payload))
        self.assertEqual(out2.pointer.active_gen, 2)
        with self.assertRaises(PointerCasConflict) as ctx:
            self.svc.publish_generation(p1.active_gen, ["SEG-STALE"], [])
        self.assertEqual(ctx.exception.actual_gen, 2)
        self.assertEqual(self.svc.active_pointer().active_gen, 2)

    def test_deterministic_config_hash_for_reordered_segments(self) -> None:
        p1 = self.svc.active_pointer()
        o1 = self.svc.publish_generation(p1.active_gen, ["SEG-A", "SEG-B"], list(p1.events_payload))
        o2 = self.svc.publish_generation(o1.pointer.active_gen, ["SEG-B", "SEG-A"], list(p1.events_payload))
        self.assertEqual(o1.pointer.config_hash, o2.pointer.config_hash)

    def test_rollback_generation_restores_pointer_and_hash(self) -> None:
        p1 = self.svc.active_pointer()
        o2 = self.svc.publish_generation(p1.active_gen, ["SEG-GEN2"], [])
        rb = self.svc.rollback_generation(o2.pointer.active_gen, p1.active_gen)
        self.assertEqual(rb.pointer.active_gen, p1.active_gen)
        self.assertEqual(rb.pointer.config_hash, p1.config_hash)

    def test_rollback_missing_generation_raises(self) -> None:
        p1 = self.svc.active_pointer()
        with self.assertRaises(GenerationMissingError):
            self.svc.rollback_generation(p1.active_gen, 999)

    def test_consumer_hook_notified_and_snapshot_written(self) -> None:
        observed = []
        self.svc.register_consumer("mock_consumer", lambda ptr: observed.append(ptr.active_gen))
        p1 = self.svc.active_pointer()
        out = self.svc.publish_generation(p1.active_gen, ["SEG-2"], [])
        self.assertEqual(observed, [2])
        self.assertEqual(out.invalidated_consumers, ("mock_consumer",))
        self.assertTrue(self.snap.is_file())
        data = json.loads(self.snap.read_text(encoding="utf-8"))
        self.assertEqual(data["active_gen"], 2)


if __name__ == "__main__":
    unittest.main()
