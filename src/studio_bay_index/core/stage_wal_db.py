from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class StudioIndexError(Exception):
    """Base exception raised by studio soundstage indexing engine."""


class PointerCasConflict(StudioIndexError):
    """Raised when generation pointer switch fails optimistic CAS check."""

    def __init__(self, expected_gen: int, actual_gen: int) -> None:
        super().__init__(f"Generation pointer CAS conflict: expected={expected_gen}, actual={actual_gen}")
        self.expected_gen = expected_gen
        self.actual_gen = actual_gen


class GenerationMissingError(StudioIndexError):
    """Raised when rollback targets a non-existent index generation."""


class IntervalCollisionError(StudioIndexError):
    """Raised when booking interval overlaps or violates half-open invariants."""


def sha256_manifest(manifest: Any) -> str:
    encoded = json.dumps(manifest, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def dump_json_atomic(path: str | Path, payload: Any) -> Path:
    dest = Path(path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(prefix=".stage_", suffix=".json", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, dest)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return dest


def load_studio_defaults(override: str | Path | None = None) -> dict[str, Any]:
    path = Path(override) if override else Path(
        os.environ.get("STUDIO_CFG_PATH")
        or Path(__file__).resolve().parents[3] / "configs" / "studio_index_defaults.json"
    )
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return {
        "bm25_k1": 1.4,
        "bm25_b": 0.72,
        "softmax_temperature": 1.10,
        "compaction_tombstone_ratio": 0.35,
        "default_as_of_utc": "2026-12-05T12:00:00Z",
        "min_clear_height_m": 8.0,
        "page_cursor_ttl_seconds": 900,
    }


class StageWalEngine:
    """SQLite WAL backing engine for studio bay schedules, generations, and rollback vouchers."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_tables()

    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), isolation_level=None, timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    def _ensure_tables(self) -> None:
        conn = self.connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS stage_generations (
                    gen_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    parent_gen INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    segment_ids_json TEXT NOT NULL,
                    events_snapshot_json TEXT NOT NULL,
                    switched_utc TEXT NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS hold_rollback_vouchers (
                    voucher_id TEXT PRIMARY KEY,
                    from_gen INTEGER NOT NULL,
                    to_gen INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    revoked_slots_json TEXT NOT NULL,
                    issued_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS bay_reconcile_reports (
                    report_id TEXT PRIMARY KEY,
                    active_gen INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    parity_ok INTEGER NOT NULL,
                    report_json TEXT NOT NULL,
                    checked_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS page_cursor_secrets (
                    secret_key TEXT PRIMARY KEY,
                    secret_value TEXT NOT NULL,
                    created_utc TEXT NOT NULL
                );
                """
            )
        finally:
            conn.close()

    def get_or_create_cursor_secret(self, secret_key: str = "page_cursor_hmac_v1") -> str:
        """Return the per-database HMAC secret, creating it once so cursors survive restarts."""
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT secret_value FROM page_cursor_secrets WHERE secret_key = ?",
                (secret_key,),
            ).fetchone()
            if row is not None:
                conn.execute("COMMIT")
                return str(row["secret_value"])
            secret = hashlib.sha256(os.urandom(64)).hexdigest()
            conn.execute(
                "INSERT INTO page_cursor_secrets (secret_key, secret_value, created_utc) VALUES (?, ?, ?)",
                (secret_key, secret, datetime.now(timezone.utc).isoformat()),
            )
            conn.execute("COMMIT")
            return secret
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
