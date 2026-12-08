"""Unit tests for retest_breaker_gate ±500 LogSumExp/Softmax, Helmholtz OOD, and tripping."""

from __future__ import annotations

import decimal
import math
import unittest

from lab_calib_ab.retest_breaker_gate import (
    BreakerPolicyConfig,
    BreakerSignalInput,
    RetestBreakerGate,
    compute_helmholtz_free_energy,
    compute_shifted_logsumexp,
    compute_shifted_softmax,
)


def _decimal_logsumexp_oracle(values: tuple[float, ...], temperature: float) -> float:
    with decimal.localcontext() as ctx:
        ctx.prec = 50
        temp = decimal.Decimal(str(temperature))
        total = decimal.Decimal(0)
        for val in values:
            total += (decimal.Decimal(str(val)) / temp).exp()
        return float(total.ln())


class TestRetestBreakerGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = RetestBreakerGate(
            policy=BreakerPolicyConfig(
                retest_rate_ceiling=0.085,
                ood_free_energy_ceiling=-1.25,
                ood_znorm_ceiling=4.5,
                control_baseline_arm="control_baseline",
            ),
            initial_config_hash="cfg-v1",
        )

    def test_shifted_logsumexp_softmax_extreme_500_vs_decimal_oracle(self) -> None:
        for logits in ((500.0, 498.5, 495.0), (-500.0, -501.2, -504.0)):
            lse = compute_shifted_logsumexp(logits, temperature=1.0)
            oracle = _decimal_logsumexp_oracle(logits, 1.0)
            self.assertTrue(math.isfinite(lse))
            self.assertLess(abs(lse - oracle), 1e-6)

            probs = compute_shifted_softmax(logits, temperature=1.0)
            self.assertTrue(all(math.isfinite(p) for p in probs))
            self.assertAlmostEqual(sum(probs), 1.0, places=9)

    def test_helmholtz_free_energy_and_znorm_ood_rejection(self) -> None:
        # Flat uncertain logits yield high (less negative) Helmholtz free energy > -1.25
        flat_sig = BreakerSignalInput(
            exp_code="EXP_THERM",
            candidate_arm="ranker_v2",
            observed_retest_rate=0.03,
            logits=(0.04, -0.02, 0.01),
            feature_z_values=(0.2, -0.1, 0.3),
            temperature=1.0,
        )
        verdict_flat = self.gate.evaluate(flat_sig)
        self.assertTrue(verdict_flat.ood_rejected)
        self.assertTrue(verdict_flat.tripped)
        self.assertEqual(verdict_flat.active_arm, "control_baseline")
        self.assertGreater(verdict_flat.free_energy, -1.25)

        # Extreme telemetry feature vector triggers Z-norm OOD rejection
        znorm_sig = BreakerSignalInput(
            exp_code="EXP_THERM",
            candidate_arm="ranker_v2",
            observed_retest_rate=0.03,
            logits=(3.8, 0.2, -1.0),
            feature_z_values=(3.6, -2.9, 2.5),
            temperature=1.0,
        )
        verdict_z = self.gate.evaluate(znorm_sig)
        self.assertTrue(verdict_z.ood_rejected)
        self.assertEqual(verdict_z.active_arm, "control_baseline")
        self.assertGreater(verdict_z.z_norm, 4.5)

    def test_retest_rate_breach_trips_to_control_baseline(self) -> None:
        breach_sig = BreakerSignalInput(
            exp_code="EXP_THERM",
            candidate_arm="ranker_v2",
            observed_retest_rate=0.118,
            logits=(3.6, 0.2, -1.0),
            feature_z_values=(0.2, 0.1, -0.3),
        )
        verdict = self.gate.evaluate(breach_sig)
        self.assertTrue(verdict.tripped)
        self.assertFalse(verdict.ood_rejected)
        self.assertEqual(verdict.active_arm, "control_baseline")
        self.assertTrue(any("RETEST_RATE_BREACH" in r for r in verdict.trigger_reasons))

    def test_healthy_in_distribution_signal_preserves_candidate_arm(self) -> None:
        healthy_sig = BreakerSignalInput(
            exp_code="EXP_THERM",
            candidate_arm="ranker_v2",
            observed_retest_rate=0.035,
            logits=(3.8, 0.2, -1.2),
            feature_z_values=(0.3, -0.4, 0.2),
        )
        verdict = self.gate.evaluate(healthy_sig)
        self.assertFalse(verdict.tripped)
        self.assertFalse(verdict.ood_rejected)
        self.assertEqual(verdict.active_arm, "ranker_v2")
        self.assertLess(compute_helmholtz_free_energy((3.8, 0.2, -1.2), 1.0), -1.25)

    def test_breaker_cache_hit_and_invalidation(self) -> None:
        sig = BreakerSignalInput("EXP_A", "arm_a", 0.04, (3.4, 0.1, -0.8), (0.1, 0.2))
        first = self.gate.evaluate(sig, config_hash="cfg-v1")
        self.assertFalse(first.cache_hit)
        second = self.gate.evaluate(sig, config_hash="cfg-v1")
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.gate.cache_size, 1)

        evicted = self.gate.invalidate_cache("cfg-v2")
        self.assertEqual(evicted, 1)
        third = self.gate.evaluate(sig)
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "cfg-v2")

    def test_rejects_non_finite_logits_or_bad_temperature(self) -> None:
        with self.assertRaises(ValueError):
            BreakerSignalInput.from_payload(
                {
                    "exp_code": "EXP_A",
                    "observed_retest_rate": 0.04,
                    "logits": [1.0, float("inf")],
                }
            )
        with self.assertRaises(ValueError):
            compute_shifted_logsumexp([1.0, 2.0], temperature=0.0)


if __name__ == "__main__":
    unittest.main()
