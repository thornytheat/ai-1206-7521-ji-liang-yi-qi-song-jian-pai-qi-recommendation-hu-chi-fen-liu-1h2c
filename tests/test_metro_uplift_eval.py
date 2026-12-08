"""Unit tests for metro_uplift_eval safety codes, Welch Z, and Brier/ECE metrics."""

from __future__ import annotations

import unittest

from lab_calib_ab.metro_uplift_eval import CohortObservation, MetrologyUpliftEvaluator


class TestMetroUpliftEval(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = MetrologyUpliftEvaluator(retest_rate_ceiling=0.085, ece_bins=5, min_cohort_size=3)

    def test_empty_cohort_and_all_negative_bucket_safe_handling(self) -> None:
        control = [CohortObservation("C1", 1, 0, 0.85, 22.0)]
        empty_report = self.evaluator.evaluate("EMPTY_SLICE", [], control)
        self.assertEqual(empty_report.status_code, "EMPTY_COHORT")
        self.assertEqual(empty_report.decision, "HOLD_INSUFFICIENT_DATA")
        self.assertEqual(empty_report.on_time_uplift, 0.0)
        self.assertFalse(empty_report.guardrail_breached)

        all_neg = [
            CohortObservation("T1", 0, 1, 0.8, 40.0),
            CohortObservation("T2", 0, 1, 0.75, 42.0),
            CohortObservation("T3", 0, 1, 0.7, 39.0),
        ]
        neg_report = self.evaluator.evaluate("NEG_SLICE", all_neg, control)
        self.assertEqual(neg_report.status_code, "ALL_NEGATIVE_BUCKET")
        self.assertEqual(neg_report.decision, "BLOCK_ROLLOUT")
        self.assertTrue(neg_report.guardrail_breached)

    def test_healthy_cohort_promotes_with_positive_welch_z(self) -> None:
        treatment = [
            CohortObservation(f"T-{i}", 1, 0, 0.92, 18.0) for i in range(10)
        ]
        control = [
            CohortObservation("C-1", 1, 0, 0.7, 25.0),
            CohortObservation("C-2", 0, 0, 0.5, 28.0),
            CohortObservation("C-3", 0, 0, 0.6, 29.0),
            CohortObservation("C-4", 1, 0, 0.75, 24.0),
            CohortObservation("C-5", 0, 0, 0.55, 27.0),
            CohortObservation("C-6", 0, 0, 0.52, 26.0),
        ]
        res = self.evaluator.evaluate("HEALTHY_Q4", treatment, control)
        self.assertEqual(res.status_code, "OK")
        self.assertEqual(res.decision, "PROMOTE_TREATMENT")
        self.assertGreater(res.on_time_uplift, 0.5)
        self.assertGreater(res.welch_z_score, 1.28)
        self.assertGreater(res.turnaround_hours_saved, 5.0)

    def test_retest_ceiling_breach_triggers_rollback_decision(self) -> None:
        treatment = [
            CohortObservation("T-1", 1, 1, 0.8, 20.0),
            CohortObservation("T-2", 1, 0, 0.9, 19.0),
            CohortObservation("T-3", 1, 0, 0.9, 19.0),
        ]
        control = [
            CohortObservation("C-1", 1, 0, 0.8, 22.0),
            CohortObservation("C-2", 1, 0, 0.8, 22.0),
            CohortObservation("C-3", 1, 0, 0.8, 22.0),
        ]
        res = self.evaluator.evaluate("BREACH_Q4", treatment, control)
        self.assertEqual(res.status_code, "GUARDRAIL_BREACH")
        self.assertEqual(res.decision, "ROLLBACK_GUARDRAIL_BREACH")
        self.assertTrue(res.guardrail_breached)

    def test_brier_and_ece_bounded_in_unit_interval(self) -> None:
        treatment = [
            CohortObservation("T-1", 1, 0, 0.9, 18.0),
            CohortObservation("T-2", 0, 0, 0.2, 24.0),
            CohortObservation("T-3", 1, 0, 0.85, 19.0),
        ]
        control = [
            CohortObservation("C-1", 1, 0, 0.7, 23.0),
            CohortObservation("C-2", 0, 0, 0.4, 25.0),
            CohortObservation("C-3", 1, 0, 0.7, 22.0),
        ]
        res = self.evaluator.evaluate("CAL_CHECK", treatment, control)
        self.assertTrue(0.0 <= res.brier_score <= 1.0)
        self.assertTrue(0.0 <= res.ece_score <= 1.0)

    def test_small_sample_cohort_holds_rollout(self) -> None:
        treatment = [CohortObservation("T-1", 1, 0, 0.9, 18.0)]
        control = [CohortObservation("C-1", 0, 0, 0.4, 26.0)]
        res = self.evaluator.evaluate("TINY", treatment, control)
        self.assertEqual(res.status_code, "LOW_SAMPLE_SIZE")
        self.assertEqual(res.decision, "HOLD_SMALL_SAMPLE")

    def test_rejects_invalid_observation_fields(self) -> None:
        with self.assertRaises(ValueError):
            CohortObservation.from_payload(
                {"order_id": "X1", "on_time": 2, "retest_failed": 0, "predicted_prob": 0.5}
            )
        with self.assertRaises(ValueError):
            CohortObservation.from_payload(
                {"order_id": "X2", "on_time": 1, "retest_failed": 0, "predicted_prob": 1.4}
            )


if __name__ == "__main__":
    unittest.main()
