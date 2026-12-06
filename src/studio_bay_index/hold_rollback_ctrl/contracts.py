from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class HoldExpirationDecision:
    slot_id: str
    bay_code: str
    hold_start_utc: str
    hold_expire_utc: str
    checked_utc: str
    is_expired: bool

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class HoldRollbackVoucher:
    voucher_id: str
    from_gen: int
    to_gen: int
    config_hash: str
    revoked_slot_ids: tuple[str, ...]
    invalidated_consumers: tuple[str, ...]
    issued_utc: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "voucher_id": self.voucher_id,
            "from_gen": self.from_gen,
            "to_gen": self.to_gen,
            "config_hash": self.config_hash,
            "revoked_slot_ids": list(self.revoked_slot_ids),
            "invalidated_consumers": list(self.invalidated_consumers),
            "issued_utc": self.issued_utc,
        }
