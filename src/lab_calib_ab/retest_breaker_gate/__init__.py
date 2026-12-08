"""Retest-failure circuit breaker with ±500 shifted LogSumExp/Softmax and Helmholtz OOD guard."""

from __future__ import annotations

from lab_calib_ab.retest_breaker_gate.contracts import (
    BreakerPolicyConfig,
    BreakerSignalInput,
    BreakerVerdict,
)
from lab_calib_ab.retest_breaker_gate.service import (
    RetestBreakerGate,
    compute_helmholtz_free_energy,
    compute_shifted_logsumexp,
    compute_shifted_softmax,
)

__all__ = [
    "BreakerPolicyConfig",
    "BreakerSignalInput",
    "BreakerVerdict",
    "RetestBreakerGate",
    "compute_helmholtz_free_energy",
    "compute_shifted_logsumexp",
    "compute_shifted_softmax",
]
