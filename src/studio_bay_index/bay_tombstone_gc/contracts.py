from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class TombstoneBitset:
    seg_id: str
    deleted_mask: int
    deleted_slot_ids: tuple[str, ...]
    doc_capacity: int

    def is_deleted(self, doc_idx: int) -> bool:
        return bool((self.deleted_mask >> doc_idx) & 1)

    def deleted_ratio(self) -> float:
        if self.doc_capacity <= 0:
            return 0.0
        return len(self.deleted_slot_ids) / self.doc_capacity

    def as_dict(self) -> dict[str, Any]:
        return {
            "seg_id": self.seg_id,
            "deleted_mask": self.deleted_mask,
            "deleted_slot_ids": list(self.deleted_slot_ids),
            "doc_capacity": self.doc_capacity,
            "deleted_ratio": round(self.deleted_ratio(), 4),
        }


@dataclass(frozen=True)
class CompactionStats:
    source_seg_ids: tuple[str, ...]
    target_seg_id: str
    docs_before: int
    docs_purged: int
    docs_after: int

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["source_seg_ids"] = list(self.source_seg_ids)
        return d
