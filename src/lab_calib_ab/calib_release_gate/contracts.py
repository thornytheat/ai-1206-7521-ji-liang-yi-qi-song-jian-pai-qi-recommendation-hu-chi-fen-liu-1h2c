"""Contracts for the raw-telemetry calibration release gate.

This module owns the vocabulary of the *送检熔断评估放行* domain:

* raw telemetry samples (with batch-level idempotency keys),
* versioned, immutable calibration baselines built only from confirmed samples,
* calibration evidence snapshots describing what is actually known,
* release verdicts that explicitly state whether they may still back a release.

All dataclasses are frozen and JSON-serializable through ``to_dict`` so that
verdicts can be embedded verbatim into the SHA-256 audit ledger.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any

# ---------------------------------------------------------------------------
# Status vocabulary
# ---------------------------------------------------------------------------

SAMPLE_CONFIRMED = "CONFIRMED"
SAMPLE_RETRACTED = "RETRACTED"

BASELINE_ACTIVE = "ACTIVE"
BASELINE_SUPERSEDED = "SUPERSEDED"
BASELINE_TAINTED = "TAINTED"

# Verdict admissibility (whether the verdict may back a release).
VERDICT_RELEASABLE = "RELEASABLE"
VERDICT_HOLD = "HOLD"
VERDICT_REJECTED = "REJECTED"

# Explicit reason codes carried inside every verdict / receipt.
REASON_INSUFFICIENT_SAMPLES = "INSUFFICIENT_CALIBRATION_SAMPLES"
REASON_LEGACY_FALLBACK = "LEGACY_BASELINE_FALLBACK"
REASON_SHIFT_SUSPECTED = "PENDING_SHIFT_SUSPECTED"
REASON_TOLERANCE_BREACH = "TELEMETRY_TOLERANCE_BREACH"
REASON_BASELINE_TAINTED = "CALIBRATION_BASELINE_TAINTED"
REASON_RETRACTED_SAMPLE = "SOURCE_SAMPLE_RETRACTED"
REASON_VERSION_SUPERSEDED = "BASELINE_VERSION_SUPERSEDED"


class ReleaseGateError(ValueError):
    """Base error for invalid release-gate inputs or illegal state transitions."""


class RetractionError(ReleaseGateError):
    """Raised when a late retraction targets an unknown or already retracted sample."""


class BaselinePromotionError(ReleaseGateError):
    """Raised when a calibration baseline cannot be promoted to a new version."""


@dataclass(frozen=True, slots=True)
class CalibReleasePolicy:
    """Thresholds controlling baseline sufficiency, shift suspicion, and tolerance."""

    min_calibration_samples: int = 8
    tolerance_sigma: float = 3.0
    shift_suspicion_sigma: float = 2.0
    variance_eps: float = 1e-9
    allow_legacy_fallback: bool = True

    def validate(self) -> None:
        if self.min_calibration_samples < 1:
            raise ReleaseGateError("min_calibration_samples must be >= 1")
        if not math.isfinite(self.tolerance_sigma) or self.tolerance_sigma <= 0.0:
            raise ReleaseGateError("tolerance_sigma must be finite and > 0")
        if not math.isfinite(self.shift_suspicion_sigma) or self.shift_suspicion_sigma <= 0.0:
            raise ReleaseGateError("shift_suspicion_sigma must be finite and > 0")
        if self.variance_eps <= 0.0:
            raise ReleaseGateError("variance_eps must be > 0")


@dataclass(frozen=True, slots=True)
class RawTelemetrySample:
    """One raw, unsmoothed telemetry observation with its idempotency identity."""

    sample_id: str
    value: float
    batch_id: str
    instrument_tag: str
    received_at: str
    status: str = SAMPLE_CONFIRMED
    retracted_at: str | None = None
    retraction_reason: str | None = None

    @property
    def dedup_key(self) -> tuple[str, str]:
        """Same-batch retry identity: a sample is unique per (batch_id, sample_id)."""
        return self.batch_id, self.sample_id

    @property
    def is_retracted(self) -> bool:
        return self.status == SAMPLE_RETRACTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "value": self.value,
            "batch_id": self.batch_id,
            "instrument_tag": self.instrument_tag,
            "received_at": self.received_at,
            "status": self.status,
            "retracted_at": self.retracted_at,
            "retraction_reason": self.retraction_reason,
            "dedup_key": list(self.dedup_key),
        }


@dataclass(frozen=True, slots=True)
class RawTelemetryIngest:
    """Validated ingestion request for a raw telemetry sample."""

    sample_id: str
    value: float
    batch_id: str
    instrument_tag: str
    received_at: str

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "RawTelemetryIngest":
        if not isinstance(payload, dict):
            raise ReleaseGateError("telemetry payload must be a JSON object")
        sample_id = str(payload.get("sample_id", "")).strip()
        batch_id = str(payload.get("batch_id", "")).strip()
        if not sample_id or not batch_id:
            raise ReleaseGateError("sample_id and batch_id are required")
        value = float(payload["value"])
        if not math.isfinite(value):
            raise ReleaseGateError("telemetry value must be finite")
        instrument_tag = str(payload.get("instrument_tag", "")).strip() or "UNKNOWN-INSTRUMENT"
        received_at = str(payload.get("received_at", "")).strip()
        if not received_at:
            raise ReleaseGateError("received_at ISO-8601 timestamp is required")
        return cls(
            sample_id=sample_id,
            value=value,
            batch_id=batch_id,
            instrument_tag=instrument_tag,
            received_at=received_at,
        )


@dataclass(frozen=True, slots=True)
class CalibrationBaseline:
    """Immutable versioned calibration evidence derived only from confirmed samples."""

    baseline_version: int
    config_hash: str
    mean_value: float
    population_variance: float
    sample_variance: float
    stable_std: float
    sample_count: int
    status: str
    is_legacy: bool
    source_sample_ids: tuple[str, ...]
    created_at: str
    taint_reasons: tuple[str, ...] = field(default_factory=tuple)

    @property
    def active(self) -> bool:
        return self.status == BASELINE_ACTIVE

    @property
    def tainted(self) -> bool:
        return self.status == BASELINE_TAINTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "baseline_version": self.baseline_version,
            "config_hash": self.config_hash,
            "mean_value": self.mean_value,
            "population_variance": self.population_variance,
            "sample_variance": self.sample_variance,
            "stable_std": self.stable_std,
            "sample_count": self.sample_count,
            "status": self.status,
            "is_legacy": self.is_legacy,
            "source_sample_ids": list(self.source_sample_ids),
            "created_at": self.created_at,
            "taint_reasons": list(self.taint_reasons),
        }


@dataclass(frozen=True, slots=True)
class CalibrationEvidence:
    """Evidence report describing exactly which calibration data backs a decision."""

    config_hash: str
    active_baseline_version: int | None
    active_baseline: CalibrationBaseline | None
    confirmed_sample_count: int
    retracted_sample_count: int
    unconfirmed_sample_count: int
    unconfirmed_sample_ids: tuple[str, ...]
    confirmed_sample_ids: tuple[str, ...]
    retracted_sample_ids: tuple[str, ...]
    baseline_versions: tuple[CalibrationBaseline, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "active_baseline_version": self.active_baseline_version,
            "active_baseline": self.active_baseline.to_dict() if self.active_baseline else None,
            "confirmed_sample_count": self.confirmed_sample_count,
            "retracted_sample_count": self.retracted_sample_count,
            "unconfirmed_sample_count": self.unconfirmed_sample_count,
            "unconfirmed_sample_ids": list(self.unconfirmed_sample_ids),
            "confirmed_sample_ids": list(self.confirmed_sample_ids),
            "retracted_sample_ids": list(self.retracted_sample_ids),
            "baseline_versions": [b.to_dict() for b in self.baseline_versions],
        }


@dataclass(frozen=True, slots=True)
class ReleaseEvaluationInput:
    """A release-admissibility request evaluated against the pinned calibration basis."""

    evaluation_id: str
    observed_value: float
    instrument_tag: str = "UNKNOWN-INSTRUMENT"
    min_required_samples: int | None = None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "ReleaseEvaluationInput":
        if not isinstance(payload, dict):
            raise ReleaseGateError("evaluation payload must be a JSON object")
        evaluation_id = str(payload.get("evaluation_id", "")).strip()
        if not evaluation_id:
            raise ReleaseGateError("evaluation_id is required for idempotent release decisions")
        observed_value = float(payload["observed_value"])
        if not math.isfinite(observed_value):
            raise ReleaseGateError("observed_value must be finite")
        instrument_tag = str(payload.get("instrument_tag", "")).strip() or "UNKNOWN-INSTRUMENT"
        raw_min = payload.get("min_required_samples")
        min_required = int(raw_min) if raw_min is not None else None
        if min_required is not None and min_required < 1:
            raise ReleaseGateError("min_required_samples must be >= 1 when provided")
        return cls(
            evaluation_id=evaluation_id,
            observed_value=observed_value,
            instrument_tag=instrument_tag,
            min_required_samples=min_required,
        )


@dataclass(frozen=True, slots=True)
class ReleaseVerdict:
    """An admissibility decision that names the exact calibration basis it relies on."""

    verdict_id: str
    evaluation_id: str
    admissibility: str
    releasable: bool
    baseline_version: int | None
    config_hash: str
    baseline_status: str | None
    is_legacy_basis: bool
    observed_value: float
    z_score: float | None
    tolerance_sigma: float | None
    evidence: CalibrationEvidence
    reason_codes: tuple[str, ...]
    revoked: bool = False
    revocation_reasons: tuple[str, ...] = field(default_factory=tuple)
    created_at: str = ""

    @property
    def basis_fingerprint(self) -> tuple[int | None, str]:
        """The single (baseline_version, config_hash) basis a ledger record must cite."""
        return self.baseline_version, self.config_hash

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict_id": self.verdict_id,
            "evaluation_id": self.evaluation_id,
            "admissibility": self.admissibility,
            "releasable": self.releasable,
            "baseline_version": self.baseline_version,
            "config_hash": self.config_hash,
            "baseline_status": self.baseline_status,
            "is_legacy_basis": self.is_legacy_basis,
            "observed_value": self.observed_value,
            "z_score": self.z_score,
            "tolerance_sigma": self.tolerance_sigma,
            "evidence": self.evidence.to_dict(),
            "reason_codes": list(self.reason_codes),
            "revoked": self.revoked,
            "revocation_reasons": list(self.revocation_reasons),
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class TelemetryIngestReceipt:
    """Result of a telemetry ingestion call, making retry idempotency explicit."""

    sample_id: str
    batch_id: str
    dedup_key: tuple[str, str]
    accepted: bool
    duplicate: bool
    status: str
    sample: RawTelemetrySample

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "batch_id": self.batch_id,
            "dedup_key": list(self.dedup_key),
            "accepted": self.accepted,
            "duplicate": self.duplicate,
            "status": self.status,
            "sample": self.sample.to_dict(),
        }


@dataclass(frozen=True, slots=True)
class BaselinePromotionReceipt:
    """Receipt for a calibration re-baseline (version switch)."""

    promoted: bool
    new_baseline: CalibrationBaseline | None
    previous_baseline: CalibrationBaseline | None
    confirmed_sample_count: int
    required_sample_count: int
    config_hash: str
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "promoted": self.promoted,
            "new_baseline": self.new_baseline.to_dict() if self.new_baseline else None,
            "previous_baseline": self.previous_baseline.to_dict() if self.previous_baseline else None,
            "confirmed_sample_count": self.confirmed_sample_count,
            "required_sample_count": self.required_sample_count,
            "config_hash": self.config_hash,
            "reason_codes": list(self.reason_codes),
        }


@dataclass(frozen=True, slots=True)
class SampleRetractionReceipt:
    """Receipt for a late wrong-sample withdrawal and every verdict it invalidates."""

    sample_id: str
    retracted: bool
    tainted_baseline_versions: tuple[int, ...]
    revoked_verdict_ids: tuple[str, ...]
    config_hash: str
    reason_codes: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "retracted": self.retracted,
            "tainted_baseline_versions": list(self.tainted_baseline_versions),
            "revoked_verdict_ids": list(self.revoked_verdict_ids),
            "config_hash": self.config_hash,
            "reason_codes": list(self.reason_codes),
        }
