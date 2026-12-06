from __future__ import annotations

import decimal
import tempfile
import unittest
from pathlib import Path

from studio_bay_index.bay_event_ingestor import BayEventIngestorService
from studio_bay_index.bay_tombstone_gc import BayTombstoneGcService
from studio_bay_index.core import StageWalEngine
from studio_bay_index.rigging_seg_builder import RiggingSegBuilderService
from studio_bay_index.shoot_slot_retriever import ShootSlotQuery, ShootSlotRetrieverService
from studio_bay_index.stage_epoch_pointer import StageEpochPointerService


class TestShootSlotRetriever(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.wal = StageWalEngine(Path(self._tmp.name) / "ret.db")
        self.pointer = StageEpochPointerService(self.wal)
        self.ingestor = BayEventIngestorService()
        self.seg_builder = RiggingSegBuilderService(self.ingestor, self.pointer)
        self.gc = BayTombstoneGcService()
        self.retriever = ShootSlotRetrieverService(self.pointer, self.seg_builder, self.gc)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_extreme_logits_softmax_decimal_parity(self) -> None:
        # +/-500 logits avoid OverflowError and match 60-digit Decimal within <1e-6
        logits = [-500.0, 497.0, 500.0, -499.0]
        probs = self.retriever.stable_softmax(logits, temperature=1.0)
        with decimal.localcontext() as ctx:
            ctx.prec = 60
            exps = [decimal.Decimal(str(x)).exp() for x in logits]
            denom = sum(exps)
            ref = [float(v / denom) for v in exps]

        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        for p, r in zip(probs, ref):
            self.assertLess(abs(p - r), 1e-6)

    def test_zero_hit_empty_pool_and_zero_relevant_mrr_guard(self) -> None:
        # zero-hit or zero-relevant-slots never raises ZeroDivisionError
        empty_q = ShootSlotQuery("Q-EMPTY", "水下造浪池", min_height_m=40.0, min_power_kva=9999, require_cyc_wall=True)
        res_empty = self.retriever.retrieve_single(empty_q)
        self.assertEqual(res_empty.status_code, "EMPTY_STAGE_POOL")
        self.assertTrue(res_empty.zero_div_guarded)
        self.assertEqual(res_empty.mrr, 0.0)
        self.assertEqual(res_empty.ndcg, 0.0)

        no_rel_q = ShootSlotQuery("Q-NOREL", "虚拟拍摄棚", min_height_m=10.0, relevant_slot_ids=())
        res_norel = self.retriever.retrieve_single(no_rel_q)
        self.assertEqual(res_norel.status_code, "ZERO_RELEVANT_SLOTS")
        self.assertTrue(res_norel.zero_div_guarded)

    def test_batch_1_vs_batch_n_retrieval_invariance(self) -> None:
        # identical scores/probabilities whether run as batch=1 or inside batch=N
        q1 = ShootSlotQuery("Q1", "大型 虚拟拍摄棚 天幕墙", min_height_m=14.0, min_power_kva=800, require_cyc_wall=True, relevant_slot_ids=("SLOT-STAGE-A-01",))
        q2 = ShootSlotQuery("Q2", "同期声棚 静音", min_height_m=10.0, min_power_kva=400, relevant_slot_ids=("SLOT-STAGE-B-03",))
        q3 = ShootSlotQuery("Q3", "不存在 造浪池", min_height_m=50.0)

        single_1 = self.retriever.retrieve_single(q1)
        single_2 = self.retriever.retrieve_single(q2)
        batch_res = self.retriever.retrieve_batch([q3, q1, q2])

        self.assertEqual(batch_res[1].ranked_slots, single_1.ranked_slots)
        self.assertEqual(batch_res[1].probabilities, single_1.probabilities)
        self.assertEqual(batch_res[2].ranked_slots, single_2.ranked_slots)
        self.assertEqual(batch_res[2].probabilities, single_2.probabilities)

    def test_generation_switch_invalidates_retriever_cache(self) -> None:
        # switching generation pointer invalidates cached segment & forces recomputation
        q = ShootSlotQuery("Q1", "虚拟拍摄棚", min_height_m=10.0)
        r1 = self.retriever.retrieve_single(q)
        r2 = self.retriever.retrieve_single(q)
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)
        self.assertEqual(self.retriever.cached_view_count(), 1)

        ptr = self.pointer.active_pointer()
        self.pointer.publish_generation(ptr.active_gen, ["SEG-GEN2"], list(ptr.events_payload[:1]))
        self.assertEqual(self.retriever.cached_view_count(), 0)
        r3 = self.retriever.retrieve_single(q)
        self.assertFalse(r3.cache_hit)
        self.assertEqual(r3.active_gen, 2)

    def test_future_slot_masked_from_retrieval_results(self) -> None:
        q = ShootSlotQuery("Q-ALL", "绿幕棚", min_height_m=8.0)
        res = self.retriever.retrieve_single(q, as_of_utc="2026-12-05T12:00:00Z")
        slot_ids = {s.slot_id for s in res.ranked_slots}
        self.assertNotIn("SLOT-STAGE-C-04", slot_ids)

    def test_mrr_and_ndcg_positive_when_relevant_found(self) -> None:
        q = ShootSlotQuery("Q1", "大型 虚拟拍摄棚", min_height_m=14.0, require_cyc_wall=True, relevant_slot_ids=("SLOT-STAGE-A-01",))
        res = self.retriever.retrieve_single(q)
        self.assertEqual(res.status_code, "OK")
        self.assertFalse(res.zero_div_guarded)
        self.assertGreater(res.mrr, 0.0)
        self.assertGreater(res.ndcg, 0.0)


if __name__ == "__main__":
    unittest.main()
