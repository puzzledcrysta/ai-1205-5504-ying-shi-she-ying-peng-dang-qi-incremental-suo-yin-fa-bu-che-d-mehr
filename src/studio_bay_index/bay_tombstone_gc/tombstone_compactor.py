from __future__ import annotations

from collections import Counter, defaultdict

from ..rigging_seg_builder.contracts import BayDocRecord, RiggingIndexSegment
from .contracts import CompactionStats, TombstoneBitset


class TombstoneCompactor:
    """Maintains integer bitset tombstones and compacts segments without resurrecting deleted slots."""

    def build_bitset(self, segment: RiggingIndexSegment, deleted_slots: set[str]) -> TombstoneBitset:
        mask = 0
        marked_ids: list[str] = []
        for doc in segment.docs:
            if doc.slot_id in deleted_slots or doc.status == "REVOKED":
                mask |= 1 << doc.doc_idx
                marked_ids.append(doc.slot_id)
        return TombstoneBitset(
            seg_id=segment.seg_id,
            deleted_mask=mask,
            deleted_slot_ids=tuple(sorted(marked_ids)),
            doc_capacity=len(segment.docs),
        )

    def live_documents(
        self, segment: RiggingIndexSegment, bitset: TombstoneBitset
    ) -> list[BayDocRecord]:
        return [doc for doc in segment.docs if not bitset.is_deleted(doc.doc_idx)]

    def compact(
        self,
        segments_with_bitsets: list[tuple[RiggingIndexSegment, TombstoneBitset]],
        target_seg_id: str,
        target_gen_id: int,
        target_config_hash: str,
        global_tombstones: set[str] | None = None,
    ) -> tuple[RiggingIndexSegment, CompactionStats]:
        tomb_set = set(global_tombstones or set())
        for _, bs in segments_with_bitsets:
            tomb_set.update(bs.deleted_slot_ids)

        surviving_by_slot: dict[str, tuple[RiggingIndexSegment, BayDocRecord]] = {}
        total_before = 0
        src_ids: list[str] = []

        for seg, bs in segments_with_bitsets:
            src_ids.append(seg.seg_id)
            total_before += len(seg.docs)
            for doc in seg.docs:
                if bs.is_deleted(doc.doc_idx) or doc.slot_id in tomb_set:
                    continue
                # Latest generation wins if duplicate slot_id exists across segments
                prev = surviving_by_slot.get(doc.slot_id)
                if prev is None or seg.gen_id >= prev[0].gen_id:
                    surviving_by_slot[doc.slot_id] = (seg, doc)

        new_docs: list[BayDocRecord] = []
        new_postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        total_len = 0

        # Reconstruct postings from surviving documents without resurrecting deleted docs
        old_term_lookup: dict[tuple[str, int], list[tuple[str, int]]] = defaultdict(list)
        for seg, _ in segments_with_bitsets:
            for term, plist in seg.postings.items():
                for doc_idx, tf in plist:
                    old_term_lookup[(seg.seg_id, doc_idx)].append((term, tf))

        for new_idx, slot_id in enumerate(sorted(surviving_by_slot)):
            src_seg, old_doc = surviving_by_slot[slot_id]
            term_pairs = old_term_lookup.get((src_seg.seg_id, old_doc.doc_idx), [])
            rebuilt_doc = BayDocRecord(
                doc_idx=new_idx,
                slot_id=old_doc.slot_id,
                bay_code=old_doc.bay_code,
                bay_title=old_doc.bay_title,
                start_utc=old_doc.start_utc,
                end_utc=old_doc.end_utc,
                grid_height_m=old_doc.grid_height_m,
                power_kva=old_doc.power_kva,
                nc_rating=old_doc.nc_rating,
                cyc_wall=old_doc.cyc_wall,
                truss_ton=old_doc.truss_ton,
                status=old_doc.status,
                doc_length=old_doc.doc_length,
            )
            new_docs.append(rebuilt_doc)
            total_len += rebuilt_doc.doc_length
            tf_map = Counter()
            for term, tf in term_pairs:
                tf_map[term] += tf
            for term, tf in tf_map.items():
                new_postings[term].append((new_idx, tf))

        avg_len = (total_len / len(new_docs)) if new_docs else 0.0
        compacted_seg = RiggingIndexSegment(
            seg_id=target_seg_id,
            gen_id=target_gen_id,
            config_hash=target_config_hash,
            postings={k: tuple(v) for k, v in sorted(new_postings.items())},
            docs=tuple(new_docs),
            avg_doc_len=round(avg_len, 4),
        )
        stats = CompactionStats(
            source_seg_ids=tuple(src_ids),
            target_seg_id=target_seg_id,
            docs_before=total_before,
            docs_purged=total_before - len(new_docs),
            docs_after=len(new_docs),
        )
        return compacted_seg, stats
