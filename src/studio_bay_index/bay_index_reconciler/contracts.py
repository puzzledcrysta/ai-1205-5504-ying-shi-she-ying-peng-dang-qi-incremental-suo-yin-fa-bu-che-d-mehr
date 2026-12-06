from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class ReconcileReport:
    report_id: str
    active_gen: int
    config_hash: str
    as_of_utc: str
    ledger_live_count: int
    index_live_count: int
    masked_future_count: int
    revoked_count: int
    overlap_conflicts: int
    parity_ok: bool
    cache_hit: bool
    checked_utc: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)
