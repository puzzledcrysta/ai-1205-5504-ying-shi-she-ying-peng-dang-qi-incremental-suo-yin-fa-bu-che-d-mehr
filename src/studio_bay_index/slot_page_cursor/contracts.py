from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

from ..core import StudioIndexError

SEARCH_SCOPE = "SEARCH"
RECONCILE_SCOPE = "RECONCILE"

LIFECYCLE_LIVE = "LIVE"
LIFECYCLE_WITHDRAWN = "WITHDRAWN"

WITHDRAWN_REVOKED = "REVOKED"
WITHDRAWN_SCHEDULE = "SCHEDULE_WITHDRAWN"

# Arbitration rule (see docs/PAGINATION.md): the anchor generation freezes ordering
# and page boundaries; the active generation only adjudicates per-slot liveness.
ARBITRATION_POLICY = (
    "ANCHOR_ORDER_FROZEN: 锚点世代冻结排序与翻页边界，活跃世代仅逐槽裁定存活状态；"
    "新档期不插入本次翻看序列，已撤棚期原位标记不静默消失"
)


class PaginationError(StudioIndexError):
    """Base class for page-cursor rejection; every subclass carries an explicit error code."""

    error_code = "PAGE_CURSOR_REJECTED"
    http_status = 400


class PaginationCrewMissing(PaginationError):
    error_code = "PAGE_CREW_ID_REQUIRED"
    http_status = 400


class PaginationTokenMalformed(PaginationError):
    error_code = "PAGE_CURSOR_MALFORMED"
    http_status = 400


class PaginationTokenTampered(PaginationError):
    error_code = "PAGE_CURSOR_TAMPERED"
    http_status = 400


class PaginationCursorExpired(PaginationError):
    error_code = "PAGE_CURSOR_EXPIRED"
    http_status = 410

    def __init__(self, expiry_utc: str) -> None:
        super().__init__(f"Page cursor expired at {expiry_utc}")
        self.expiry_utc = expiry_utc


class PaginationCrewMismatch(PaginationError):
    error_code = "PAGE_CURSOR_CREW_MISMATCH"
    http_status = 403


class PaginationFilterMismatch(PaginationError):
    error_code = "PAGE_CURSOR_FILTER_MISMATCH"
    http_status = 400


class PaginationScopeMismatch(PaginationError):
    error_code = "PAGE_CURSOR_SCOPE_MISMATCH"
    http_status = 400


class PaginationPageSizeMismatch(PaginationError):
    error_code = "PAGE_CURSOR_PAGE_SIZE_MISMATCH"
    http_status = 400


class PaginationCursorInvalid(PaginationError):
    error_code = "PAGE_CURSOR_INVALID"
    http_status = 400


class PaginationAnchorMissing(PaginationError):
    error_code = "PAGE_ANCHOR_GENERATION_MISSING"
    http_status = 410


@dataclass(frozen=True)
class SlotChangeReceipt:
    """System-adjudicated difference between the walk's anchor generation and the current active generation."""

    anchor_gen: int
    anchor_config_hash: str
    active_gen: int
    active_config_hash: str
    changed: bool
    withdrawn_slot_ids: tuple[str, ...]
    withdrawn_reasons: dict[str, str]
    new_slot_ids: tuple[str, ...]
    arbitration_policy: str
    refresh_available: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "anchor_gen": self.anchor_gen,
            "anchor_config_hash": self.anchor_config_hash,
            "active_gen": self.active_gen,
            "active_config_hash": self.active_config_hash,
            "changed": self.changed,
            "withdrawn_slot_ids": list(self.withdrawn_slot_ids),
            "withdrawn_reasons": dict(self.withdrawn_reasons),
            "new_slot_ids": list(self.new_slot_ids),
            "arbitration_policy": self.arbitration_policy,
            "refresh_available": self.refresh_available,
        }


@dataclass(frozen=True)
class PagedBaySlot:
    slot_id: str
    bay_code: str
    bay_title: str
    start_utc: str
    end_utc: str
    bm25_score: float
    rigging_logit: float
    probability: float
    rank_position: int
    lifecycle_state: str
    withdrawn_reason: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SlotCursorPage:
    scope: str
    crew_id: str
    page_index: int
    page_size: int
    slots: tuple[PagedBaySlot, ...]
    has_next: bool
    next_cursor: str | None
    anchor_gen: int
    anchor_config_hash: str
    active_gen: int
    active_config_hash: str
    as_of_utc: str
    expires_utc: str
    page_fingerprint: str
    replayed: bool
    change: SlotChangeReceipt

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "crew_id": self.crew_id,
            "page_index": self.page_index,
            "page_size": self.page_size,
            "slots": [s.as_dict() for s in self.slots],
            "has_next": self.has_next,
            "next_cursor": self.next_cursor,
            "anchor_gen": self.anchor_gen,
            "anchor_config_hash": self.anchor_config_hash,
            "active_gen": self.active_gen,
            "active_config_hash": self.active_config_hash,
            "as_of_utc": self.as_of_utc,
            "expires_utc": self.expires_utc,
            "page_fingerprint": self.page_fingerprint,
            "replayed": self.replayed,
            "change": self.change.as_dict(),
        }


@dataclass(frozen=True)
class PagedReconcileSlot:
    slot_id: str
    bay_code: str
    bay_title: str
    start_utc: str
    end_utc: str
    status: str
    ledger_position: int
    present_in_index: bool
    lifecycle_state: str
    withdrawn_reason: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ReconcileCursorPage:
    scope: str
    crew_id: str
    page_index: int
    page_size: int
    rows: tuple[PagedReconcileSlot, ...]
    has_next: bool
    next_cursor: str | None
    anchor_gen: int
    anchor_config_hash: str
    active_gen: int
    active_config_hash: str
    as_of_utc: str
    expires_utc: str
    page_fingerprint: str
    replayed: bool
    change: SlotChangeReceipt

    def as_dict(self) -> dict[str, Any]:
        return {
            "scope": self.scope,
            "crew_id": self.crew_id,
            "page_index": self.page_index,
            "page_size": self.page_size,
            "rows": [r.as_dict() for r in self.rows],
            "has_next": self.has_next,
            "next_cursor": self.next_cursor,
            "anchor_gen": self.anchor_gen,
            "anchor_config_hash": self.anchor_config_hash,
            "active_gen": self.active_gen,
            "active_config_hash": self.active_config_hash,
            "as_of_utc": self.as_of_utc,
            "expires_utc": self.expires_utc,
            "page_fingerprint": self.page_fingerprint,
            "replayed": self.replayed,
            "change": self.change.as_dict(),
        }
