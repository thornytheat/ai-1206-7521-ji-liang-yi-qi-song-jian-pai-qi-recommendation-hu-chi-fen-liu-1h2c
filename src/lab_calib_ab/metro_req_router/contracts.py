"""Contracts and canonical UTC/text normalizers for metrology intake routing."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

_ZERO_WIDTH_TRANSLATION = str.maketrans(
    {
        "\ufeff": "",
        "\u200b": "",
        "\u200c": "",
        "\u200d": "",
        "\u2060": "",
        "\u3000": " ",
        "\xa0": " ",
    }
)

_MULTISPACE_PATTERN = re.compile(r"\s+")


def sanitize_metrology_text(raw_text: str) -> str:
    """Strip BOM/zero-width artifacts, fold full-width glyphs via NFKC, and normalize spaces."""
    if not isinstance(raw_text, str):
        raise ValueError("raw text must be a string")
    cleaned = raw_text.translate(_ZERO_WIDTH_TRANSLATION)
    folded = unicodedata.normalize("NFKC", cleaned)
    return _MULTISPACE_PATTERN.sub(" ", folded).strip()


def normalize_utc_epoch(timestamp_str: str) -> int:
    """Convert an ISO-8601 timestamp string (Z, +HH:MM, or naive UTC) to integer UTC epoch seconds."""
    cleaned = sanitize_metrology_text(timestamp_str)
    if not cleaned:
        raise ValueError("empty timestamp string")
    if cleaned.endswith("Z") or cleaned.endswith("z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"invalid ISO-8601 timestamp: {timestamp_str!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return int(parsed.timestamp())


@dataclass(frozen=True, slots=True)
class MetrologyScopeProfile:
    """Parsed ISO/IEC 17025 calibration discipline, standard, and uncertainty class."""

    discipline_code: str
    accreditation_std: str
    uncertainty_class: str
    uncertainty_ppm: float
    normalized_text: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "discipline_code": self.discipline_code,
            "accreditation_std": self.accreditation_std,
            "uncertainty_class": self.uncertainty_class,
            "uncertainty_ppm": self.uncertainty_ppm,
            "normalized_text": self.normalized_text,
        }


@dataclass(frozen=True, slots=True)
class IntakeOrder:
    """Sanitized calibration scheduling recommendation request submitted by an intake clerk."""

    order_id: str
    clerk_id: str
    instrument_tag: str
    raw_scope_text: str
    requested_at: str
    urgency_tier: str = "NORMAL"
    telemetry_features: tuple[float, ...] = ()

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "IntakeOrder":
        if not isinstance(payload, dict):
            raise ValueError("intake order payload must be a JSON object")
        order_id = sanitize_metrology_text(str(payload.get("order_id", "")))
        clerk_id = sanitize_metrology_text(str(payload.get("clerk_id", "")))
        instrument_tag = sanitize_metrology_text(str(payload.get("instrument_tag", "")))
        raw_scope_text = str(payload.get("raw_scope_text", ""))
        requested_at = sanitize_metrology_text(str(payload.get("requested_at", "")))
        urgency_tier = sanitize_metrology_text(str(payload.get("urgency_tier", "NORMAL"))).upper()
        if not order_id or not clerk_id or not requested_at:
            raise ValueError("order_id, clerk_id, and requested_at are required")
        if urgency_tier not in {"NORMAL", "EXPEDITED", "EMERGENCY"}:
            raise ValueError(f"unsupported urgency_tier: {urgency_tier}")
        normalize_utc_epoch(requested_at)
        raw_feats = payload.get("telemetry_features") or []
        if not isinstance(raw_feats, (list, tuple)):
            raise ValueError("telemetry_features must be a list of floats")
        feats = tuple(float(val) for val in raw_feats)
        return cls(
            order_id=order_id,
            clerk_id=clerk_id,
            instrument_tag=instrument_tag or f"TAG-{order_id}",
            raw_scope_text=raw_scope_text,
            requested_at=requested_at,
            urgency_tier=urgency_tier,
            telemetry_features=feats,
        )


@dataclass(frozen=True, slots=True)
class ExperimentWindowSpec:
    """Experiment flight window and bucketing specification using half-open [start, end) UTC bounds."""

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
    status: str = "ACTIVE"

    def bounds_epoch(self) -> tuple[int, int]:
        start_ep = normalize_utc_epoch(self.start_utc)
        end_ep = normalize_utc_epoch(self.end_utc)
        if end_ep <= start_ep:
            raise ValueError(f"experiment {self.exp_code} has empty/inverted window [{self.start_utc}, {self.end_utc})")
        return start_ep, end_ep

    def contains_epoch(self, target_epoch: int) -> bool:
        start_ep, end_ep = self.bounds_epoch()
        return start_ep <= target_epoch < end_ep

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
        }


@dataclass(frozen=True, slots=True)
class WindowOverlapConflict:
    """Overlap conflict detected between two flight windows inside the same mutex domain."""

    mutex_domain: str
    first_exp: str
    second_exp: str
    overlap_start_epoch: int
    overlap_end_epoch: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "mutex_domain": self.mutex_domain,
            "first_exp": self.first_exp,
            "second_exp": self.second_exp,
            "overlap_start_epoch": self.overlap_start_epoch,
            "overlap_end_epoch": self.overlap_end_epoch,
        }


@dataclass(frozen=True, slots=True)
class LayerRoutingDecision:
    """Deterministic routing verdict for a single intake order across active layers."""

    order_id: str
    routing_key: str
    request_epoch: int
    scope_profile: MetrologyScopeProfile
    bucket_by_layer: dict[str, int] = field(default_factory=dict)
    eligible_experiments: tuple[ExperimentWindowSpec, ...] = ()
    window_overlaps: tuple[WindowOverlapConflict, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "routing_key": self.routing_key,
            "request_epoch": self.request_epoch,
            "scope_profile": self.scope_profile.to_dict(),
            "bucket_by_layer": dict(self.bucket_by_layer),
            "eligible_experiments": [exp.to_dict() for exp in self.eligible_experiments],
            "window_overlaps": [ov.to_dict() for ov in self.window_overlaps],
        }
