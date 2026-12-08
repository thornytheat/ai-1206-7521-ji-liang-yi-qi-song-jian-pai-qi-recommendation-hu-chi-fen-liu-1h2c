"""Contracts for optimistic-lock experiment transitions and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from lab_calib_ab.metro_req_router.contracts import ExperimentWindowSpec

ALLOWED_TRANSITION_ACTIONS = {
    "ROLLOUT": "ACTIVE",
    "TRIP": "TRIPPED",
    "ROLLBACK": "ROLLED_BACK",
    "PAUSE": "PAUSED",
}


@dataclass(frozen=True, slots=True)
class ExperimentRecord:
    """Persisted experiment slot record stored in calib_experiments."""

    exp_code: str
    layer_id: str
    mutex_domain: str
    priority_rank: int
    traffic_weight: float
    treatment_arm: str
    start_utc: str
    end_utc: str
    bucket_low: int
    bucket_high: int
    status: str
    version: int
    updated_at: str

    def to_window_spec(self) -> ExperimentWindowSpec:
        return ExperimentWindowSpec(
            exp_code=self.exp_code,
            layer_id=self.layer_id,
            mutex_domain=self.mutex_domain,
            priority_rank=self.priority_rank,
            traffic_weight=self.traffic_weight,
            treatment_arm=self.treatment_arm,
            start_utc=self.start_utc,
            end_utc=self.end_utc,
            bucket_low=self.bucket_low,
            bucket_high=self.bucket_high,
            status=self.status,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_code": self.exp_code,
            "layer_id": self.layer_id,
            "mutex_domain": self.mutex_domain,
            "priority_rank": self.priority_rank,
            "traffic_weight": self.traffic_weight,
            "treatment_arm": self.treatment_arm,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "bucket_low": self.bucket_low,
            "bucket_high": self.bucket_high,
            "status": self.status,
            "version": self.version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True, slots=True)
class TransitionRequest:
    """Optimistic-lock state transition command targeting a registered experiment."""

    exp_code: str
    action: str
    expected_version: int
    reason: str = ""
    new_traffic_weight: float | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "TransitionRequest":
        if not isinstance(payload, dict):
            raise ValueError("transition payload must be a JSON object")
        exp_code = str(payload.get("exp_code", "")).strip()
        action = str(payload.get("action", "")).strip().upper()
        if not exp_code or action not in ALLOWED_TRANSITION_ACTIONS:
            raise ValueError(f"exp_code and valid action ({sorted(ALLOWED_TRANSITION_ACTIONS)}) are required")
        expected_version = int(payload["expected_version"])
        if expected_version <= 0:
            raise ValueError("expected_version must be >= 1")
        reason = str(payload.get("reason", "")).strip()
        raw_weight = payload.get("new_traffic_weight")
        weight = float(raw_weight) if raw_weight is not None else None
        if weight is not None and (weight <= 0.0 or weight > 1.0):
            raise ValueError("new_traffic_weight must lie in (0, 1]")
        return cls(
            exp_code=exp_code,
            action=action,
            expected_version=expected_version,
            reason=reason,
            new_traffic_weight=weight,
        )


@dataclass(frozen=True, slots=True)
class TransitionReceipt:
    """Audit receipt returned after WAL commit and downstream cache invalidation."""

    exp_code: str
    previous_status: str
    new_status: str
    previous_version: int
    new_version: int
    previous_config_hash: str
    new_config_hash: str
    invalidated_modules: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_code": self.exp_code,
            "previous_status": self.previous_status,
            "new_status": self.new_status,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "previous_config_hash": self.previous_config_hash,
            "new_config_hash": self.new_config_hash,
            "invalidated_modules": dict(self.invalidated_modules),
        }


@dataclass(frozen=True, slots=True)
class RegistrySnapshot:
    """Full registry state and active config_hash."""

    config_hash: str
    meta_version: int
    experiments: tuple[ExperimentRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "meta_version": self.meta_version,
            "experiments": [item.to_dict() for item in self.experiments],
        }
