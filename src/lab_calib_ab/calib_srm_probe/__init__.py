"""SRM chi-square traffic-ratio monitor and numerically stable Welford telemetry probe."""

from __future__ import annotations

from lab_calib_ab.calib_srm_probe.contracts import (
    SrmCheckResult,
    TelemetryMonitorReport,
    WelfordStats,
)
from lab_calib_ab.calib_srm_probe.service import (
    CalibrationSrmProbe,
    WelfordOnlineAccumulator,
    chi_square_survival,
)

__all__ = [
    "CalibrationSrmProbe",
    "SrmCheckResult",
    "TelemetryMonitorReport",
    "WelfordOnlineAccumulator",
    "WelfordStats",
    "chi_square_survival",
]
