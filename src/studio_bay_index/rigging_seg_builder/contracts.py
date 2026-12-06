from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class BayDocRecord:
    doc_idx: int
    slot_id: str
    bay_code: str
    bay_title: str
    start_utc: str
    end_utc: str
    grid_height_m: float
    power_kva: int
    nc_rating: int
    cyc_wall: bool
    truss_ton: float
    status: str
    doc_length: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RiggingIndexSegment:
    seg_id: str
    gen_id: int
    config_hash: str
    postings: dict[str, tuple[tuple[int, int], ...]]
    docs: tuple[BayDocRecord, ...]
    avg_doc_len: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "seg_id": self.seg_id,
            "gen_id": self.gen_id,
            "config_hash": self.config_hash,
            "postings": {term: [list(pair) for pair in plist] for term, plist in self.postings.items()},
            "docs": [d.as_dict() for d in self.docs],
            "avg_doc_len": self.avg_doc_len,
        }
