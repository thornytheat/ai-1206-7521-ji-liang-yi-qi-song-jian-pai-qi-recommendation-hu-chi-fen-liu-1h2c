"""Data contracts for SRM chi-square traffic balance and Welford telemetry monitoring."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class SrmCheckResult:
    """Result of Pearson chi-square Sample Ratio Mismatch check across assigned arms."""

    total_observations: int
    degrees_of_freedom: int
    chi_square_stat: float
    p_value: float
    alpha_threshold: float
    srm_detected: bool
    arm_deviations: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_observations": self.total_observations,
            "degrees_of_freedom": self.degrees_of_freedom,
            "chi_square_stat": self.chi_square_stat,
            "p_value": self.p_value,
            "alpha_threshold": self.alpha_threshold,
            "srm_detected": self.srm_detected,
            "arm_deviations": dict(self.arm_deviations),
        }


@dataclass(frozen=True, slots=True)
class WelfordStats:
    """Single-pass Welford summary over retest-failure rate or metrology drift telemetry."""

    sample_count: int
    mean_value: float
    population_variance: float
    sample_variance: float
    stable_std: float
    min_value: float
    max_value: float
    zero_variance_cohort: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_count": self.sample_count,
            "mean_value": self.mean_value,
            "population_variance": self.population_variance,
            "sample_variance": self.sample_variance,
            "stable_std": self.stable_std,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "zero_variance_cohort": self.zero_variance_cohort,
        }


@dataclass(frozen=True, slots=True)
class TelemetryMonitorReport:
    """Combined SRM traffic balance check and Welford retest-rate dispersion report."""

    cohort_id: str
    srm: SrmCheckResult
    telemetry_stats: WelfordStats
    health_flag: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_id": self.cohort_id,
            "srm": self.srm.to_dict(),
            "telemetry_stats": self.telemetry_stats.to_dict(),
            "health_flag": self.health_flag,
        }
