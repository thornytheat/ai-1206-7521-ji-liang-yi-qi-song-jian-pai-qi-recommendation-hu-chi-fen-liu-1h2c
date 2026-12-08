"""Contracts for calibration uplift, calibration error, and guardrail status codes."""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True, slots=True)
class CohortObservation:
    """Single instrument scheduling outcome record for treatment or control evaluation."""

    order_id: str
    on_time: int
    retest_failed: int
    predicted_prob: float
    turnaround_hours: float = 24.0

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "CohortObservation":
        if not isinstance(payload, dict):
            raise ValueError("cohort observation must be a JSON object")
        order_id = str(payload.get("order_id", "")).strip()
        if not order_id:
            raise ValueError("observation order_id is required")
        on_time = int(payload["on_time"])
        retest_failed = int(payload["retest_failed"])
        if on_time not in {0, 1} or retest_failed not in {0, 1}:
            raise ValueError("on_time and retest_failed must be 0 or 1")
        prob = float(payload["predicted_prob"])
        if not math.isfinite(prob) or prob < 0.0 or prob > 1.0:
            raise ValueError("predicted_prob must lie in [0, 1]")
        hours = float(payload.get("turnaround_hours", 24.0))
        if not math.isfinite(hours) or hours < 0.0:
            raise ValueError("turnaround_hours must be finite and >= 0")
        return cls(
            order_id=order_id,
            on_time=on_time,
            retest_failed=retest_failed,
            predicted_prob=prob,
            turnaround_hours=hours,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "on_time": self.on_time,
            "retest_failed": self.retest_failed,
            "predicted_prob": self.predicted_prob,
            "turnaround_hours": self.turnaround_hours,
        }


@dataclass(frozen=True, slots=True)
class UpliftReport:
    """Offline A/B uplift, calibration quality, and safety guardrail verdict."""

    cohort_name: str
    status_code: str
    decision: str
    treatment_count: int
    control_count: int
    treatment_on_time_rate: float
    control_on_time_rate: float
    on_time_uplift: float
    treatment_retest_rate: float
    control_retest_rate: float
    retest_rate_delta: float
    turnaround_hours_saved: float
    welch_z_score: float
    brier_score: float
    ece_score: float
    guardrail_breached: bool
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_name": self.cohort_name,
            "status_code": self.status_code,
            "decision": self.decision,
            "treatment_count": self.treatment_count,
            "control_count": self.control_count,
            "treatment_on_time_rate": self.treatment_on_time_rate,
            "control_on_time_rate": self.control_on_time_rate,
            "on_time_uplift": self.on_time_uplift,
            "treatment_retest_rate": self.treatment_retest_rate,
            "control_retest_rate": self.control_retest_rate,
            "retest_rate_delta": self.retest_rate_delta,
            "turnaround_hours_saved": self.turnaround_hours_saved,
            "welch_z_score": self.welch_z_score,
            "brier_score": self.brier_score,
            "ece_score": self.ece_score,
            "guardrail_breached": self.guardrail_breached,
            "notes": list(self.notes),
        }
