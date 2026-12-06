from __future__ import annotations

import math

from ..bay_tombstone_gc.contracts import TombstoneBitset
from ..rigging_seg_builder.contracts import BayDocRecord, RiggingIndexSegment
from .contracts import RankedBaySlot, ShootSlotQuery, SlotRetrievalResult


def logsumexp_shifted(values: list[float]) -> float:
    if not values:
        return -math.inf
    peak = max(values)
    if math.isinf(peak):
        return peak
    return peak + math.log(math.fsum(math.exp(v - peak) for v in values))


def stable_softmax_probs(logits: list[float], temperature: float = 1.0) -> list[float]:
    """Max-shifted softmax supporting extreme +/-500 logits."""
    if not logits:
        return []
    if temperature <= 0.0:
        raise ValueError("Temperature must be positive")
    scaled = [x / temperature for x in logits]
    lse = logsumexp_shifted(scaled)
    weights = [math.exp(s - lse) for s in scaled]
    denom = math.fsum(weights)
    if denom <= 0.0:
        return [1.0 / len(logits)] * len(logits)
    return [w / denom for w in weights]


def compute_safe_mrr_ndcg(
    ranked_ids: list[str],
    relevant_ids: tuple[str, ...],
) -> tuple[float, float, str, bool]:
    """Safely evaluate MRR & NDCG without ZeroDivisionError on empty pools or zero relevant hits."""
    if not ranked_ids:
        return 0.0, 0.0, "EMPTY_STAGE_POOL", True
    rel_set = set(relevant_ids)
    if not rel_set:
        return 0.0, 0.0, "ZERO_RELEVANT_SLOTS", True

    mrr = 0.0
    dcg = 0.0
    hits = 0
    for rank_idx, slot_id in enumerate(ranked_ids, start=1):
        if slot_id in rel_set:
            if mrr == 0.0:
                mrr = 1.0 / rank_idx
            dcg += 1.0 / math.log2(rank_idx + 1)
            hits += 1

    if hits == 0:
        return 0.0, 0.0, "NO_RELEVANT_HITS_IN_POOL", True

    ideal_hits = min(len(rel_set), len(ranked_ids))
    idcg = math.fsum(1.0 / math.log2(i + 1) for i in range(1, ideal_hits + 1))
    ndcg = (dcg / idcg) if idcg > 0.0 else 0.0
    return round(mrr, 6), round(ndcg, 6), "OK", False


class SlotBm25Ranker:
    """Stateless per-query BM25 + rigging fit retriever ensuring batch=1 vs batch=N invariance."""

    def __init__(self, k1: float = 1.4, b: float = 0.72, temperature: float = 1.10) -> None:
        self.k1 = k1
        self.b = b
        self.temperature = temperature

    def score_single_query(
        self,
        query: ShootSlotQuery,
        query_terms: list[str],
        segment: RiggingIndexSegment,
        bitset: TombstoneBitset,
        cache_hit: bool,
    ) -> SlotRetrievalResult:
        live_docs: list[BayDocRecord] = [
            doc for doc in segment.docs if not bitset.is_deleted(doc.doc_idx)
        ]
        # Hard rigging constraint filter before scoring
        eligible_docs = [
            d
            for d in live_docs
            if d.grid_height_m >= query.min_height_m
            and d.power_kva >= query.min_power_kva
            and d.nc_rating <= query.max_nc_rating
            and (not query.require_cyc_wall or d.cyc_wall)
        ]

        if not eligible_docs:
            mrr, ndcg, status_code, guarded = compute_safe_mrr_ndcg([], query.relevant_slot_ids)
            return SlotRetrievalResult(
                query_id=query.query_id,
                active_gen=segment.gen_id,
                config_hash=segment.config_hash,
                ranked_slots=(),
                probabilities=(),
                mrr=mrr,
                ndcg=ndcg,
                status_code=status_code,
                zero_div_guarded=guarded,
                cache_hit=cache_hit,
            )

        n_docs = max(1, len(live_docs))
        avg_dl = max(1.0, segment.avg_doc_len)
        live_indices = {d.doc_idx for d in live_docs}

        # Build query-local postings tf map without mutating segment state
        bm25_by_doc: dict[int, float] = {d.doc_idx: 0.0 for d in eligible_docs}
        for term in set(query_terms):
            plist = [(idx, tf) for idx, tf in segment.postings.get(term, ()) if idx in live_indices]
            df = len(plist)
            if df == 0:
                continue
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            for doc_idx, tf in plist:
                if doc_idx not in bm25_by_doc:
                    continue
                dl = segment.docs[doc_idx].doc_length
                denom = tf + self.k1 * (1.0 - self.b + self.b * (dl / avg_dl))
                bm25_by_doc[doc_idx] += idf * ((tf * (self.k1 + 1.0)) / max(1e-9, denom))

        raw_rows: list[tuple[BayDocRecord, float, float]] = []
        for doc in eligible_docs:
            bm25 = bm25_by_doc[doc.doc_idx]
            fit_bonus = (
                0.15 * max(0.0, doc.grid_height_m - query.min_height_m)
                + 0.001 * max(0, doc.power_kva - query.min_power_kva)
                + (0.5 if doc.status == "AVAILABLE" else -0.4)
            )
            logit = round(bm25 + fit_bonus, 6)
            raw_rows.append((doc, round(bm25, 6), logit))

        logits = [row[2] for row in raw_rows]
        probs = stable_softmax_probs(logits, temperature=self.temperature)
        ranked = [
            RankedBaySlot(
                slot_id=doc.slot_id,
                bay_code=doc.bay_code,
                bay_title=doc.bay_title,
                start_utc=doc.start_utc,
                end_utc=doc.end_utc,
                bm25_score=bm25,
                rigging_logit=logit,
                probability=round(prob, 8),
            )
            for (doc, bm25, logit), prob in zip(raw_rows, probs)
        ]
        ranked.sort(key=lambda item: (-item.probability, item.slot_id))
        ordered_ids = [r.slot_id for r in ranked]
        mrr, ndcg, status_code, guarded = compute_safe_mrr_ndcg(ordered_ids, query.relevant_slot_ids)

        return SlotRetrievalResult(
            query_id=query.query_id,
            active_gen=segment.gen_id,
            config_hash=segment.config_hash,
            ranked_slots=tuple(ranked),
            probabilities=tuple(round(r.probability, 8) for r in ranked),
            mrr=mrr,
            ndcg=ndcg,
            status_code=status_code,
            zero_div_guarded=guarded,
            cache_hit=cache_hit,
        )
