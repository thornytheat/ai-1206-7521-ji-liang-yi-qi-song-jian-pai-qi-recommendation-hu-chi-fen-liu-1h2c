"""Uplift evaluator with Welch Z, Brier/ECE calibration, and empty/all-negative guards."""

from __future__ import annotations

import math
from typing import Sequence

from lab_calib_ab.metro_uplift_eval.contracts import (
    CohortObservation,
    UpliftReport,
)


class MetrologyUpliftEvaluator:
    """Computes treatment vs control calibration uplift and enforces retest guardrails."""

    def __init__(
        self,
        retest_rate_ceiling: float = 0.085,
        ece_bins: int = 5,
        min_cohort_size: int = 2,
    ) -> None:
        if not (0.0 <= retest_rate_ceiling <= 1.0):
            raise ValueError("retest_rate_ceiling must be in [0, 1]")
        if ece_bins <= 0:
            raise ValueError("ece_bins must be positive")
        self.retest_rate_ceiling = float(retest_rate_ceiling)
        self.ece_bins = int(ece_bins)
        self.min_cohort_size = int(min_cohort_size)

    def _compute_brier_and_ece(self, records: Sequence[CohortObservation]) -> tuple[float, float]:
        if not records:
            return 0.0, 0.0
        n = len(records)
        brier = sum((r.predicted_prob - r.on_time) ** 2 for r in records) / n
        buckets: list[list[CohortObservation]] = [[] for _ in range(self.ece_bins)]
        for rec in records:
            idx = min(self.ece_bins - 1, int(rec.predicted_prob * self.ece_bins))
            buckets[idx].append(rec)
        ece = 0.0
        for bucket in buckets:
            if not bucket:
                continue
            avg_conf = sum(r.predicted_prob for r in bucket) / len(bucket)
            avg_acc = sum(r.on_time for r in bucket) / len(bucket)
            ece += (len(bucket) / n) * abs(avg_acc - avg_conf)
        return round(brier, 6), round(ece, 6)

    def _welch_z(self, p_t: float, n_t: int, p_c: float, n_c: int) -> float:
        if n_t <= 0 or n_c <= 0:
            return 0.0
        var_t = (p_t * (1.0 - p_t)) / n_t
        var_c = (p_c * (1.0 - p_c)) / n_c
        denom = math.sqrt(var_t + var_c + 1e-12)
        return round((p_t - p_c) / denom, 6)

    def evaluate(
        self,
        cohort_name: str,
        treatment_records: Sequence[CohortObservation],
        control_records: Sequence[CohortObservation],
    ) -> UpliftReport:
        """Evaluate treatment vs control uplift safely handling empty or all-negative cohorts."""
        n_t = len(treatment_records)
        n_c = len(control_records)
        if n_t == 0 or n_c == 0:
            return UpliftReport(
                cohort_name=cohort_name,
                status_code="EMPTY_COHORT",
                decision="HOLD_INSUFFICIENT_DATA",
                treatment_count=n_t,
                control_count=n_c,
                treatment_on_time_rate=0.0,
                control_on_time_rate=0.0,
                on_time_uplift=0.0,
                treatment_retest_rate=0.0,
                control_retest_rate=0.0,
                retest_rate_delta=0.0,
                turnaround_hours_saved=0.0,
                welch_z_score=0.0,
                brier_score=0.0,
                ece_score=0.0,
                guardrail_breached=False,
                notes=("one or both cohorts contain zero records",),
            )

        t_on_time = sum(r.on_time for r in treatment_records) / n_t
        c_on_time = sum(r.on_time for r in control_records) / n_c
        t_retest = sum(r.retest_failed for r in treatment_records) / n_t
        c_retest = sum(r.retest_failed for r in control_records) / n_c

        t_hours = sum(r.turnaround_hours for r in treatment_records) / n_t
        c_hours = sum(r.turnaround_hours for r in control_records) / n_c

        uplift = round(t_on_time - c_on_time, 6)
        retest_delta = round(t_retest - c_retest, 6)
        hours_saved = round(c_hours - t_hours, 4)
        z_score = self._welch_z(t_on_time, n_t, c_on_time, n_c)
        brier, ece = self._compute_brier_and_ece(treatment_records)

        all_negative_retest = all(r.retest_failed == 1 for r in treatment_records)
        all_zero_ontime = all(r.on_time == 0 for r in treatment_records)
        if all_negative_retest or all_zero_ontime:
            return UpliftReport(
                cohort_name=cohort_name,
                status_code="ALL_NEGATIVE_BUCKET",
                decision="BLOCK_ROLLOUT",
                treatment_count=n_t,
                control_count=n_c,
                treatment_on_time_rate=round(t_on_time, 6),
                control_on_time_rate=round(c_on_time, 6),
                on_time_uplift=uplift,
                treatment_retest_rate=round(t_retest, 6),
                control_retest_rate=round(c_retest, 6),
                retest_rate_delta=retest_delta,
                turnaround_hours_saved=hours_saved,
                welch_z_score=z_score,
                brier_score=brier,
                ece_score=ece,
                guardrail_breached=True,
                notes=("all treatment records failed retest or missed on-time target",),
            )

        breached = t_retest > self.retest_rate_ceiling
        notes: list[str] = []
        if breached:
            decision = "ROLLBACK_GUARDRAIL_BREACH"
            status_code = "GUARDRAIL_BREACH"
            notes.append(f"treatment retest rate {t_retest:.4f} exceeds ceiling {self.retest_rate_ceiling:.4f}")
        elif n_t < self.min_cohort_size or n_c < self.min_cohort_size:
            decision = "HOLD_SMALL_SAMPLE"
            status_code = "LOW_SAMPLE_SIZE"
            notes.append("sample count below min_cohort_size")
        elif uplift > 0.0 and z_score >= 1.28:
            decision = "PROMOTE_TREATMENT"
            status_code = "OK"
            notes.append("positive on-time uplift within retest guardrail")
        else:
            decision = "KEEP_OBSERVING"
            status_code = "OK"
            notes.append("no statistically significant uplift yet")

        return UpliftReport(
            cohort_name=cohort_name,
            status_code=status_code,
            decision=decision,
            treatment_count=n_t,
            control_count=n_c,
            treatment_on_time_rate=round(t_on_time, 6),
            control_on_time_rate=round(c_on_time, 6),
            on_time_uplift=uplift,
            treatment_retest_rate=round(t_retest, 6),
            control_retest_rate=round(c_retest, 6),
            retest_rate_delta=retest_delta,
            turnaround_hours_saved=hours_saved,
            welch_z_score=z_score,
            brier_score=brier,
            ece_score=ece,
            guardrail_breached=breached,
            notes=tuple(notes),
        )
