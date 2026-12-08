"""Unit tests for cert_mutex_matrix priority arbitration and config_hash caching."""

from __future__ import annotations

import itertools
import unittest

from lab_calib_ab.cert_mutex_matrix import CertMutexMatrixArbitrator, DomainCandidate


class TestCertMutexMatrix(unittest.TestCase):
    def setUp(self) -> None:
        self.arb = CertMutexMatrixArbitrator(initial_config_hash="cfg-v1")

    def test_priority_arbitration_invariant_to_candidate_order(self) -> None:
        c1 = DomainCandidate("EXP_LOW", "layer_b", "dom_sched", priority_rank=30, traffic_weight=0.4, treatment_arm="arm_low")
        c2 = DomainCandidate("EXP_TOP", "layer_a", "dom_sched", priority_rank=5, traffic_weight=0.5, treatment_arm="arm_top")
        c3 = DomainCandidate("EXP_MID", "layer_c", "dom_sched", priority_rank=15, traffic_weight=0.8, treatment_arm="arm_mid")

        digests = set()
        winners = set()
        for perm in itertools.permutations([c1, c2, c3]):
            res = self.arb.arbitrate(perm)
            digests.add(res.order_invariant_digest)
            winners.add(res.domain_verdicts[0].winner.exp_code)

        self.assertEqual(digests, {list(digests)[0]})
        self.assertEqual(winners, {"EXP_TOP"})

    def test_tie_breaker_uses_weight_then_exp_code(self) -> None:
        heavy = DomainCandidate("EXP_Z", "l1", "dom_tie", priority_rank=10, traffic_weight=0.6, treatment_arm="arm_heavy")
        light = DomainCandidate("EXP_A", "l2", "dom_tie", priority_rank=10, traffic_weight=0.3, treatment_arm="arm_light")
        res = self.arb.arbitrate([light, heavy])
        self.assertEqual(res.domain_verdicts[0].winner.exp_code, "EXP_Z")

        eq_b = DomainCandidate("EXP_BETA", "l1", "dom_tie2", priority_rank=10, traffic_weight=0.5, treatment_arm="arm_b")
        eq_a = DomainCandidate("EXP_ALPHA", "l2", "dom_tie2", priority_rank=10, traffic_weight=0.5, treatment_arm="arm_a")
        res2 = self.arb.arbitrate([eq_b, eq_a])
        self.assertEqual(res2.domain_verdicts[0].winner.exp_code, "EXP_ALPHA")

    def test_separate_mutex_domains_preserve_parallel_winners(self) -> None:
        d1 = DomainCandidate("EXP_SCHED", "l1", "dom_scheduling", priority_rank=10, traffic_weight=0.5, treatment_arm="arm_s")
        d2 = DomainCandidate("EXP_RECALL", "l2", "dom_recall", priority_rank=20, traffic_weight=0.4, treatment_arm="arm_r")
        res = self.arb.arbitrate([d1, d2])
        self.assertEqual(len(res.domain_verdicts), 2)
        self.assertEqual(
            res.active_arms_by_domain,
            {"dom_recall": "arm_r", "dom_scheduling": "arm_s"},
        )

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        cands = [
            DomainCandidate("EXP_1", "l1", "dom_1", priority_rank=10, traffic_weight=0.5, treatment_arm="arm_1"),
            DomainCandidate("EXP_2", "l2", "dom_1", priority_rank=20, traffic_weight=0.5, treatment_arm="arm_2"),
        ]
        first = self.arb.arbitrate(cands, config_hash="cfg-v1")
        self.assertFalse(first.cache_hit)
        second = self.arb.arbitrate(list(reversed(cands)), config_hash="cfg-v1")
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.arb.cache_size, 1)

        evicted = self.arb.invalidate_cache("cfg-v2")
        self.assertEqual(evicted, 1)
        self.assertEqual(self.arb.config_hash, "cfg-v2")
        third = self.arb.arbitrate(cands)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "cfg-v2")

    def test_deduplicates_duplicate_candidate_entries(self) -> None:
        dup_a = DomainCandidate("EXP_DUP", "l1", "dom_d", priority_rank=10, traffic_weight=0.5, treatment_arm="arm_dup")
        dup_b = DomainCandidate("EXP_DUP", "l1", "dom_d", priority_rank=10, traffic_weight=0.5, treatment_arm="arm_dup")
        res = self.arb.arbitrate([dup_a, dup_b])
        self.assertEqual(res.domain_verdicts[0].conflict_count, 0)
        self.assertEqual(res.domain_verdicts[0].suppressed_codes, ())

    def test_rejects_out_of_range_traffic_weight(self) -> None:
        with self.assertRaises(ValueError):
            DomainCandidate.from_payload(
                {
                    "exp_code": "EXP_BAD",
                    "layer_id": "l1",
                    "mutex_domain": "dom",
                    "priority_rank": 1,
                    "traffic_weight": 1.5,
                    "treatment_arm": "arm",
                }
            )


if __name__ == "__main__":
    unittest.main()
