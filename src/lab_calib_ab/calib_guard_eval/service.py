"""Offline calibration, sensitivity sweep, permutation invariance, and OOD evaluation probe."""

from __future__ import annotations

from typing import Sequence

from lab_calib_ab.calib_guard_eval.contracts import (
    GuardProbeConfig,
    GuardProbeReport,
    OodBenchmarkSummary,
    TemperatureSweepPoint,
)
from lab_calib_ab.calib_srm_probe.service import CalibrationSrmProbe
from lab_calib_ab.cert_mutex_matrix.contracts import DomainCandidate
from lab_calib_ab.cert_mutex_matrix.service import CertMutexMatrixArbitrator
from lab_calib_ab.metro_req_router.service import MetrologyRequestRouter
from lab_calib_ab.metro_uplift_eval.contracts import CohortObservation
from lab_calib_ab.metro_uplift_eval.service import MetrologyUpliftEvaluator
from lab_calib_ab.retest_breaker_gate.contracts import BreakerPolicyConfig, BreakerSignalInput
from lab_calib_ab.retest_breaker_gate.service import (
    RetestBreakerGate,
    compute_helmholtz_free_energy,
)


class CalibrationGuardEvaluator:
    """Runs offline diagnostics across routing, mutex arbitration, SRM, and OOD breaker gates."""

    def __init__(
        self,
        router: MetrologyRequestRouter | None = None,
        arbitrator: CertMutexMatrixArbitrator | None = None,
        srm_probe: CalibrationSrmProbe | None = None,
        breaker_gate: RetestBreakerGate | None = None,
        uplift_eval: MetrologyUpliftEvaluator | None = None,
    ) -> None:
        self.router = router or MetrologyRequestRouter()
        self.arbitrator = arbitrator or CertMutexMatrixArbitrator()
        self.srm_probe = srm_probe or CalibrationSrmProbe()
        self.breaker_gate = breaker_gate or RetestBreakerGate(BreakerPolicyConfig())
        self.uplift_eval = uplift_eval or MetrologyUpliftEvaluator()

    def verify_bucketing_srm_calibration(self, cfg: GuardProbeConfig) -> tuple[float, bool]:
        """Simulate synthetic clerk/instrument keys and verify SHA-256 50/50 split uniformity."""
        arm_counts = {"control_baseline": 0, "treatment_candidate": 0}
        half = self.router.slot_count // 2
        for idx in range(cfg.probe_sample_count):
            key = f"CLK-{idx % 19:02d}:INS-{idx:05d}:THERM"
            bucket = self.router.compute_bucket(key, cfg.layer_id)
            if bucket < half:
                arm_counts["treatment_candidate"] += 1
            else:
                arm_counts["control_baseline"] += 1
        srm = self.srm_probe.check_srm(
            expected_ratios={"control_baseline": 0.5, "treatment_candidate": 0.5},
            observed_counts=arm_counts,
            alpha=cfg.srm_alpha,
        )
        return srm.p_value, not srm.srm_detected

    def verify_permutation_invariance(self, candidates: Sequence[DomainCandidate]) -> bool:
        """Check forward, reversed, and rotated candidate orderings produce identical winners."""
        if len(candidates) < 2:
            return True
        forward = self.arbitrator.arbitrate(candidates)
        reversed_res = self.arbitrator.arbitrate(list(reversed(candidates)))
        rotated = list(candidates[1:]) + [candidates[0]]
        rotated_res = self.arbitrator.arbitrate(rotated)
        return (
            forward.order_invariant_digest == reversed_res.order_invariant_digest
            and forward.order_invariant_digest == rotated_res.order_invariant_digest
            and forward.active_arms_by_domain == reversed_res.active_arms_by_domain
            and forward.active_arms_by_domain == rotated_res.active_arms_by_domain
        )

    def sweep_temperatures(
        self,
        in_dist_logits: Sequence[float],
        ood_logits: Sequence[float],
        temperatures: Sequence[float],
    ) -> list[TemperatureSweepPoint]:
        """Measure Helmholtz free-energy separation across a temperature grid."""
        points: list[TemperatureSweepPoint] = []
        for temp in temperatures:
            e_id = compute_helmholtz_free_energy(in_dist_logits, temperature=temp)
            e_ood = compute_helmholtz_free_energy(ood_logits, temperature=temp)
            points.append(
                TemperatureSweepPoint(
                    temperature=float(temp),
                    in_dist_free_energy=round(e_id, 6),
                    ood_free_energy=round(e_ood, 6),
                    energy_separation_gap=round(e_ood - e_id, 6),
                )
            )
        return points

    def benchmark_ood_rejection(self) -> OodBenchmarkSummary:
        """Evaluate OOD rejection recall and ID pass-through on calibrated metrology signals."""
        id_samples = (
            BreakerSignalInput("EXP_A", "arm_v2", 0.03, (3.4, 0.2, -1.1), (0.3, -0.2, 0.4), 1.0),
            BreakerSignalInput("EXP_A", "arm_v2", 0.04, (2.9, -0.4, -0.8), (-0.5, 0.1, 0.2), 1.0),
            BreakerSignalInput("EXP_A", "arm_v2", 0.05, (4.1, 0.0, -2.0), (0.8, -0.6, 0.5), 1.0),
        )
        ood_samples = (
            BreakerSignalInput("EXP_A", "arm_v2", 0.03, (0.05, -0.02, 0.01), (0.4, 0.2, 0.1), 1.0),
            BreakerSignalInput("EXP_A", "arm_v2", 0.04, (2.4, 0.1, -0.6), (3.8, -3.2, 2.9), 1.0),
            BreakerSignalInput("EXP_A", "arm_v2", 0.02, (-0.2, -0.3, -0.1), (4.1, 2.5, -1.8), 1.0),
        )
        id_passed = sum(1 for sig in id_samples if not self.breaker_gate.evaluate(sig).ood_rejected)
        ood_rejected = sum(1 for sig in ood_samples if self.breaker_gate.evaluate(sig).ood_rejected)
        fp_rate = round((len(id_samples) - id_passed) / len(id_samples), 6)
        recall = round(ood_rejected / len(ood_samples), 6)
        return OodBenchmarkSummary(
            in_dist_total=len(id_samples),
            in_dist_passed=id_passed,
            ood_total=len(ood_samples),
            ood_rejected=ood_rejected,
            ood_recall=recall,
            false_positive_rate=fp_rate,
        )

    def run_probe(self, cfg: GuardProbeConfig | None = None) -> GuardProbeReport:
        conf = cfg or GuardProbeConfig()
        p_val, calibrated = self.verify_bucketing_srm_calibration(conf)

        default_candidates = (
            DomainCandidate("EXP_P1", "layer_a", "dom_core", 10, 0.5, "arm_p1"),
            DomainCandidate("EXP_P2", "layer_b", "dom_core", 20, 0.5, "arm_p2"),
            DomainCandidate("EXP_P3", "layer_c", "dom_aux", 15, 0.4, "arm_p3"),
        )
        invariant = self.verify_permutation_invariance(default_candidates)
        sweep = self.sweep_temperatures(
            in_dist_logits=(3.5, 0.3, -1.2),
            ood_logits=(0.05, -0.02, 0.01),
            temperatures=conf.temperatures,
        )
        ood_bench = self.benchmark_ood_rejection()
        ok = calibrated and invariant and ood_bench.ood_recall >= 0.99 and ood_bench.false_positive_rate == 0.0
        return GuardProbeReport(
            probe_sample_count=conf.probe_sample_count,
            srm_p_value=round(p_val, 6),
            srm_calibrated=calibrated,
            permutation_invariant=invariant,
            temperature_sweep=tuple(sweep),
            ood_benchmark=ood_bench,
            overall_status="PASS" if ok else "WARN",
        )

    def evaluate_uplift_safety_check(
        self,
        cohort_name: str,
        treatment: Sequence[CohortObservation],
        control: Sequence[CohortObservation],
    ) -> dict[str, object]:
        return self.uplift_eval.evaluate(cohort_name, treatment, control).to_dict()
