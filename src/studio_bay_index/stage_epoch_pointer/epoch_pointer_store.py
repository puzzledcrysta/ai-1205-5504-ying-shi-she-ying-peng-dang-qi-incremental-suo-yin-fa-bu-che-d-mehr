from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core import (
    GenerationMissingError,
    PointerCasConflict,
    StageWalEngine,
    dump_json_atomic,
    sha256_manifest,
)
from .contracts import StageGenerationPointer


def _now_utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _row_to_pointer(row: sqlite3.Row) -> StageGenerationPointer:
    seg_ids = tuple(json.loads(row["segment_ids_json"]))
    events = tuple(json.loads(row["events_snapshot_json"]))
    return StageGenerationPointer(
        active_gen=int(row["gen_id"]),
        parent_gen=int(row["parent_gen"]),
        config_hash=str(row["config_hash"]),
        segment_ids=seg_ids,
        events_payload=events,
        switched_utc=str(row["switched_utc"]),
        is_active=bool(row["is_active"]),
    )


class EpochPointerStore:
    """Atomic SQLite WAL store for active soundstage index generation pointers."""

    def __init__(self, wal_engine: StageWalEngine, snapshot_file: str | None = None) -> None:
        self.wal = wal_engine
        self.snapshot_file = snapshot_file

    def _load_default_events(self) -> list[dict[str, Any]]:
        sample_path = Path(__file__).resolve().parents[3] / "sample_data" / "bay_schedule_events.json"
        if sample_path.is_file():
            return json.loads(sample_path.read_text(encoding="utf-8"))
        return []

    def ensure_bootstrapped(self) -> StageGenerationPointer:
        conn = self.wal.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM stage_generations WHERE is_active = 1 ORDER BY gen_id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                conn.execute("COMMIT")
                return _row_to_pointer(row)

            events = sorted(self._load_default_events(), key=lambda e: str(e.get("slot_id", "")))
            seg_ids = ["SEG-GEN1-BASE"]
            cfg_hash = sha256_manifest({"segment_ids": seg_ids, "events": events})
            cur = conn.execute(
                """
                INSERT INTO stage_generations (
                    parent_gen, config_hash, segment_ids_json, events_snapshot_json, switched_utc, is_active
                ) VALUES (0, ?, ?, ?, ?, 1)
                """,
                (
                    cfg_hash,
                    json.dumps(seg_ids),
                    json.dumps(events, ensure_ascii=False),
                    _now_utc(),
                ),
            )
            inserted = conn.execute(
                "SELECT * FROM stage_generations WHERE gen_id = ?", (cur.lastrowid,)
            ).fetchone()
            conn.execute("COMMIT")
            ptr = _row_to_pointer(inserted)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        if self.snapshot_file:
            dump_json_atomic(self.snapshot_file, ptr.as_dict())
        return ptr

    def active_pointer(self) -> StageGenerationPointer:
        conn = self.wal.connect()
        try:
            row = conn.execute(
                "SELECT * FROM stage_generations WHERE is_active = 1 ORDER BY gen_id DESC LIMIT 1"
            ).fetchone()
            if row is not None:
                return _row_to_pointer(row)
        finally:
            conn.close()
        return self.ensure_bootstrapped()

    def pointer_at_generation(self, gen_id: int) -> StageGenerationPointer:
        """Load an immutable historical generation snapshot retained for page-cursor replay."""
        conn = self.wal.connect()
        try:
            row = conn.execute(
                "SELECT * FROM stage_generations WHERE gen_id = ?", (int(gen_id),)
            ).fetchone()
        finally:
            conn.close()
        if row is None:
            raise GenerationMissingError(f"Generation {gen_id} not found")
        return _row_to_pointer(row)

    def publish_generation(
        self,
        expected_gen: int,
        segment_ids: list[str],
        events_payload: list[dict[str, Any]],
    ) -> tuple[StageGenerationPointer, int]:
        self.ensure_bootstrapped()
        sorted_segs = sorted({s.strip() for s in segment_ids if s.strip()})
        sorted_events = sorted(events_payload, key=lambda e: str(e.get("slot_id", "")))
        cfg_hash = sha256_manifest({"segment_ids": sorted_segs, "events": sorted_events})

        conn = self.wal.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur_row = conn.execute(
                "SELECT gen_id FROM stage_generations WHERE is_active = 1 ORDER BY gen_id DESC LIMIT 1"
            ).fetchone()
            actual_gen = int(cur_row["gen_id"]) if cur_row else 0
            # Optimistic CAS check on expected_gen before switching active index pointer
            if actual_gen != expected_gen:
                raise PointerCasConflict(expected_gen=expected_gen, actual_gen=actual_gen)

            conn.execute("UPDATE stage_generations SET is_active = 0 WHERE is_active = 1")
            cur = conn.execute(
                """
                INSERT INTO stage_generations (
                    parent_gen, config_hash, segment_ids_json, events_snapshot_json, switched_utc, is_active
                ) VALUES (?, ?, ?, ?, ?, 1)
                """,
                (
                    actual_gen,
                    cfg_hash,
                    json.dumps(sorted_segs),
                    json.dumps(sorted_events, ensure_ascii=False),
                    _now_utc(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM stage_generations WHERE gen_id = ?", (cur.lastrowid,)
            ).fetchone()
            conn.execute("COMMIT")
            ptr = _row_to_pointer(row)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        if self.snapshot_file:
            dump_json_atomic(self.snapshot_file, ptr.as_dict())
        return ptr, actual_gen

    def switch_back_to_generation(self, expected_gen: int, target_gen: int) -> tuple[StageGenerationPointer, int]:
        self.ensure_bootstrapped()
        conn = self.wal.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cur_row = conn.execute(
                "SELECT gen_id FROM stage_generations WHERE is_active = 1 ORDER BY gen_id DESC LIMIT 1"
            ).fetchone()
            actual_gen = int(cur_row["gen_id"]) if cur_row else 0
            if actual_gen != expected_gen:
                raise PointerCasConflict(expected_gen=expected_gen, actual_gen=actual_gen)

            target_row = conn.execute(
                "SELECT * FROM stage_generations WHERE gen_id = ?", (target_gen,)
            ).fetchone()
            if target_row is None:
                raise GenerationMissingError(f"Generation {target_gen} not found")

            conn.execute("UPDATE stage_generations SET is_active = 0 WHERE is_active = 1")
            conn.execute("UPDATE stage_generations SET is_active = 1 WHERE gen_id = ?", (target_gen,))
            restored = conn.execute(
                "SELECT * FROM stage_generations WHERE gen_id = ?", (target_gen,)
            ).fetchone()
            conn.execute("COMMIT")
            ptr = _row_to_pointer(restored)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        if self.snapshot_file:
            dump_json_atomic(self.snapshot_file, ptr.as_dict())
        return ptr, actual_gen
