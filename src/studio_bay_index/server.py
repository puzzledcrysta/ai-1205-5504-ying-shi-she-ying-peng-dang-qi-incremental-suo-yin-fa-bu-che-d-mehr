from __future__ import annotations

import argparse
import json
import os
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from . import StudioBayIndexEngine
from .core import GenerationMissingError, IntervalCollisionError, PointerCasConflict
from .shoot_slot_retriever import ShootSlotQuery
from .slot_page_cursor import PaginationError


class StudioHttpDispatcher:
    """Method-name dispatcher serving soundstage incremental index & hold rollback APIs."""

    ROUTE_CATALOG = (
        ("GET", "/healthz", "get_healthz"),
        ("GET", "/routes", "get_routes"),
        ("GET", "/api/v1/studio/generation/active", "get_active_generation"),
        ("POST", "/api/v1/studio/generation/publish", "post_publish_generation"),
        ("POST", "/api/v1/studio/holds/revoke-expired", "post_revoke_expired_holds"),
        ("POST", "/api/v1/studio/generation/rollback", "post_rollback_generation"),
        ("POST", "/api/v1/studio/bays/search", "post_search_bays"),
        ("POST", "/api/v1/studio/bays/search/pages", "post_search_bays_page"),
        ("GET", "/api/v1/studio/reconcile", "get_reconcile"),
        ("POST", "/api/v1/studio/reconcile/pages", "post_reconcile_page"),
    )

    def __init__(self, engine: StudioBayIndexEngine) -> None:
        self.engine = engine

    def invoke(self, http_method: str, raw_target: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        parsed = urlparse(raw_target)
        query = parse_qs(parsed.query)
        method_up = http_method.upper()
        fn_name: str | None = None
        for r_method, r_path, target_name in self.ROUTE_CATALOG:
            if r_method == method_up and r_path == parsed.path:
                fn_name = target_name
                break
        if fn_name is None:
            return HTTPStatus.NOT_FOUND, {"error": "ENDPOINT_MISSING", "path": parsed.path}

        handler = getattr(self, fn_name)
        try:
            return HTTPStatus.OK, handler(body, query)
        except PointerCasConflict as conflict:
            return HTTPStatus.CONFLICT, {
                "error": "GENERATION_CAS_CONFLICT",
                "expected_gen": conflict.expected_gen,
                "actual_gen": conflict.actual_gen,
            }
        except GenerationMissingError as missing:
            return HTTPStatus.NOT_FOUND, {"error": "GENERATION_NOT_FOUND", "detail": str(missing)}
        except PaginationError as page_error:
            return page_error.http_status, {
                "error": page_error.error_code,
                "detail": str(page_error),
            }
        except (IntervalCollisionError, KeyError, TypeError, ValueError) as bad:
            return HTTPStatus.BAD_REQUEST, {"error": "INVALID_PAYLOAD", "detail": str(bad)}

    def get_healthz(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        ptr = self.engine.pointer.active_pointer()
        return {
            "status": "ok",
            "service": "studio_bay_index",
            "active_gen": ptr.active_gen,
            "config_hash": ptr.config_hash,
        }

    def get_routes(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        return {
            "routes": [{"method": m, "path": p} for (m, p, _) in self.ROUTE_CATALOG]
        }

    def get_active_generation(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        return self.engine.pointer.active_pointer().as_dict()

    def post_publish_generation(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        outcome = self.engine.pointer.publish_generation(
            expected_gen=int(body["expected_gen"]),
            segment_ids=list(body["segment_ids"]),
            events_payload=list(body["events_payload"]),
        )
        return outcome.as_dict()

    def post_revoke_expired_holds(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        voucher = self.engine.hold_ctrl.revoke_expired_holds(
            expected_gen=int(body["expected_gen"]),
            now_utc=str(body.get("now_utc", "2026-12-05T12:00:00Z")),
        )
        return {"revoked": voucher is not None, "voucher": voucher.as_dict() if voucher else None}

    def post_rollback_generation(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        voucher = self.engine.hold_ctrl.rollback_to_generation(
            expected_gen=int(body["expected_gen"]),
            target_gen=int(body["target_gen"]),
            reason_slots=body.get("reason_slots"),
        )
        return voucher.as_dict()

    def post_search_bays(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        q = ShootSlotQuery(
            query_id=str(body.get("query_id", "API-Q")),
            keywords=str(body.get("keywords", "")),
            min_height_m=float(body.get("min_height_m", 8.0)),
            min_power_kva=int(body.get("min_power_kva", 200)),
            max_nc_rating=int(body.get("max_nc_rating", 30)),
            require_cyc_wall=bool(body.get("require_cyc_wall", False)),
            relevant_slot_ids=tuple(body.get("relevant_slot_ids", [])),
        )
        as_of = body.get("as_of_utc")
        return self.engine.search_bays(q, as_of_utc=str(as_of) if as_of else None)

    def post_search_bays_page(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        q = ShootSlotQuery(
            query_id=str(body.get("query_id", "API-PAGE-Q")),
            keywords=str(body.get("keywords", "")),
            min_height_m=float(body.get("min_height_m", 8.0)),
            min_power_kva=int(body.get("min_power_kva", 200)),
            max_nc_rating=int(body.get("max_nc_rating", 30)),
            require_cyc_wall=bool(body.get("require_cyc_wall", False)),
            relevant_slot_ids=tuple(body.get("relevant_slot_ids", [])),
        )
        page = self.engine.search_bays_page(
            crew_id=body.get("crew_id"),
            query=q,
            page_size=int(body.get("page_size", 20)),
            cursor=body.get("cursor"),
            now_utc=body.get("now_utc"),
            as_of_utc=body.get("as_of_utc"),
        )
        return page.as_dict()

    def post_reconcile_page(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        page = self.engine.reconcile_page(
            crew_id=body.get("crew_id"),
            page_size=int(body.get("page_size", 20)),
            cursor=body.get("cursor"),
            now_utc=body.get("now_utc"),
            as_of_utc=body.get("as_of_utc"),
        )
        return page.as_dict()

    def get_reconcile(self, body: dict[str, Any], query: dict[str, list[str]]) -> dict[str, Any]:
        as_of = query.get("as_of_utc", ["2026-12-05T12:00:00Z"])[0]
        report = self.engine.reconciler.run_reconcile(as_of_utc=as_of)
        return {
            "current": report.as_dict(),
            "history": [r.as_dict() for r in self.engine.reconciler.recent_reports(limit=10)],
        }


def build_studio_http_server(
    host: str = "127.0.0.1",
    port: int = 8000,
    db_path: str | Path | None = None,
) -> ThreadingHTTPServer:
    resolved_db = Path(db_path) if db_path else Path(
        os.environ.get("STUDIO_WAL_DB") or Path(tempfile.gettempdir()) / "studio_bays.db"
    )
    dispatcher = StudioHttpDispatcher(StudioBayIndexEngine(resolved_db))

    class StudioHandler(BaseHTTPRequestHandler):
        def _send(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            code, payload = dispatcher.invoke("GET", self.path, {})
            self._send(code, payload)

        def do_POST(self) -> None:
            n = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(n) if n > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as exc:
                self._send(HTTPStatus.BAD_REQUEST, {"error": "JSON_PARSE_FAILED", "detail": str(exc)})
                return
            code, payload = dispatcher.invoke("POST", self.path, body)
            self._send(code, payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return ThreadingHTTPServer((host, port), StudioHandler)


def main() -> None:
    ap = argparse.ArgumentParser(description="Studio Bay Index HTTP API")
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--port", type=int, default=int(os.environ.get("STUDIO_HTTP_PORT", "8000")))
    ap.add_argument("--db-path", default=None)
    ns = ap.parse_args()
    srv = build_studio_http_server(host=ns.host, port=ns.port, db_path=ns.db_path)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
