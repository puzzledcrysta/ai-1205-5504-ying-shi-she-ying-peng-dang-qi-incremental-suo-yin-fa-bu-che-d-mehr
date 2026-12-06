from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from studio_bay_index import StudioBayIndexEngine
from studio_bay_index.server import build_studio_http_server
from studio_bay_index.shoot_slot_retriever import ShootSlotQuery
from studio_bay_index.slot_page_cursor import (
    PaginationCrewMismatch,
    PaginationCrewMissing,
    PaginationCursorExpired,
    PaginationFilterMismatch,
    PaginationPageSizeMismatch,
    PaginationScopeMismatch,
    PaginationTokenMalformed,
    PaginationTokenTampered,
)

WATERMARK = "2026-12-05T12:00:00Z"


def _publish(engine: StudioBayIndexEngine, events: list[dict], segment: str = "SEG-GEN-NEXT") -> None:
    ptr = engine.pointer.active_pointer()
    engine.pointer.publish_generation(ptr.active_gen, [segment], events)


class TestSlotPageCursorSearch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.engine = StudioBayIndexEngine(Path(self._tmp.name) / "page.db", snapshot_dir=self._tmp.name)
        self.query = ShootSlotQuery("Q-PAGE", "虚拟拍摄棚 绿幕棚 同期声棚", min_height_m=8.0)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_keyset_pages_cover_each_slot_exactly_once_in_stable_order(self) -> None:
        p1 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=2,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        self.assertEqual(p1.page_index, 0)
        self.assertTrue(p1.has_next)
        self.assertIsNotNone(p1.next_cursor)
        self.assertEqual([s.rank_position for s in p1.slots], [1, 2])

        p2 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=2, cursor=p1.next_cursor,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        self.assertEqual(p2.page_index, 1)
        self.assertFalse(p2.has_next)
        self.assertIsNone(p2.next_cursor)
        self.assertEqual(p2.slots[0].rank_position, 3)

        seen = [s.slot_id for s in p1.slots] + [s.slot_id for s in p2.slots]
        full = self.engine.retriever.retrieve_single(self.query, as_of_utc=WATERMARK)
        self.assertEqual(seen, [s.slot_id for s in full.ranked_slots])
        self.assertEqual(len(seen), len(set(seen)))

    def test_repeated_request_for_same_page_returns_identical_result(self) -> None:
        p1 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=1,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        again = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=1, cursor=p1.next_cursor,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        replay = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=1, cursor=p1.next_cursor,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        self.assertFalse(again.replayed)
        self.assertTrue(replay.replayed)
        self.assertEqual(
            [s.as_dict() for s in again.slots], [s.as_dict() for s in replay.slots]
        )
        self.assertEqual(again.page_fingerprint, replay.page_fingerprint)

    def test_concurrent_publish_cannot_split_a_page_and_anchor_order_stays_frozen(self) -> None:
        p1 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=2,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        anchor_ids = [s.slot_id for s in p1.slots]
        barrier = threading.Barrier(2)
        captured: dict[str, list[str]] = {}

        def walk_page_two() -> None:
            barrier.wait()
            page = self.engine.search_bays_page(
                crew_id="CREW-7", query=self.query, page_size=2, cursor=p1.next_cursor,
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )
            captured["walk"] = [s.slot_id for s in page.slots]

        def publish_new_slot() -> None:
            barrier.wait()
            ptr = self.engine.pointer.active_pointer()
            events = [dict(ev) for ev in ptr.events_payload]
            events.append(
                {
                    "slot_id": "SLOT-NEW-99", "bay_code": "STAGE-Z9", "bay_title": "新增天幕棚",
                    "start_utc": "2026-12-20T08:00:00Z", "end_utc": "2026-12-20T16:00:00Z",
                    "announced_utc": "2026-12-05T10:00:00Z", "hold_start_utc": None,
                    "hold_expire_utc": None, "grid_height_m": 14.0, "power_kva": 900,
                    "nc_rating": 22, "cyc_wall": True, "truss_ton": 12.0, "status": "AVAILABLE",
                }
            )
            _publish(self.engine, events, segment="SEG-GEN2-NEW")

        t1 = threading.Thread(target=walk_page_two)
        t2 = threading.Thread(target=publish_new_slot)
        t1.start(); t2.start(); t1.join(); t2.join()

        # Page one remains the frozen anchor slice even after the active generation moved on.
        p1_refetch = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=2,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        self.assertEqual([s.slot_id for s in p1_refetch.slots], anchor_ids)
        self.assertEqual(p1_refetch.anchor_gen, 2)  # fresh first page pins the new generation

        # Continued walk still reads gen-1 ordering; the concurrently added slot never splits it.
        page2 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=2, cursor=p1.next_cursor,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        self.assertEqual(page2.anchor_gen, 1)
        self.assertEqual(captured["walk"], [s.slot_id for s in page2.slots])
        all_walked = anchor_ids + captured["walk"]
        self.assertNotIn("SLOT-NEW-99", all_walked)
        self.assertEqual(len(all_walked), len(set(all_walked)))
        self.assertEqual(page2.change.new_slot_ids, ("SLOT-NEW-99",))
        self.assertTrue(page2.change.refresh_available)

    def test_withdrawn_slot_is_marked_in_place_not_silently_dropped(self) -> None:
        p1 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=1,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        ptr = self.engine.pointer.active_pointer()
        events = [dict(ev) for ev in ptr.events_payload]
        for ev in events:
            if ev["slot_id"] == "SLOT-STAGE-B-03":
                ev["status"] = "REVOKED"
        _publish(self.engine, events, segment="SEG-GEN2-REVOKED")

        page2 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=1, cursor=p1.next_cursor,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        page3 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=1, cursor=page2.next_cursor,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        revoked_rows = [s for s in page3.slots if s.slot_id == "SLOT-STAGE-B-03"]
        self.assertEqual(len(revoked_rows), 1)
        self.assertEqual(revoked_rows[0].lifecycle_state, "WITHDRAWN")
        self.assertEqual(revoked_rows[0].withdrawn_reason, "REVOKED")
        self.assertIn("SLOT-STAGE-B-03", page3.change.withdrawn_slot_ids)
        # Anchor ordering/positions stay identical across the walk.
        full_anchor = self.engine.retriever.ranked_view(
            self.query, self.engine.pointer.pointer_at_generation(1), WATERMARK
        )
        walked = [s.slot_id for s in p1.slots] + [s.slot_id for s in page2.slots] + [s.slot_id for s in page3.slots]
        self.assertEqual(walked, [s.slot_id for s in full_anchor.ranked_slots])

    def test_cursor_rejects_cross_crew_cross_filter_cross_scope_and_tampering(self) -> None:
        p1 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=2,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        token = p1.next_cursor

        with self.assertRaises(PaginationCrewMissing):
            self.engine.search_bays_page(
                crew_id="  ", query=self.query, page_size=2, as_of_utc=WATERMARK
            )
        with self.assertRaises(PaginationCrewMismatch):
            self.engine.search_bays_page(
                crew_id="CREW-OTHER", query=self.query, page_size=2, cursor=token,
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )
        other_filter = ShootSlotQuery("Q-PAGE", self.query.keywords, min_height_m=12.0)
        with self.assertRaises(PaginationFilterMismatch):
            self.engine.search_bays_page(
                crew_id="CREW-7", query=other_filter, page_size=2, cursor=token,
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )
        with self.assertRaises(PaginationPageSizeMismatch):
            self.engine.search_bays_page(
                crew_id="CREW-7", query=self.query, page_size=1, cursor=token,
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )
        with self.assertRaises(PaginationScopeMismatch):
            self.engine.reconcile_page(
                crew_id="CREW-7", page_size=2, cursor=token,
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )
        with self.assertRaises(PaginationTokenMalformed):
            self.engine.search_bays_page(
                crew_id="CREW-7", query=self.query, page_size=2, cursor="not-a-cursor",
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )
        body, _, sig = token.rpartition(".")
        tampered = body[::-1] + "." + sig
        with self.assertRaises(PaginationTokenTampered):
            self.engine.search_bays_page(
                crew_id="CREW-7", query=self.query, page_size=2, cursor=tampered,
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )

    def test_expired_cursor_is_explicitly_rejected_but_fresh_first_page_works(self) -> None:
        p1 = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=2,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        with self.assertRaises(PaginationCursorExpired):
            self.engine.search_bays_page(
                crew_id="CREW-7", query=self.query, page_size=2, cursor=p1.next_cursor,
                now_utc="2026-12-05T12:20:00Z", as_of_utc=WATERMARK,
            )
        # Starting a new query/walk is always allowed.
        fresh = self.engine.search_bays_page(
            crew_id="CREW-7", query=self.query, page_size=2,
            now_utc="2026-12-05T12:20:00Z", as_of_utc=WATERMARK,
        )
        self.assertEqual(fresh.page_index, 0)
        self.assertIsNotNone(fresh.next_cursor)


