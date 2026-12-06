from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from studio_bay_index import StudioBayIndexEngine
from studio_bay_index.server import build_studio_http_server
from studio_bay_index.shoot_slot_retriever import ShootSlotQuery


class TestEndToEndStudioBayIndex(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "e2e_studio.db"
        self.engine = StudioBayIndexEngine(self.db_path, snapshot_dir=self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_full_pipeline_search_hold_revoke_and_reconcile(self) -> None:
        q = ShootSlotQuery("Q-SND", "同期声棚 静音", min_height_m=10.0, min_power_kva=400, relevant_slot_ids=("SLOT-STAGE-B-03",))
        before = self.engine.search_bays(q, as_of_utc="2026-12-05T12:00:00Z")
        self.assertEqual(before["retrieval"]["ranked_slots"][0]["slot_id"], "SLOT-STAGE-B-03")

        ptr = self.engine.pointer.active_pointer()
        voucher = self.engine.hold_ctrl.revoke_expired_holds(expected_gen=ptr.active_gen, now_utc="2026-12-05T12:00:00Z")
        self.assertIsNotNone(voucher)
        after = self.engine.search_bays(q, as_of_utc="2026-12-05T12:00:00Z")
        after_ids = {s["slot_id"] for s in after["retrieval"]["ranked_slots"]}
        self.assertNotIn("SLOT-STAGE-B-03", after_ids)
        self.assertTrue(after["reconcile"]["parity_ok"])

    def test_generation_switch_propagates_across_three_downstream_modules(self) -> None:
        self.engine.search_bays(ShootSlotQuery("Q1", "虚拟拍摄棚"), as_of_utc="2026-12-05T12:00:00Z")
        self.assertEqual(self.engine.seg_builder.cached_segment_count(), 1)
        self.assertEqual(self.engine.retriever.cached_view_count(), 1)
        self.assertEqual(self.engine.reconciler.cached_report_count(), 1)

        ptr = self.engine.pointer.active_pointer()
        outcome = self.engine.pointer.publish_generation(
            expected_gen=ptr.active_gen,
            segment_ids=["SEG-GEN2"],
            events_payload=list(ptr.events_payload[:2]),
        )
        self.assertEqual(
            set(outcome.invalidated_consumers),
            {"rigging_seg_builder", "shoot_slot_retriever", "bay_index_reconciler"},
        )
        self.assertEqual(self.engine.seg_builder.cached_segment_count(), 0)
        self.assertEqual(self.engine.retriever.cached_view_count(), 0)
        self.assertEqual(self.engine.reconciler.cached_report_count(), 0)

    def test_cli_demo_exits_zero_and_returns_voucher(self) -> None:
        root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [sys.executable, "-m", "studio_bay_index.cli", "demo"],
            cwd=str(root),
            env={"PYTHONPATH": str(root / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"},
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "demo")
        self.assertIsNotNone(payload["rollback_voucher"])

    def test_cli_degraded_exits_zero_and_validates_invariants(self) -> None:
        root = Path(__file__).resolve().parents[1]
        proc = subprocess.run(
            [sys.executable, "-m", "studio_bay_index.cli", "degraded"],
            cwd=str(root),
            env={"PYTHONPATH": str(root / "src"), "PATH": "/usr/bin:/bin:/usr/local/bin"},
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["mode"], "degraded")
        self.assertTrue(payload["adjacent_interval_allowed"])
        self.assertTrue(payload["overlapping_interval_detected"])
        self.assertTrue(payload["stale_pointer_cas_rejected"])

    def test_http_server_endpoints_and_cas_conflict(self) -> None:
        srv = build_studio_http_server(host="127.0.0.1", port=0, db_path=self.db_path)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["status"], "ok")

            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/studio/bays/search",
                data=json.dumps({"keywords": "虚拟拍摄棚 天幕墙", "min_height_m": 14.0, "require_cyc_wall": True}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                out = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(out["reconcile"]["parity_ok"])

            stale = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/v1/studio/holds/revoke-expired",
                data=json.dumps({"expected_gen": 999}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(stale, timeout=3)
            self.assertEqual(ctx.exception.code, 409)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_generation_and_vouchers_survive_restart(self) -> None:
        ptr = self.engine.pointer.active_pointer()
        self.engine.hold_ctrl.revoke_expired_holds(expected_gen=ptr.active_gen, now_utc="2026-12-05T12:00:00Z")
        reopened = StudioBayIndexEngine(self.db_path)
        self.assertEqual(reopened.pointer.active_pointer().active_gen, 2)
        self.assertEqual(len(reopened.hold_ctrl.recent_vouchers()), 1)


if __name__ == "__main__":
    unittest.main()
