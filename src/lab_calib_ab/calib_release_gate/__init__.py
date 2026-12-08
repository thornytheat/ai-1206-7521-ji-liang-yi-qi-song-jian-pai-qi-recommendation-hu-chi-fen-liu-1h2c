"""Raw-telemetry calibration release gate: evidence-based release admissibility."""

from __future__ import annotations

from lab_calib_ab.calib_release_gate.contracts import (
    BASELINE_ACTIVE,
    BASELINE_SUPERSEDED,
    BASELINE_TAINTED,
    BaselinePromotionError,
    BaselinePromotionReceipt,
    CalibReleasePolicy,
    CalibrationBaseline,
    CalibrationEvidence,
    RawTelemetryIngest,
    RawTelemetrySample,
    ReleaseEvaluationInput,
    ReleaseGateError,
    ReleaseVerdict,
    RetractionError,
    SampleRetractionReceipt,
    TelemetryIngestReceipt,
    VERDICT_HOLD,
    VERDICT_REJECTED,
    VERDICT_RELEASABLE,
)
from lab_calib_ab.calib_release_gate.service import CalibrationReleaseGate

__all__ = [
    "BASELINE_ACTIVE",
    "BASELINE_SUPERSEDED",
    "BASELINE_TAINTED",
    "BaselinePromotionError",
    "BaselinePromotionReceipt",
    "CalibReleasePolicy",
    "CalibrationBaseline",
    "CalibrationEvidence",
    "CalibrationReleaseGate",
    "RawTelemetryIngest",
    "RawTelemetrySample",
    "ReleaseEvaluationInput",
    "ReleaseGateError",
    "ReleaseVerdict",
    "RetractionError",
    "SampleRetractionReceipt",
    "TelemetryIngestReceipt",
    "VERDICT_HOLD",
    "VERDICT_REJECTED",
    "VERDICT_RELEASABLE",
]
