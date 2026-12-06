from __future__ import annotations

import re
from collections import Counter, defaultdict

from ..bay_event_ingestor.contracts import BaySlotEvent
from .contracts import BayDocRecord, RiggingIndexSegment

WORD_TOKEN_RE = re.compile(r"[A-Za-z0-9_-]+")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_rigging_text(text: str) -> list[str]:
    tokens: list[str] = []
    for m in WORD_TOKEN_RE.finditer(text):
        tokens.append(m.group(0).lower())
    for m in CJK_RUN_RE.finditer(text):
        run = m.group(0)
        tokens.append(run)
        if len(run) >= 2:
            for i in range(len(run) - 1):
                tokens.append(run[i : i + 2])
    return tokens


def extract_rigging_facets(ev: BaySlotEvent) -> list[str]:
    facets = list(tokenize_rigging_text(f"{ev.bay_code} {ev.bay_title}"))
    facets.append("cyc:yes" if ev.cyc_wall else "cyc:no")
    if ev.grid_height_m >= 14.0:
        facets.append("height:high")
    elif ev.grid_height_m >= 10.0:
        facets.append("height:mid")
    if ev.power_kva >= 800:
        facets.append("power:heavy")
    if ev.nc_rating <= 20:
        facets.append("acoustic:quiet")
    if ev.truss_ton >= 15.0:
        facets.append("rigging:heavy")
    return facets


class InvertedRiggingSegmentBuilder:
    """Builds immutable inverted index segments for soundstage rigging & schedule events."""

    def build_segment(
        self,
        seg_id: str,
        gen_id: int,
        config_hash: str,
        events: list[BaySlotEvent],
    ) -> RiggingIndexSegment:
        docs: list[BayDocRecord] = []
        postings_mut: dict[str, list[tuple[int, int]]] = defaultdict(list)
        total_len = 0

        for idx, ev in enumerate(sorted(events, key=lambda x: x.slot_id)):
            terms = extract_rigging_facets(ev)
            tf_counts = Counter(terms)
            doc_len = len(terms)
            total_len += doc_len
            docs.append(
                BayDocRecord(
                    doc_idx=idx,
                    slot_id=ev.slot_id,
                    bay_code=ev.bay_code,
                    bay_title=ev.bay_title,
                    start_utc=ev.start_utc,
                    end_utc=ev.end_utc,
                    grid_height_m=ev.grid_height_m,
                    power_kva=ev.power_kva,
                    nc_rating=ev.nc_rating,
                    cyc_wall=ev.cyc_wall,
                    truss_ton=ev.truss_ton,
                    status=ev.status,
                    doc_length=doc_len,
                )
            )
            for term, tf in tf_counts.items():
                postings_mut[term].append((idx, tf))

        avg_len = (total_len / len(docs)) if docs else 0.0
        frozen_postings = {
            term: tuple(plist) for term, plist in sorted(postings_mut.items())
        }
        return RiggingIndexSegment(
            seg_id=seg_id,
            gen_id=gen_id,
            config_hash=config_hash,
            postings=frozen_postings,
            docs=tuple(docs),
            avg_doc_len=round(avg_len, 4),
        )
