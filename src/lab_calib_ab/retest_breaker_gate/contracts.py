"""Contracts for retest-failure circuit breaker and Helmholtz OOD rejection."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class BreakerPolicyConfig:
    """Guardrail thresholds controlling retest-rate trip and Helmholtz OOD rejection."""

    retest_rate_ceiling: float = 0.085
    ood_free_energy_ceiling: float = -1.25
    ood_znorm_ceiling: float = 4.5
    default_temperature: float = 1.0
    control_baseline_arm: str = "control_baseline"

    def validate(self) -> None:
        if not (0.0 <= self.retest_rate_ceiling <= 1.0):
            raise ValueError("retest_rate_ceiling must lie in [0, 1]")
        if self.default_temperature <= 0.0:
            raise ValueError("default_temperature must be strictly positive")
        if self.ood_znorm_ceiling <= 0.0:
            raise ValueError("ood_znorm_ceiling must be strictly positive")


@dataclass(frozen=True, slots=True)
class BreakerSignalInput:
    """Telemetry and model logit vector evaluated by the circuit breaker."""

    exp_code: str
    candidate_arm: str
    observed_retest_rate: float
    logits: tuple[float, ...]
    feature_z_values: tuple[float, ...] = ()
    temperature: float = 1.0

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "BreakerSignalInput":
        if not isinstance(payload, dict):
            raise ValueError("breaker payload must be a JSON object")
        exp_code = str(payload.get("exp_code", "")).strip()
        candidate_arm = str(payload.get("candidate_arm", "ranker_candidate")).strip()
        if not exp_code:
            raise ValueError("exp_code is required")
        retest_rate = float(payload["observed_retest_rate"])
        if not math.isfinite(retest_rate) or retest_rate < 0.0 or retest_rate > 1.0:
            raise ValueError("observed_retest_rate must be finite in [0, 1]")
        raw_logits = payload.get("logits")
        if not isinstance(raw_logits, (list, tuple)) or len(raw_logits) == 0:
            raise ValueError("logits must be a non-empty list of numbers")
        logits = tuple(float(v) for v in raw_logits)
        if any(not math.isfinite(v) for v in logits):
            raise ValueError("all logits must be finite")
        raw_z = payload.get("feature_z_values") or ()
        if not isinstance(raw_z, (list, tuple)):
            raise ValueError("feature_z_values must be a list of floats")
        z_vals = tuple(float(v) for v in raw_z)
        if any(not math.isfinite(v) for v in z_vals):
            raise ValueError("all feature_z_values must be finite")
        temperature = float(payload.get("temperature", 1.0))
        if not math.isfinite(temperature) or temperature <= 0.0:
            raise ValueError("temperature must be finite and > 0")
        return cls(
            exp_code=exp_code,
            candidate_arm=candidate_arm,
            observed_retest_rate=retest_rate,
            logits=logits,
            feature_z_values=z_vals,
            temperature=temperature,
        )


@dataclass(frozen=True, slots=True)
class BreakerVerdict:
    """Circuit breaker decision containing fallback routing arm and OOD diagnostics."""

    exp_code: str
    config_hash: str
    cache_hit: bool
    tripped: bool
    ood_rejected: bool
    active_arm: str
    observed_retest_rate: float
    free_energy: float
    z_norm: float
    softmax_probs: tuple[float, ...]
    trigger_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_code": self.exp_code,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "tripped": self.tripped,
            "ood_rejected": self.ood_rejected,
            "active_arm": self.active_arm,
            "observed_retest_rate": self.observed_retest_rate,
            "free_energy": self.free_energy,
            "z_norm": self.z_norm,
            "softmax_probs": list(self.softmax_probs),
            "trigger_reasons": list(self.trigger_reasons),
        }
