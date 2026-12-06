from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class ShootSlotQuery:
    query_id: str
    keywords: str
    min_height_m: float = 8.0
    min_power_kva: int = 200
    max_nc_rating: int = 30
    require_cyc_wall: bool = False
    relevant_slot_ids: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["relevant_slot_ids"] = list(self.relevant_slot_ids)
        return d


@dataclass(frozen=True)
class RankedBaySlot:
    slot_id: str
    bay_code: str
    bay_title: str
    start_utc: str
    end_utc: str
    bm25_score: float
    rigging_logit: float
    probability: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SlotRetrievalResult:
    query_id: str
    active_gen: int
    config_hash: str
    ranked_slots: tuple[RankedBaySlot, ...]
    probabilities: tuple[float, ...]
    mrr: float
    ndcg: float
    status_code: str
    zero_div_guarded: bool
    cache_hit: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "active_gen": self.active_gen,
            "config_hash": self.config_hash,
            "ranked_slots": [s.as_dict() for s in self.ranked_slots],
            "probabilities": list(self.probabilities),
            "mrr": self.mrr,
            "ndcg": self.ndcg,
            "status_code": self.status_code,
            "zero_div_guarded": self.zero_div_guarded,
            "cache_hit": self.cache_hit,
        }