class TestSlotPageCursorReconcile(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.engine = StudioBayIndexEngine(Path(self._tmp.name) / "recpage.db", snapshot_dir=self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_reconcile_pages_walk_ledger_order_and_marks_index_presence(self) -> None:
        p1 = self.engine.reconcile_page(
            crew_id="CREW-9", page_size=2, now_utc=WATERMARK, as_of_utc=WATERMARK
        )
        self.assertEqual(p1.scope, "RECONCILE")
        self.assertEqual([r.ledger_position for r in p1.rows], [1, 2])
        self.assertTrue(all(r.present_in_index for r in p1.rows))

        p2 = self.engine.reconcile_page(
            crew_id="CREW-9", page_size=2, cursor=p1.next_cursor,
            now_utc=WATERMARK, as_of_utc=WATERMARK,
        )
        ids = [r.slot_id for r in p1.rows] + [r.slot_id for r in p2.rows]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(3, len(ids))
        self.assertFalse(p2.has_next)

    def test_reconcile_cursor_rejects_search_scope_and_other_crew(self) -> None:
        p1 = self.engine.reconcile_page(
            crew_id="CREW-9", page_size=1, now_utc=WATERMARK, as_of_utc=WATERMARK
        )
        q = ShootSlotQuery("Q-X", "棚")
        with self.assertRaises(PaginationScopeMismatch):
            self.engine.search_bays_page(
                crew_id="CREW-9", query=q, page_size=1, cursor=p1.next_cursor,
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )
        with self.assertRaises(PaginationCrewMismatch):
            self.engine.reconcile_page(
                crew_id="CREW-INTRUDER", page_size=1, cursor=p1.next_cursor,
                now_utc=WATERMARK, as_of_utc=WATERMARK,
            )

    def test_cursor_secret_is_per_database_and_rejects_foreign_tokens(self) -> None:
        other_tmp = tempfile.TemporaryDirectory()
        try:
            other = StudioBayIndexEngine(Path(other_tmp.name) / "other.db")
            p1 = self.engine.reconcile_page(
                crew_id="CREW-9", page_size=1, now_utc=WATERMARK, as_of_utc=WATERMARK
            )
            with self.assertRaises(PaginationTokenTampered):
                other.reconcile_page(
                    crew_id="CREW-9", page_size=1, cursor=p1.next_cursor,
                    now_utc=WATERMARK, as_of_utc=WATERMARK,
                )
        finally:
            other_tmp.cleanup()


class TestSlotPageCursorHttp(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "http.db"
        self.engine = StudioBayIndexEngine(self.db_path, snapshot_dir=self._tmp.name)
        self.srv = build_studio_http_server(host="127.0.0.1", port=0, db_path=self.db_path)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _post(self, path: str, payload: dict) -> tuple[int, dict]:
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=3) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_http_paged_search_walk_and_explicit_rejection_codes(self) -> None:
        code, page1 = self._post(
            "/api/v1/studio/bays/search/pages",
            {"crew_id": "CREW-7", "keywords": "棚", "page_size": 1, "now_utc": WATERMARK, "as_of_utc": WATERMARK},
        )
        self.assertEqual(code, 200)
        self.assertIn("next_cursor", page1)

        code, page2 = self._post(
            "/api/v1/studio/bays/search/pages",
            {"crew_id": "CREW-7", "keywords": "棚", "page_size": 1,
             "cursor": page1["next_cursor"], "now_utc": WATERMARK, "as_of_utc": WATERMARK},
        )
        self.assertEqual(code, 200)
        self.assertNotEqual(page1["slots"][0]["slot_id"], page2["slots"][0]["slot_id"])

        code, bad_crew = self._post(
            "/api/v1/studio/bays/search/pages",
            {"crew_id": "CREW-X", "keywords": "棚", "page_size": 1,
             "cursor": page1["next_cursor"], "now_utc": WATERMARK, "as_of_utc": WATERMARK},
        )
        self.assertEqual(code, 403)
        self.assertEqual(bad_crew["error"], "PAGE_CURSOR_CREW_MISMATCH")

        code, missing_crew = self._post(
            "/api/v1/studio/bays/search/pages",
            {"keywords": "棚", "page_size": 1, "now_utc": WATERMARK},
        )
        self.assertEqual(missing_crew["error"], "PAGE_CREW_ID_REQUIRED")

        code, expired = self._post(
            "/api/v1/studio/bays/search/pages",
            {"crew_id": "CREW-7", "keywords": "棚", "page_size": 1,
             "cursor": page1["next_cursor"], "now_utc": "2026-12-05T13:00:00Z", "as_of_utc": WATERMARK},
        )
        self.assertEqual(code, 410)
        self.assertEqual(expired["error"], "PAGE_CURSOR_EXPIRED")

    def test_http_reconcile_pages_endpoint(self) -> None:
        code, page1 = self._post(
            "/api/v1/studio/reconcile/pages",
            {"crew_id": "CREW-9", "page_size": 2, "now_utc": WATERMARK, "as_of_utc": WATERMARK},
        )
        self.assertEqual(code, 200)
        self.assertEqual(page1["scope"], "RECONCILE")
        self.assertTrue(page1["has_next"])


if __name__ == "__main__":
    unittest.main()
