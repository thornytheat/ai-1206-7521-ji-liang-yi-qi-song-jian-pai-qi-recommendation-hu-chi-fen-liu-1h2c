"""Data contracts for mutually exclusive experiment conflict arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from lab_calib_ab.metro_req_router.contracts import ExperimentWindowSpec


@dataclass(frozen=True, slots=True)
class DomainCandidate:
    """Candidate experiment eligible inside a mutex domain prior to conflict resolution."""

    exp_code: str
    layer_id: str
    mutex_domain: str
    priority_rank: int
    traffic_weight: float
    treatment_arm: str
    scope_tags: tuple[str, ...] = ()

    @classmethod
    def from_window_spec(
        cls,
        spec: ExperimentWindowSpec,
        scope_tags: tuple[str, ...] = (),
    ) -> "DomainCandidate":
        return cls(
            exp_code=spec.exp_code,
            layer_id=spec.layer_id,
            mutex_domain=spec.mutex_domain,
            priority_rank=spec.priority_rank,
            traffic_weight=spec.traffic_weight,
            treatment_arm=spec.treatment_arm,
            scope_tags=scope_tags,
        )

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "DomainCandidate":
        if not isinstance(payload, dict):
            raise ValueError("candidate payload must be a JSON object")
        exp_code = str(payload.get("exp_code", "")).strip()
        layer_id = str(payload.get("layer_id", "")).strip()
        mutex_domain = str(payload.get("mutex_domain", "")).strip()
        treatment_arm = str(payload.get("treatment_arm", "")).strip()
        if not exp_code or not layer_id or not mutex_domain or not treatment_arm:
            raise ValueError("exp_code, layer_id, mutex_domain, and treatment_arm are required")
        priority_rank = int(payload["priority_rank"])
        traffic_weight = float(payload["traffic_weight"])
        if traffic_weight <= 0.0 or traffic_weight > 1.0:
            raise ValueError("traffic_weight must lie in (0, 1]")
        raw_tags = payload.get("scope_tags") or ()
        tags = tuple(str(t).strip() for t in raw_tags if str(t).strip())
        return cls(
            exp_code=exp_code,
            layer_id=layer_id,
            mutex_domain=mutex_domain,
            priority_rank=priority_rank,
            traffic_weight=traffic_weight,
            treatment_arm=treatment_arm,
            scope_tags=tags,
        )

    def sort_tuple(self) -> tuple[int, float, str]:
        """Total-order ranking key: smaller priority_rank wins, then higher weight, then exp_code."""
        return (self.priority_rank, -round(self.traffic_weight, 9), self.exp_code)

    def to_dict(self) -> dict[str, Any]:
        return {
            "exp_code": self.exp_code,
            "layer_id": self.layer_id,
            "mutex_domain": self.mutex_domain,
            "priority_rank": self.priority_rank,
            "traffic_weight": self.traffic_weight,
            "treatment_arm": self.treatment_arm,
            "scope_tags": list(self.scope_tags),
        }


@dataclass(frozen=True, slots=True)
class MutexDomainVerdict:
    """Single mutex domain arbitration winner and suppressed conflicting candidates."""

    mutex_domain: str
    winner: DomainCandidate
    suppressed_codes: tuple[str, ...]
    conflict_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutex_domain": self.mutex_domain,
            "winner": self.winner.to_dict(),
            "suppressed_codes": list(self.suppressed_codes),
            "conflict_count": self.conflict_count,
        }


@dataclass(frozen=True, slots=True)
class ArbitrationMatrixResult:
    """Order-invariant arbitration output across all mutex domains with cache telemetry."""

    config_hash: str
    cache_hit: bool
    order_invariant_digest: str
    domain_verdicts: tuple[MutexDomainVerdict, ...] = field(default_factory=tuple)
    active_arms_by_domain: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "order_invariant_digest": self.order_invariant_digest,
            "domain_verdicts": [v.to_dict() for v in self.domain_verdicts],
            "active_arms_by_domain": dict(self.active_arms_by_domain),
        }
