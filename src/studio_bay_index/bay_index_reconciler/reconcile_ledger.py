from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from ..bay_event_ingestor import BayEventIngestorService, BaySlotEvent
from ..core import StageWalEngine, dump_json_atomic
from ..shoot_slot_retriever import ShootSlotQuery, ShootSlotRetrieverService
from ..stage_epoch_pointer.contracts import StageGenerationPointer
from .contracts import ReconcileReport


def _utc_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class BayParityReconciler:
    """Reconciles active index generation views against SQLite WAL schedule events."""

    def __init__(
        self,
        wal_engine: StageWalEngine,
        ingestor: BayEventIngestorService,
        retriever: ShootSlotRetrieverService,
        snapshot_path: str | Path | None = None,
    ) -> None:
        self.wal = wal_engine
        self.ingestor = ingestor
        self.retriever = retriever
        self.snapshot_path = Path(snapshot_path) if snapshot_path else None

    def reconcile(
        self,
        pointer: StageGenerationPointer,
        as_of_utc: str,
        cache_hit: bool,
    ) -> ReconcileReport:
        events = [BaySlotEvent(**ev) for ev in pointer.events_payload]
        stream = self.ingestor.ingest_events(events, as_of_utc=as_of_utc)
        ledger_live = [e for e in stream.visible_events if e.status != "REVOKED"]
        revoked_n = sum(1 for e in events if e.status == "REVOKED")

        probe_query = ShootSlotQuery(
            query_id="RECONCILE-PROBE",
            keywords="",
            min_height_m=0.0,
            min_power_kva=0,
            max_nc_rating=100,
            require_cyc_wall=False,
        )
        retrieval = self.retriever.retrieve_single(probe_query, as_of_utc=as_of_utc)
        index_live_ids = {s.slot_id for s in retrieval.ranked_slots}
        ledger_live_ids = {e.slot_id for e in ledger_live}
        parity_ok = (index_live_ids == ledger_live_ids) and (len(stream.overlap_conflicts) == 0)

        checked_ts = _utc_iso()
        report = ReconcileReport(
            report_id=f"REC-{uuid.uuid4().hex[:12].upper()}",
            active_gen=pointer.active_gen,
            config_hash=pointer.config_hash,
            as_of_utc=as_of_utc,
            ledger_live_count=len(ledger_live_ids),
            index_live_count=len(index_live_ids),
            masked_future_count=len(stream.masked_future_slots),
            revoked_count=revoked_n,
            overlap_conflicts=len(stream.overlap_conflicts),
            parity_ok=parity_ok,
            cache_hit=cache_hit,
            checked_utc=checked_ts,
        )

        conn = self.wal.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO bay_reconcile_reports (
                    report_id, active_gen, config_hash, parity_ok, report_json, checked_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    report.report_id,
                    report.active_gen,
                    report.config_hash,
                    1 if report.parity_ok else 0,
                    json.dumps(report.as_dict(), ensure_ascii=False),
                    report.checked_utc,
                ),
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

        if self.snapshot_path:
            dump_json_atomic(self.snapshot_path, report.as_dict())
        return report

    def list_reports(self, limit: int = 20) -> list[ReconcileReport]:
        conn = self.wal.connect()
        try:
            rows = conn.execute(
                "SELECT report_json FROM bay_reconcile_reports ORDER BY rowid DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        finally:
            conn.close()
        return [ReconcileReport(**json.loads(row["report_json"])) for row in rows]
