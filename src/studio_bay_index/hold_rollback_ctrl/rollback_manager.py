from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..bay_event_ingestor import BayEventIngestorService
from ..core import StageWalEngine, dump_json_atomic
from .contracts import HoldExpirationDecision, HoldRollbackVoucher


def _utc_now_str() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class HoldRollbackManager:
    """Evaluates half-open rigging hold timeouts and persists withdrawal rollback vouchers."""

    def __init__(
        self,
        wal_engine: StageWalEngine,
        ingestor: BayEventIngestorService,
        voucher_snapshot: str | Path | None = None,
    ) -> None:
        self.wal = wal_engine
        self.ingestor = ingestor
        self.voucher_snapshot = Path(voucher_snapshot) if voucher_snapshot else None

    def inspect_holds(
        self, events_payload: tuple[dict[str, Any], ...], now_utc: str
    ) -> list[HoldExpirationDecision]:
        now_dt = self.ingestor.parse_timestamp_utc(now_utc)
        decisions: list[HoldExpirationDecision] = []
        for ev in events_payload:
            if ev.get("status") != "HOLD" or not ev.get("hold_expire_utc"):
                continue
            start_s = str(ev.get("hold_start_utc") or ev["announced_utc"])
            expire_s = str(ev["hold_expire_utc"])
            start_dt = self.ingestor.parse_timestamp_utc(start_s)
            expire_dt = self.ingestor.parse_timestamp_utc(expire_s)
            # Half-open hold validity [hold_start_utc, hold_expire_utc): now >= expire triggers revoke
            active = start_dt <= now_dt < expire_dt
            expired = now_dt >= expire_dt
            if not active and expired:
                decisions.append(
                    HoldExpirationDecision(
                        slot_id=str(ev["slot_id"]),
                        bay_code=str(ev["bay_code"]),
                        hold_start_utc=start_s,
                        hold_expire_utc=expire_s,
                        checked_utc=now_utc,
                        is_expired=True,
                    )
                )
            else:
                decisions.append(
                    HoldExpirationDecision(
                        slot_id=str(ev["slot_id"]),
                        bay_code=str(ev["bay_code"]),
                        hold_start_utc=start_s,
                        hold_expire_utc=expire_s,
                        checked_utc=now_utc,
                        is_expired=False,
                    )
                )
        return decisions

    def record_voucher(
        self,
        from_gen: int,
        to_gen: int,
        config_hash: str,
        revoked_slot_ids: list[str],
        invalidated_consumers: tuple[str, ...],
    ) -> HoldRollbackVoucher:
        voucher = HoldRollbackVoucher(
            voucher_id=f"HOLD-RB-{uuid.uuid4().hex[:12].upper()}",
            from_gen=from_gen,
            to_gen=to_gen,
            config_hash=config_hash,
            revoked_slot_ids=tuple(sorted(revoked_slot_ids)),
            invalidated_consumers=invalidated_consumers,
            issued_utc=_utc_now_str(),
        )
        conn = self.wal.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO hold_rollback_vouchers (
                    voucher_id, from_gen, to_gen, config_hash, revoked_slots_json, issued_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    voucher.voucher_id,
                    voucher.from_gen,
                    voucher.to_gen,
                    voucher.config_hash,
                    json.dumps(list(voucher.revoked_slot_ids), ensure_ascii=False),
                    voucher.issued_utc,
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

        if self.voucher_snapshot:
            dump_json_atomic(self.voucher_snapshot, voucher.as_dict())
        return voucher

    def list_vouchers(self, limit: int = 20) -> list[HoldRollbackVoucher]:
        conn = self.wal.connect()
        try:
            rows = conn.execute(
                "SELECT * FROM hold_rollback_vouchers ORDER BY rowid DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        finally:
            conn.close()
        return [
            HoldRollbackVoucher(
                voucher_id=str(r["voucher_id"]),
                from_gen=int(r["from_gen"]),
                to_gen=int(r["to_gen"]),
                config_hash=str(r["config_hash"]),
                revoked_slot_ids=tuple(json.loads(r["revoked_slots_json"])),
                invalidated_consumers=(),
                issued_utc=str(r["issued_utc"]),
            )
            for r in rows
        ]
