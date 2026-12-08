"""Contracts for offline sensitivity sweeps, SRM calibration, and OOD probing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class GuardProbeConfig:
    """Parameters governing offline calibration and OOD sensitivity sweeps."""

    probe_sample_count: int = 400
    temperatures: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0)
    srm_alpha: float = 0.001
    layer_id: str = "layer_slot_ranker"

    @classmethod
    def from_payload(cls, payload: dict[str, Any] | None) -> "GuardProbeConfig":
        if not payload:
            return cls()
        count = int(payload.get("probe_sample_count", 400))
        if count < 20:
            raise ValueError("probe_sample_count must be >= 20")
        raw_temps = payload.get("temperatures") or (0.5, 1.0, 2.0, 4.0)
        temps = tuple(float(t) for t in raw_temps)
        if not temps or any(t <= 0.0 for t in temps):
            raise ValueError("temperatures must be non-empty positive numbers")
        alpha = float(payload.get("srm_alpha", 0.001))
        if not (0.0 < alpha < 1.0):
            raise ValueError("srm_alpha must lie in (0, 1)")
        layer_id = str(payload.get("layer_id", "layer_slot_ranker")).strip() or "layer_slot_ranker"
        return cls(
            probe_sample_count=count,
            temperatures=temps,
            srm_alpha=alpha,
            layer_id=layer_id,
        )


@dataclass(frozen=True, slots=True)
class TemperatureSweepPoint:
    """Free-energy gap between in-distribution and OOD logits at a given temperature."""

    temperature: float
    in_dist_free_energy: float
    ood_free_energy: float
    energy_separation_gap: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": self.temperature,
            "in_dist_free_energy": self.in_dist_free_energy,
            "ood_free_energy": self.ood_free_energy,
            "energy_separation_gap": self.energy_separation_gap,
        }


@dataclass(frozen=True, slots=True)
class OodBenchmarkSummary:
    """Detection accuracy metrics for Helmholtz + Z-norm OOD rejection."""

    in_dist_total: int
    in_dist_passed: int
    ood_total: int
    ood_rejected: int
    ood_recall: float
    false_positive_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "in_dist_total": self.in_dist_total,
            "in_dist_passed": self.in_dist_passed,
            "ood_total": self.ood_total,
            "ood_rejected": self.ood_rejected,
            "ood_recall": self.ood_recall,
            "false_positive_rate": self.false_positive_rate,
        }


@dataclass(frozen=True, slots=True)
class GuardProbeReport:
    """Consolidated offline probe verifying SRM calibration, invariance, and OOD safety."""

    probe_sample_count: int
    srm_p_value: float
    srm_calibrated: bool
    permutation_invariant: bool
    temperature_sweep: tuple[TemperatureSweepPoint, ...] = field(default_factory=tuple)
    ood_benchmark: OodBenchmarkSummary | None = None
    overall_status: str = "PASS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "probe_sample_count": self.probe_sample_count,
            "srm_p_value": self.srm_p_value,
            "srm_calibrated": self.srm_calibrated,
            "permutation_invariant": self.permutation_invariant,
            "temperature_sweep": [pt.to_dict() for pt in self.temperature_sweep],
            "ood_benchmark": self.ood_benchmark.to_dict() if self.ood_benchmark else None,
            "overall_status": self.overall_status,
        }
