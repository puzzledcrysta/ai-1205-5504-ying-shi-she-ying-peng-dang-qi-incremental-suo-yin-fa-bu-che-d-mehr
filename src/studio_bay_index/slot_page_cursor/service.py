from __future__ import annotations

from collections import OrderedDict
from typing import Any

from ..bay_event_ingestor import BayEventIngestorService, BaySlotEvent
from ..core import GenerationMissingError, sha256_manifest
from ..shoot_slot_retriever import ShootSlotQuery, ShootSlotRetrieverService
from ..stage_epoch_pointer import StageEpochPointerService, StageGenerationPointer
from .contracts import (
    ARBITRATION_POLICY,
    LIFECYCLE_LIVE,
    LIFECYCLE_WITHDRAWN,
    PaginationAnchorMissing,
    PaginationCrewMismatch,
    PaginationCrewMissing,
    PaginationCursorInvalid,
    PaginationFilterMismatch,
    PaginationPageSizeMismatch,
    PaginationScopeMismatch,
    RECONCILE_SCOPE,
    SEARCH_SCOPE,
    WITHDRAWN_REVOKED,
    WITHDRAWN_SCHEDULE,
    PagedBaySlot,
    PagedReconcileSlot,
    ReconcileCursorPage,
    SlotChangeReceipt,
    SlotCursorPage,
)
from .page_cursor_codec import PageCursorCodec, canonical_filter_hash, to_iso_z, utc_now

_MAX_PAGE_SIZE = 100
_REPLAY_CACHE_CAPACITY = 256


