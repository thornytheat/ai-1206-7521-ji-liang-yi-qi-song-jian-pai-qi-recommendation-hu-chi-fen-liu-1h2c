"""Pearson chi-square SRM monitor and single-pass Welford online statistics."""

from __future__ import annotations

import math
from typing import Iterable, Mapping

from lab_calib_ab.calib_srm_probe.contracts import (
    SrmCheckResult,
    TelemetryMonitorReport,
    WelfordStats,
)


def _gamma_series_lower(a: float, x: float) -> float:
    if x <= 0.0:
        return 0.0
    ap = a
    term = 1.0 / a
    total = term
    for _ in range(200):
        ap += 1.0
        term *= x / ap
        total += term
        if abs(term) < abs(total) * 1e-14:
            break
    return total * math.exp(-x + a * math.log(x) - math.lgamma(a))


def _gamma_cf_upper(a: float, x: float) -> float:
    b = x + 1.0 - a
    c = 1.0 / 1e-30
    d = 1.0 / max(b, 1e-30)
    h = d
    for idx in range(1, 201):
        an = -idx * (idx - a)
        b += 2.0
        d = an * d + b
        if abs(d) < 1e-30:
            d = 1e-30
        c = b + an / c
        if abs(c) < 1e-30:
            c = 1e-30
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-14:
            break
    return math.exp(-x + a * math.log(x) - math.lgamma(a)) * h


def chi_square_survival(chi_sq: float, df: int) -> float:
    """Compute upper-tail p-value P(X >= chi_sq) for chi-square(df) using stdlib math only."""
    if df <= 0:
        raise ValueError("degrees of freedom must be positive")
    if chi_sq <= 0.0:
        return 1.0
    if df == 1:
        return math.erfc(math.sqrt(chi_sq / 2.0))
    if df == 2:
        return math.exp(-chi_sq / 2.0)
    a = 0.5 * df
    x = 0.5 * chi_sq
    if x < a + 1.0:
        return max(0.0, min(1.0, 1.0 - _gamma_series_lower(a, x)))
    return max(0.0, min(1.0, _gamma_cf_upper(a, x)))


class WelfordOnlineAccumulator:
    """Numerically stable single-pass Welford mean/variance tracker for shifted/constant cohorts."""

    def __init__(self, variance_eps: float = 1e-9) -> None:
        if variance_eps <= 0.0:
            raise ValueError("variance_eps must be positive")
        self.variance_eps = float(variance_eps)
        self._count = 0
        self._mean = 0.0
        self._m2 = 0.0
        self._min_val = math.inf
        self._max_val = -math.inf

    def update(self, value: float) -> None:
        val = float(value)
        if not math.isfinite(val):
            raise ValueError(f"non-finite telemetry value rejected: {value!r}")
        self._count += 1
        if val < self._min_val:
            self._min_val = val
        if val > self._max_val:
            self._max_val = val
        delta = val - self._mean
        self._mean += delta / self._count
        delta2 = val - self._mean
        self._m2 = max(0.0, self._m2 + delta * delta2)

    def extend(self, values: Iterable[float]) -> "WelfordOnlineAccumulator":
        for item in values:
            self.update(item)
        return self

    def finalize(self) -> WelfordStats:
        if self._count == 0:
            raise ValueError("cannot finalize Welford stats with zero samples")
        pop_var = max(0.0, self._m2 / self._count)
        samp_var = max(0.0, self._m2 / (self._count - 1)) if self._count > 1 else 0.0
        stable_std = math.sqrt(pop_var + self.variance_eps)
        is_zero_var = pop_var <= 1e-15
        return WelfordStats(
            sample_count=self._count,
            mean_value=self._mean,
            population_variance=pop_var,
            sample_variance=samp_var,
            stable_std=stable_std,
            min_value=self._min_val,
            max_value=self._max_val,
            zero_variance_cohort=is_zero_var,
        )


class CalibrationSrmProbe:
    """Traffic SRM chi-square detector paired with Welford retest-telemetry dispersion checks."""

    def __init__(self, default_alpha: float = 0.001, variance_eps: float = 1e-9) -> None:
        if not (0.0 < default_alpha < 1.0):
            raise ValueError("default_alpha must be in (0, 1)")
        self.default_alpha = float(default_alpha)
        self.variance_eps = float(variance_eps)

    def check_srm(
        self,
        expected_ratios: Mapping[str, float],
        observed_counts: Mapping[str, int],
        alpha: float | None = None,
    ) -> SrmCheckResult:
        """Perform Pearson chi-square goodness-of-fit test on arm allocation counts."""
        if len(expected_ratios) < 2:
            raise ValueError("expected_ratios must contain at least 2 arms")
        ratio_sum = sum(float(v) for v in expected_ratios.values())
        if ratio_sum <= 0.0 or any(float(v) <= 0.0 for v in expected_ratios.values()):
            raise ValueError("all expected ratios must be strictly positive")

        normalized_ratios = {arm: float(val) / ratio_sum for arm, val in expected_ratios.items()}
        total_obs = sum(int(observed_counts.get(arm, 0)) for arm in normalized_ratios)
        if total_obs <= 0:
            raise ValueError("total observed assignments must be positive")

        chi_sq = 0.0
        deviations: dict[str, float] = {}
        for arm, ratio in normalized_ratios.items():
            obs = int(observed_counts.get(arm, 0))
            if obs < 0:
                raise ValueError(f"negative observed count for arm {arm}: {obs}")
            expected = total_obs * ratio
            chi_sq += ((obs - expected) ** 2) / expected
            deviations[arm] = round((obs / total_obs) - ratio, 6)

        df = len(normalized_ratios) - 1
        p_val = chi_square_survival(chi_sq, df)
        alpha_used = self.default_alpha if alpha is None else float(alpha)
        return SrmCheckResult(
            total_observations=total_obs,
            degrees_of_freedom=df,
            chi_square_stat=round(chi_sq, 6),
            p_value=p_val,
            alpha_threshold=alpha_used,
            srm_detected=(p_val < alpha_used),
            arm_deviations=deviations,
        )

    def summarize_telemetry(self, series: Iterable[float]) -> WelfordStats:
        """Run single-pass Welford aggregation over retest-failure or drift telemetry."""
        acc = WelfordOnlineAccumulator(variance_eps=self.variance_eps)
        acc.extend(series)
        return acc.finalize()

    def run_probe(
        self,
        cohort_id: str,
        expected_ratios: Mapping[str, float],
        observed_counts: Mapping[str, int],
        telemetry_series: Iterable[float],
        alpha: float | None = None,
    ) -> TelemetryMonitorReport:
        srm_res = self.check_srm(expected_ratios, observed_counts, alpha=alpha)
        stats = self.summarize_telemetry(telemetry_series)
        if srm_res.srm_detected:
            flag = "SRM_ALERT"
        elif stats.zero_variance_cohort:
            flag = "OK_CONSTANT_COHORT"
        else:
            flag = "HEALTHY"
        return TelemetryMonitorReport(
            cohort_id=cohort_id,
            srm=srm_res,
            telemetry_stats=stats,
            health_flag=flag,
        )
