"""Unit tests for calib_srm_probe Pearson chi-square SRM and Welford telemetry stability."""

from __future__ import annotations

import math
import unittest

from lab_calib_ab.calib_srm_probe import (
    CalibrationSrmProbe,
    WelfordOnlineAccumulator,
    chi_square_survival,
)


class TestCalibSrmProbe(unittest.TestCase):
    def setUp(self) -> None:
        self.probe = CalibrationSrmProbe(default_alpha=0.001, variance_eps=1e-9)

    def test_balanced_traffic_passes_srm_chi_square(self) -> None:
        res = self.probe.check_srm(
            expected_ratios={"control_baseline": 0.5, "treatment": 0.5},
            observed_counts={"control_baseline": 5020, "treatment": 4980},
        )
        self.assertFalse(res.srm_detected)
        self.assertEqual(res.degrees_of_freedom, 1)
        self.assertGreater(res.p_value, 0.5)

    def test_skewed_traffic_triggers_srm_alert(self) -> None:
        res = self.probe.check_srm(
            expected_ratios={"control_baseline": 0.5, "treatment": 0.5},
            observed_counts={"control_baseline": 5450, "treatment": 4550},
        )
        self.assertTrue(res.srm_detected)
        self.assertLess(res.p_value, 0.001)

    def test_welford_1e5_offset_and_zero_variance_stability(self) -> None:
        shifted_series = [100000.0 + delta for delta in (0.041, 0.045, 0.039, 0.043, 0.042)]
        stats_shifted = self.probe.summarize_telemetry(shifted_series)
        self.assertGreaterEqual(stats_shifted.population_variance, 0.0)
        self.assertGreaterEqual(stats_shifted.sample_variance, 0.0)
        self.assertAlmostEqual(stats_shifted.mean_value, 100000.042, places=6)
        self.assertAlmostEqual(stats_shifted.population_variance, 4e-6, places=9)
        self.assertTrue(math.isfinite(stats_shifted.stable_std))

        constant_series = [0.035] * 8
        stats_const = self.probe.summarize_telemetry(constant_series)
        self.assertTrue(stats_const.zero_variance_cohort)
        self.assertEqual(stats_const.population_variance, 0.0)
        self.assertTrue(math.isfinite(stats_const.stable_std))
        self.assertGreater(stats_const.stable_std, 0.0)

    def test_chi_square_survival_exact_and_multi_df(self) -> None:
        self.assertAlmostEqual(chi_square_survival(0.0, 1), 1.0, places=9)
        # For df=1, chi2=3.8414588 -> p ~ 0.05
        self.assertAlmostEqual(chi_square_survival(3.8414588, 1), 0.05, places=3)
        # For df=2, p = exp(-chi2 / 2)
        self.assertAlmostEqual(chi_square_survival(2.0, 2), math.exp(-1.0), places=9)
        # For df=4, chi2=9.4877 -> p ~ 0.05
        self.assertAlmostEqual(chi_square_survival(9.487729, 4), 0.05, places=3)

    def test_run_probe_reports_constant_and_alert_flags(self) -> None:
        report_const = self.probe.run_probe(
            cohort_id="C-CONST",
            expected_ratios={"c": 0.5, "t": 0.5},
            observed_counts={"c": 500, "t": 500},
            telemetry_series=[0.04, 0.04, 0.04, 0.04],
        )
        self.assertEqual(report_const.health_flag, "OK_CONSTANT_COHORT")

        report_alert = self.probe.run_probe(
            cohort_id="C-ALERT",
            expected_ratios={"c": 0.5, "t": 0.5},
            observed_counts={"c": 700, "t": 300},
            telemetry_series=[0.04, 0.05, 0.06],
        )
        self.assertEqual(report_alert.health_flag, "SRM_ALERT")

    def test_rejects_non_finite_telemetry_or_negative_counts(self) -> None:
        acc = WelfordOnlineAccumulator()
        with self.assertRaises(ValueError):
            acc.update(float("nan"))
        with self.assertRaises(ValueError):
            self.probe.check_srm({"a": 0.5, "b": 0.5}, {"a": -1, "b": 100})


if __name__ == "__main__":
    unittest.main()
