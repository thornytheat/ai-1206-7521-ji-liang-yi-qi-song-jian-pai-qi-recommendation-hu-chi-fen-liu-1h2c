"""Unit tests for calib_guard_eval offline calibration, sensitivity, and OOD probing."""

from __future__ import annotations

import unittest

from lab_calib_ab.calib_guard_eval import CalibrationGuardEvaluator, GuardProbeConfig
from lab_calib_ab.cert_mutex_matrix import DomainCandidate
from lab_calib_ab.metro_uplift_eval import CohortObservation


class TestCalibGuardEval(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = CalibrationGuardEvaluator()

    def test_bucketing_srm_uniformity_passes_calibration(self) -> None:
        p_val, calibrated = self.probe.verify_bucketing_srm_calibration(
            GuardProbeConfig(probe_sample_count=500, srm_alpha=0.001)
        )
        self.assertTrue(calibrated)
        self.assertGreater(p_val, 0.001)

    def test_permutation_invariance_across_orderings(self) -> None:
        cands = [
            DomainCandidate("EXP_1", "l1", "dom_x", 5, 0.5, "arm_1"),
            DomainCandidate("EXP_2", "l2", "dom_x", 15, 0.5, "arm_2"),
            DomainCandidate("EXP_3", "l3", "dom_y", 10, 0.4, "arm_3"),
        ]
        self.assertTrue(self.probe.verify_permutation_invariance(cands))

    def test_temperature_sweep_preserves_id_ood_separation(self) -> None:
        points = self.probe.sweep_temperatures(
            in_dist_logits=(3.6, 0.2, -1.1),
            ood_logits=(0.04, -0.02, 0.01),
            temperatures=(0.5, 1.0, 2.0),
        )
        self.assertEqual(len(points), 3)
        for pt in points:
            self.assertGreater(pt.energy_separation_gap, 0.0)

    def test_ood_benchmark_achieves_full_recall_zero_fp(self) -> None:
        summary = self.probe.benchmark_ood_rejection()
        self.assertEqual(summary.ood_recall, 1.0)
        self.assertEqual(summary.false_positive_rate, 0.0)

    def test_run_probe_returns_pass_status(self) -> None:
        report = self.probe.run_probe(GuardProbeConfig(probe_sample_count=400))
        self.assertEqual(report.overall_status, "PASS")
        self.assertTrue(report.srm_calibrated)
        self.assertTrue(report.permutation_invariant)
        self.assertIsNotNone(report.ood_benchmark)

    def test_uplift_safety_check_delegation(self) -> None:
        res = self.probe.evaluate_uplift_safety_check(
            "DELEGATE_EMPTY",
            treatment=[],
            control=[CohortObservation("C-1", 1, 0, 0.8, 20.0)],
        )
        self.assertEqual(res["status_code"], "EMPTY_COHORT")


if __name__ == "__main__":
    unittest.main()
