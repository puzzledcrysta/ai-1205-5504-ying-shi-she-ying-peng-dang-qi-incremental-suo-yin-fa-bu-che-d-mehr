from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class StageGenerationPointer:
    active_gen: int
    parent_gen: int
    config_hash: str
    segment_ids: tuple[str, ...]
    events_payload: tuple[dict[str, Any], ...]
    switched_utc: str
    is_active: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "active_gen": self.active_gen,
            "parent_gen": self.parent_gen,
            "config_hash": self.config_hash,
            "segment_ids": list(self.segment_ids),
            "events_payload": list(self.events_payload),
            "switched_utc": self.switched_utc,
            "is_active": self.is_active,
        }


@dataclass(frozen=True)
class PointerSwitchOutcome:
    pointer: StageGenerationPointer
    previous_gen: int
    invalidated_consumers: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "pointer": self.pointer.as_dict(),
            "previous_gen": self.previous_gen,
            "invalidated_consumers": list(self.invalidated_consumers),
        }
