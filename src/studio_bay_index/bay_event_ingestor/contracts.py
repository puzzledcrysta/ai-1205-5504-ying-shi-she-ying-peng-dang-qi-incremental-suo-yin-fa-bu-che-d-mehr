from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum
from typing import Any


class BaySlotStatus(str, Enum):
    AVAILABLE = "AVAILABLE"
    HOLD = "HOLD"
    BOOKED = "BOOKED"
    REVOKED = "REVOKED"


@dataclass(frozen=True)
class BaySlotEvent:
    slot_id: str
    bay_code: str
    bay_title: str
    start_utc: str
    end_utc: str
    announced_utc: str
    hold_start_utc: str | None
    hold_expire_utc: str | None
    grid_height_m: float
    power_kva: int
    nc_rating: int
    cyc_wall: bool
    truss_ton: float
    status: str = "AVAILABLE"

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class IngestedEventStream:
    as_of_utc: str
    visible_events: tuple[BaySlotEvent, ...]
    masked_future_slots: tuple[str, ...]
    overlap_conflicts: tuple[dict[str, str], ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "as_of_utc": self.as_of_utc,
            "visible_events": [e.as_dict() for e in self.visible_events],
            "masked_future_slots": list(self.masked_future_slots),
            "overlap_conflicts": list(self.overlap_conflicts),
        }
