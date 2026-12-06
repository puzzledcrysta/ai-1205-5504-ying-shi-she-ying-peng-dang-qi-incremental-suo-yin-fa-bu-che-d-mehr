from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any

from . import StudioBayIndexEngine
from .bay_event_ingestor import BaySlotEvent
from .core import IntervalCollisionError, PointerCasConflict
from .shoot_slot_retriever import ShootSlotQuery


def _demo_flow(db_path: str | None) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[2]
    reqs = json.loads((root / "sample_data" / "crew_search_requests.json").read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory() as tmp:
        target = Path(db_path) if db_path else Path(tmp) / "studio_demo.db"
        engine = StudioBayIndexEngine(target, snapshot_dir=target.parent)
        ptr1 = engine.pointer.active_pointer()

        queries = [
            ShootSlotQuery(
                query_id=r["query_id"],
                keywords=r["keywords"],
                min_height_m=float(r["min_height_m"]),
                min_power_kva=int(r["min_power_kva"]),
                max_nc_rating=int(r["max_nc_rating"]),
                require_cyc_wall=bool(r["require_cyc_wall"]),
                relevant_slot_ids=tuple(r.get("relevant_slot_ids", [])),
            )
            for r in reqs
        ]
        batch_before = [res.as_dict() for res in engine.retriever.retrieve_batch(queries, as_of_utc="2026-12-05T12:00:00Z")]
        rec_before = engine.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z").as_dict()

        # Revoke timed-out rigging hold at 12:00Z (hold_expire_utc=11:00Z)
        voucher = engine.hold_ctrl.revoke_expired_holds(
            expected_gen=ptr1.active_gen,
            now_utc="2026-12-05T12:00:00Z",
        )
        batch_after = [res.as_dict() for res in engine.retriever.retrieve_batch(queries, as_of_utc="2026-12-05T12:00:00Z")]
        rec_after = engine.reconciler.run_reconcile(as_of_utc="2026-12-05T12:00:00Z").as_dict()

        return {
            "mode": "demo",
            "initial_gen": ptr1.active_gen,
            "initial_hash": ptr1.config_hash,
            "rollback_voucher": voucher.as_dict() if voucher else None,
            "batch_before_revoke": batch_before,
            "reconcile_before": rec_before,
            "batch_after_revoke": batch_after,
            "reconcile_after": rec_after,
        }


def _degraded_flow(db_path: str | None) -> dict[str, Any]:
    root = Path(__file__).resolve().parents[2]
    dirty = json.loads((root / "sample_data" / "dirty_studio_edge_cases.json").read_text(encoding="utf-8"))

    with tempfile.TemporaryDirectory() as tmp:
        target = Path(db_path) if db_path else Path(tmp) / "studio_degraded.db"
        engine = StudioBayIndexEngine(target, snapshot_dir=target.parent)
        ptr1 = engine.pointer.active_pointer()

        db_case = dirty["dirty_events"][0]
        adjacent_ok = not engine.ingestor.intervals_collide(
            db_case["existing_interval"][0],
            db_case["existing_interval"][1],
            db_case["adjacent_interval"][0],
            db_case["adjacent_interval"][1],
        )
        overlap_blocked = engine.ingestor.intervals_collide(
            db_case["existing_interval"][0],
            db_case["existing_interval"][1],
            db_case["overlapping_interval"][0],
            db_case["overlapping_interval"][1],
        )

        # Zero-hit retrieval safety check
        zh = dirty["dirty_events"][1]
        zero_hit_res = engine.retriever.retrieve_single(
            ShootSlotQuery(
                query_id="ZH-1",
                keywords=zh["keywords"],
                min_height_m=float(zh["min_height_m"]),
                min_power_kva=int(zh["min_power_kva"]),
                require_cyc_wall=bool(zh["require_cyc_wall"]),
            )
        ).as_dict()

        # CAS conflict check
        cas_rejected = False
        try:
            engine.pointer.publish_generation(
                expected_gen=ptr1.active_gen + 55,
                segment_ids=["SEG-BAD"],
                events_payload=[],
            )
        except PointerCasConflict:
            cas_rejected = True

        # Strict interval collision check
        strict_collision = False
        try:
            engine.ingestor.ingest_events(
                [
                    BaySlotEvent("A", "BAY-1", "t", "2026-12-10T08:00:00Z", "2026-12-10T16:00:00Z", "2026-12-05T08:00:00Z", None, None, 12.0, 500, 20, True, 10.0),
                    BaySlotEvent("B", "BAY-1", "t", "2026-12-10T15:00:00Z", "2026-12-10T18:00:00Z", "2026-12-05T08:00:00Z", None, None, 12.0, 500, 20, True, 10.0),
                ],
                as_of_utc="2026-12-05T12:00:00Z",
                strict_no_overlap=True,
            )
        except IntervalCollisionError:
            strict_collision = True

        return {
            "mode": "degraded",
            "adjacent_interval_allowed": adjacent_ok,
            "overlapping_interval_detected": overlap_blocked,
            "strict_collision_raised": strict_collision,
            "zero_hit_result": zero_hit_res,
            "stale_pointer_cas_rejected": cas_rejected,
        }


def _search_bays_cmd(keywords: str, min_height: float, min_power: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        engine = StudioBayIndexEngine(Path(tmp) / "search.db")
        q = ShootSlotQuery(
            query_id="CLI-SEARCH",
            keywords=keywords,
            min_height_m=min_height,
            min_power_kva=min_power,
        )
        return engine.search_bays(q)


def _paged_search_cmd(crew_id: str, keywords: str, page_size: int, max_pages: int) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as tmp:
        engine = StudioBayIndexEngine(Path(tmp) / "paged.db")
        q = ShootSlotQuery(query_id="CLI-PAGED", keywords=keywords)
        pages: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max(1, max_pages)):
            page = engine.search_bays_page(
                crew_id=crew_id, query=q, page_size=page_size, cursor=cursor
            )
            pages.append(page.as_dict())
            cursor = page.next_cursor
            if cursor is None:
                break
        return {"mode": "paged-search", "crew_id": crew_id, "pages": pages}


def _rollback_holds_cmd(db_path: str, expected_gen: int, now_utc: str) -> dict[str, Any]:
    engine = StudioBayIndexEngine(db_path)
    voucher = engine.hold_ctrl.revoke_expired_holds(expected_gen=expected_gen, now_utc=now_utc)
    return {"revoked": voucher is not None, "voucher": voucher.as_dict() if voucher else None}


def cli_main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="studio_bay_index", description="Studio Bay Index CLI")
    sub = parser.add_subparsers(dest="action", required=True)

    p_demo = sub.add_parser("demo", help="Run incremental bay index & hold-timeout rollback demo")
    p_demo.add_argument("--db-path", default=None)

    p_deg = sub.add_parser("degraded", help="Run overlap, zero-hit, and CAS conflict demo")
    p_deg.add_argument("--db-path", default=None)

    p_srch = sub.add_parser("search-bays", help="Search available soundstage slots")
    p_srch.add_argument("--keywords", required=True)
    p_srch.add_argument("--min-height", type=float, default=10.0)
    p_srch.add_argument("--min-power", type=int, default=400)

    p_page = sub.add_parser("paged-search", help="Browse candidate slots page by page with a signed cursor")
    p_page.add_argument("--crew-id", required=True)
    p_page.add_argument("--keywords", default="")
    p_page.add_argument("--page-size", type=int, default=2)
    p_page.add_argument("--max-pages", type=int, default=10)

    p_rb = sub.add_parser("rollback-holds", help="Revoke timed-out rigging holds and switch generation")
    p_rb.add_argument("--db-path", required=True)
    p_rb.add_argument("--expected-gen", type=int, required=True)
    p_rb.add_argument("--now-utc", default="2026-12-05T12:00:00Z")

    args = parser.parse_args(argv)
    if args.action == "demo":
        out = _demo_flow(args.db_path)
    elif args.action == "degraded":
        out = _degraded_flow(args.db_path)
    elif args.action == "search-bays":
        out = _search_bays_cmd(args.keywords, args.min_height, args.min_power)
    elif args.action == "paged-search":
        out = _paged_search_cmd(args.crew_id, args.keywords, args.page_size, args.max_pages)
    elif args.action == "rollback-holds":
        out = _rollback_holds_cmd(args.db_path, args.expected_gen, args.now_utc)
    else:
        parser.error(f"Unknown action {args.action}")
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