class SlotPageCursorService:
    """Keyset pagination with anchor-generation freezing and system-adjudicated drift.

    Arbitration basis (see docs/PAGINATION.md):
      * The first page pins the *anchor generation*; every later page replays that immutable
        generation snapshot, so ordering and page boundaries never shift mid-walk.
      * The current active generation is compared against the anchor only to adjudicate
        per-slot liveness: withdrawn slots stay in their original positions marked
        ``WITHDRAWN`` (never silently removed), newly published slots are surfaced via the
        change receipt (never inserted into the frozen sequence).
      * Opaque HMAC-signed cursors bind crew_id, scope, exact filters, page size and anchor;
        cross-query reuse and expired cursors are explicitly rejected.
    """

    def __init__(
        self,
        wal_engine: Any,
        pointer_service: StageEpochPointerService,
        retriever: ShootSlotRetrieverService,
        ingestor: BayEventIngestorService,
        ttl_seconds: int = 900,
    ) -> None:
        self._wal = wal_engine
        self._pointer = pointer_service
        self._retriever = retriever
        self._ingestor = ingestor
        secret = self._wal.get_or_create_cursor_secret()
        self._codec = PageCursorCodec(secret=secret, ttl_seconds=ttl_seconds)
        self._replay_cache: OrderedDict[str, str] = OrderedDict()

    # ------------------------------------------------------------------ helpers

    @staticmethod
    def _require_crew(crew_id: str | None) -> str:
        if not crew_id or not str(crew_id).strip():
            raise PaginationCrewMissing("crew_id is required for paged slot browsing")
        return str(crew_id).strip()

    @staticmethod
    def _validate_page_size(page_size: int) -> int:
        if not isinstance(page_size, int) or page_size <= 0:
            raise PaginationCursorInvalid("page_size must be a positive integer")
        if page_size > _MAX_PAGE_SIZE:
            raise PaginationCursorInvalid(f"page_size must not exceed {_MAX_PAGE_SIZE}")
        return page_size

    def _remember_fingerprint(self, fingerprint: str) -> bool:
        """Mark whether an identical page request (same cursor + sort key) was already served."""
        replayed = fingerprint in self._replay_cache
        self._replay_cache[fingerprint] = fingerprint
        self._replay_cache.move_to_end(fingerprint)
        while len(self._replay_cache) > _REPLAY_CACHE_CAPACITY:
            self._replay_cache.popitem(last=False)
        return replayed

    def _load_anchor(self, anchor_gen: int) -> StageGenerationPointer:
        try:
            return self._pointer.pointer_at_generation(anchor_gen)
        except GenerationMissingError as exc:
            raise PaginationAnchorMissing(str(exc)) from exc

    def _live_slot_map(
        self, pointer: StageGenerationPointer, as_of_utc: str
    ) -> dict[str, BaySlotEvent]:
        """Live (visible & non-revoked) slots of one generation at the request watermark."""
        events = [BaySlotEvent(**ev) for ev in pointer.events_payload]
        stream = self._ingestor.ingest_events(events, as_of_utc=as_of_utc)
        return {e.slot_id: e for e in stream.visible_events if e.status != "REVOKED"}

    def _all_slot_status_map(self, pointer: StageGenerationPointer) -> dict[str, str]:
        return {str(ev.get("slot_id")): str(ev.get("status", "")) for ev in pointer.events_payload}

    def _build_change_receipt(
        self,
        anchor: StageGenerationPointer,
        active: StageGenerationPointer,
        as_of_utc: str,
    ) -> SlotChangeReceipt:
        anchor_live = self._live_slot_map(anchor, as_of_utc)
        active_live = self._live_slot_map(active, as_of_utc)
        active_status = self._all_slot_status_map(active)

        withdrawn_ids = sorted(slot_id for slot_id in anchor_live if slot_id not in active_live)
        reasons: dict[str, str] = {}
        for slot_id in withdrawn_ids:
            reasons[slot_id] = (
                WITHDRAWN_REVOKED if active_status.get(slot_id) == "REVOKED" else WITHDRAWN_SCHEDULE
            )
        new_ids = sorted(slot_id for slot_id in active_live if slot_id not in anchor_live)
        return SlotChangeReceipt(
            anchor_gen=anchor.active_gen,
            anchor_config_hash=anchor.config_hash,
            active_gen=active.active_gen,
            active_config_hash=active.config_hash,
            changed=(anchor.active_gen != active.active_gen) or bool(withdrawn_ids or new_ids),
            withdrawn_slot_ids=tuple(withdrawn_ids),
            withdrawn_reasons=reasons,
            new_slot_ids=tuple(new_ids),
            arbitration_policy=ARBITRATION_POLICY,
            refresh_available=bool(new_ids) or anchor.active_gen != active.active_gen,
        )

    def _issue_cursor(self, claims: dict[str, Any]) -> str:
        return self._codec.issue(claims)

    def _decode_and_bind(
        self,
        token: str,
        *,
        scope: str,
        crew_id: str,
        filter_hash: str,
        page_size: int,
        now_utc: str | None,
    ) -> dict[str, Any]:
        claims = self._codec.decode(token, now_utc=now_utc)
        if claims.get("scope") != scope:
            raise PaginationScopeMismatch(
                f"Cursor scope {claims.get('scope')!r} cannot be used on {scope!r} entry"
            )
        if claims.get("crew_id") != crew_id:
            raise PaginationCrewMismatch("Page cursor is bound to a different crew_id")
        if claims.get("filter_hash") != filter_hash:
            raise PaginationFilterMismatch(
                "Page cursor was issued for a different filter set; open a new first page"
            )
        if int(claims.get("page_size", -1)) != page_size:
            raise PaginationPageSizeMismatch(
                "page_size must stay identical across all pages of one cursor walk"
            )
        try:
            anchor_gen = int(claims["anchor_gen"])
            anchor_hash = str(claims["anchor_config_hash"])
            cursor_id = str(claims["cursor_id"])
            page_index = int(claims["page_index"])
        except (KeyError, TypeError, ValueError) as exc:
            raise PaginationCursorInvalid("Page cursor is missing required claims") from exc
        anchor = self._load_anchor(anchor_gen)
        if anchor.config_hash != anchor_hash:
            raise PaginationCursorInvalid("Anchor generation config_hash no longer matches cursor")
        claims["_anchor"] = anchor
        claims["_cursor_id"] = cursor_id
        claims["_page_index"] = page_index
        return claims

    @staticmethod
    def _fingerprint(
        scope: str, crew_id: str, filter_hash: str, anchor_gen: int, page_index: int, after_id: str | None
    ) -> str:
        return sha256_manifest(
            {
                "scope": scope,
                "crew_id": crew_id,
                "filter_hash": filter_hash,
                "anchor_gen": anchor_gen,
                "page_index": page_index,
                "after_slot_id": after_id or "",
            }
        )[:24]

    # ------------------------------------------------------------- search entry

    def open_search_page(
        self,
        *,
        crew_id: str | None,
        query: ShootSlotQuery,
        page_size: int,
        cursor: str | None = None,
        now_utc: str | None = None,
        as_of_utc: str | None = None,
    ) -> SlotCursorPage:
        crew = self._require_crew(crew_id)
        size = self._validate_page_size(page_size)
        filters = self._search_filters(query)
        filter_hash = canonical_filter_hash(SEARCH_SCOPE, filters)
        watermark = as_of_utc or to_iso_z(utc_now())
        _, expires_utc = self._codec.expiry_window(now_utc=now_utc)

        after_prob: float | None = None
        after_id: str | None = None
        if cursor:
            claims = self._decode_and_bind(
                cursor,
                scope=SEARCH_SCOPE,
                crew_id=crew,
                filter_hash=filter_hash,
                page_size=size,
                now_utc=now_utc,
            )
            anchor: StageGenerationPointer = claims["_anchor"]
            page_index = int(claims["_page_index"]) + 1
            after_id = claims.get("after_slot_id")
            after_prob = float(claims["after_probability"]) if after_id else None
            cursor_id = str(claims["_cursor_id"])
        else:
            anchor = self._pointer.active_pointer()
            page_index = 0
            cursor_id = f"PG-{sha256_manifest({'crew': crew, 'hash': filter_hash, 'gen': anchor.active_gen})[:16]}"

        active = self._pointer.active_pointer()
        change = self._build_change_receipt(anchor, active, watermark)
        anchor_result = self._retriever.ranked_view(query, anchor, watermark)
        page_slots, has_next = self._retriever.page_ranked_slots(
            anchor_result.ranked_slots,
            page_size=size,
            after_probability=after_prob,
            after_slot_id=after_id,
        )

        active_live_ids = set(self._live_slot_map(active, watermark))
        anchor_live_ids = set(self._live_slot_map(anchor, watermark))
        anchor_status = self._all_slot_status_map(anchor)
        active_status = self._all_slot_status_map(active)

        rows: list[PagedBaySlot] = []
        base_rank = page_index * size
        for offset, slot in enumerate(page_slots):
            withdrawn = slot.slot_id not in active_live_ids
            reason = None
            if withdrawn:
                reason = (
                    WITHDRAWN_REVOKED
                    if active_status.get(slot.slot_id) == "REVOKED"
                    or anchor_status.get(slot.slot_id) == "REVOKED"
                    else WITHDRAWN_SCHEDULE
                )
            rows.append(
                PagedBaySlot(
                    slot_id=slot.slot_id,
                    bay_code=slot.bay_code,
                    bay_title=slot.bay_title,
                    start_utc=slot.start_utc,
                    end_utc=slot.end_utc,
                    bm25_score=slot.bm25_score,
                    rigging_logit=slot.rigging_logit,
                    probability=slot.probability,
                    rank_position=base_rank + offset + 1,
                    lifecycle_state=LIFECYCLE_WITHDRAWN if withdrawn else LIFECYCLE_LIVE,
                    withdrawn_reason=reason,
                )
            )

        next_cursor = None
        if has_next and page_slots:
            last = page_slots[-1]
            next_claims = {
                "cursor_id": cursor_id,
                "scope": SEARCH_SCOPE,
                "crew_id": crew,
                "filter_hash": filter_hash,
                "filters": filters,
                "page_size": size,
                "anchor_gen": anchor.active_gen,
                "anchor_config_hash": anchor.config_hash,
                "as_of_utc": watermark,
                "page_index": page_index,
                "after_slot_id": last.slot_id,
                "after_probability": last.probability,
                "expires_utc": expires_utc,
            }
            next_cursor = self._issue_cursor(next_claims)

        fingerprint = self._fingerprint(
            SEARCH_SCOPE, crew, filter_hash, anchor.active_gen, page_index, after_id
        )
        replayed = self._remember_fingerprint(fingerprint)
        if not cursor:
            # First page: its replay fingerprint is recorded on first presentation.
            replayed = False
        return SlotCursorPage(
            scope=SEARCH_SCOPE,
            crew_id=crew,
            page_index=page_index,
            page_size=size,
            slots=tuple(rows),
            has_next=has_next,
            next_cursor=next_cursor,
            anchor_gen=anchor.active_gen,
            anchor_config_hash=anchor.config_hash,
            active_gen=active.active_gen,
            active_config_hash=active.config_hash,
            as_of_utc=watermark,
            expires_utc=expires_utc,
            page_fingerprint=fingerprint,
            replayed=replayed,
            change=change,
        )

    @staticmethod
    def _search_filters(query: ShootSlotQuery) -> dict[str, Any]:
        return {
            "query_id": query.query_id,
            "keywords": query.keywords,
            "min_height_m": query.min_height_m,
            "min_power_kva": query.min_power_kva,
            "max_nc_rating": query.max_nc_rating,
            "require_cyc_wall": query.require_cyc_wall,
        }

    # ---------------------------------------------------------- reconcile entry

    def open_reconcile_page(
        self,
        *,
        crew_id: str | None,
        page_size: int,
        cursor: str | None = None,
        now_utc: str | None = None,
        as_of_utc: str | None = None,
    ) -> ReconcileCursorPage:
        crew = self._require_crew(crew_id)
        size = self._validate_page_size(page_size)
        filter_hash = canonical_filter_hash(RECONCILE_SCOPE, {})
        watermark = as_of_utc or to_iso_z(utc_now())
        _, expires_utc = self._codec.expiry_window(now_utc=now_utc)

        after_key: str | None = None
        if cursor:
            claims = self._decode_and_bind(
                cursor,
                scope=RECONCILE_SCOPE,
                crew_id=crew,
                filter_hash=filter_hash,
                page_size=size,
                now_utc=now_utc,
            )
            anchor: StageGenerationPointer = claims["_anchor"]
            page_index = int(claims["_page_index"]) + 1
            after_key = claims.get("after_slot_id")
            cursor_id = str(claims["_cursor_id"])
        else:
            anchor = self._pointer.active_pointer()
            page_index = 0
            cursor_id = f"PG-REC-{sha256_manifest({'crew': crew, 'gen': anchor.active_gen})[:16]}"

        active = self._pointer.active_pointer()
        change = self._build_change_receipt(anchor, active, watermark)

        anchor_live = self._live_slot_map(anchor, watermark)
        active_live = self._live_slot_map(active, watermark)
        anchor_status = self._all_slot_status_map(anchor)
        active_status = self._all_slot_status_map(active)

        # Canonical ledger ordering is (start_utc, slot_id) — deterministic and watermark-stable.
        ordered = sorted(anchor_live.values(), key=lambda e: (e.start_utc, e.slot_id))
        if after_key:
            ordered = [
                e for e in ordered if (e.start_utc, e.slot_id) > self._split_ledger_key(after_key)
            ]
        page_events = ordered[:size]
        has_next = len(ordered) > size

        # Parity probe: which anchor-live slots are present in the active index view.
        probe_query = ShootSlotQuery(
            query_id="RECONCILE-PAGE-PROBE",
            keywords="",
            min_height_m=0.0,
            min_power_kva=0,
            max_nc_rating=100,
            require_cyc_wall=False,
        )
        active_index_ids = {
            s.slot_id for s in self._retriever.ranked_view(probe_query, active, watermark).ranked_slots
        }

        rows: list[PagedReconcileSlot] = []
        base_rank = page_index * size
        for offset, event in enumerate(page_events):
            withdrawn = event.slot_id not in active_live
            reason = None
            if withdrawn:
                reason = (
                    WITHDRAWN_REVOKED
                    if active_status.get(event.slot_id) == "REVOKED"
                    or anchor_status.get(event.slot_id) == "REVOKED"
                    else WITHDRAWN_SCHEDULE
                )
            rows.append(
                PagedReconcileSlot(
                    slot_id=event.slot_id,
                    bay_code=event.bay_code,
                    bay_title=event.bay_title,
                    start_utc=event.start_utc,
                    end_utc=event.end_utc,
                    status=event.status,
                    ledger_position=base_rank + offset + 1,
                    present_in_index=event.slot_id in active_index_ids,
                    lifecycle_state=LIFECYCLE_WITHDRAWN if withdrawn else LIFECYCLE_LIVE,
                    withdrawn_reason=reason,
                )
            )

        next_cursor = None
        if has_next and page_events:
            last = page_events[-1]
            last_key = f"{last.start_utc}|{last.slot_id}"
            next_claims = {
                "cursor_id": cursor_id,
                "scope": RECONCILE_SCOPE,
                "crew_id": crew,
                "filter_hash": filter_hash,
                "filters": {},
                "page_size": size,
                "anchor_gen": anchor.active_gen,
                "anchor_config_hash": anchor.config_hash,
                "as_of_utc": watermark,
                "page_index": page_index,
                "after_slot_id": last_key,
                "expires_utc": expires_utc,
            }
            next_cursor = self._issue_cursor(next_claims)

        fingerprint = self._fingerprint(
            RECONCILE_SCOPE, crew, filter_hash, anchor.active_gen, page_index, after_key
        )
        replayed = self._remember_fingerprint(fingerprint)
        if not cursor:
            replayed = False
        return ReconcileCursorPage(
            scope=RECONCILE_SCOPE,
            crew_id=crew,
            page_index=page_index,
            page_size=size,
            rows=tuple(rows),
            has_next=has_next,
            next_cursor=next_cursor,
            anchor_gen=anchor.active_gen,
            anchor_config_hash=anchor.config_hash,
            active_gen=active.active_gen,
            active_config_hash=active.config_hash,
            as_of_utc=watermark,
            expires_utc=expires_utc,
            page_fingerprint=fingerprint,
            replayed=replayed,
            change=change,
        )

    @staticmethod
    def _split_ledger_key(composite: str) -> tuple[str, str]:
        start_utc, sep, slot_id = composite.partition("|")
        if not sep:
            raise PaginationCursorInvalid("Reconcile cursor carries a malformed ledger key")
        return start_utc, slot_id
