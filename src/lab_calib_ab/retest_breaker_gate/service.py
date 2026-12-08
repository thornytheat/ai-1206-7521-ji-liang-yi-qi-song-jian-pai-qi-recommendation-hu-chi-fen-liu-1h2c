"""Numerically stable ±500 LogSumExp/Softmax, Helmholtz OOD guard, and retest breaker."""

from __future__ import annotations

import hashlib
import json
import math
import threading
from typing import Sequence

from lab_calib_ab.retest_breaker_gate.contracts import (
    BreakerPolicyConfig,
    BreakerSignalInput,
    BreakerVerdict,
)


def compute_shifted_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute T * log(sum(exp(x_i / T))) via max-shift to prevent ±500 overflow/underflow."""
    if not logits:
        raise ValueError("logits must be non-empty")
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError("temperature must be finite and positive")
    scaled = [float(val) / temperature for val in logits]
    if any(not math.isfinite(v) for v in scaled):
        raise ValueError("scaled logits contain non-finite values")
    peak = max(scaled)
    acc = sum(math.exp(v - peak) for v in scaled)
    return peak + math.log(acc)


def compute_shifted_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute temperature-scaled Softmax probabilities using max-subtraction stability."""
    if not logits:
        raise ValueError("logits must be non-empty")
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise ValueError("temperature must be finite and positive")
    scaled = [float(val) / temperature for val in logits]
    peak = max(scaled)
    exps = [math.exp(v - peak) for v in scaled]
    denom = sum(exps)
    return tuple(val / denom for val in exps)


def compute_helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute Helmholtz free energy E(x) = -T * LogSumExp(logits / T)."""
    lse = compute_shifted_logsumexp(logits, temperature=temperature)
    return -float(temperature) * lse


class RetestBreakerGate:
    """Automatic circuit breaker guarding retest-failure rate and OOD instrument requests."""

    def __init__(
        self,
        policy: BreakerPolicyConfig | None = None,
        initial_config_hash: str = "bootstrap-v1",
    ) -> None:
        self.policy = policy or BreakerPolicyConfig()
        self.policy.validate()
        self._lock = threading.RLock()
        self._config_hash = initial_config_hash
        self._cache: dict[tuple[str, str], BreakerVerdict] = {}

    @property
    def config_hash(self) -> str:
        with self._lock:
            return self._config_hash

    @property
    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Clear cached breaker decisions and optionally bind a refreshed config_hash."""
        with self._lock:
            evicted = len(self._cache)
            self._cache.clear()
            if new_config_hash is not None:
                self._config_hash = str(new_config_hash)
            return evicted

    def _signal_fingerprint(self, signal: BreakerSignalInput) -> str:
        payload = {
            "exp_code": signal.exp_code,
            "candidate_arm": signal.candidate_arm,
            "observed_retest_rate": round(signal.observed_retest_rate, 8),
            "logits": [round(v, 8) for v in signal.logits],
            "feature_z_values": [round(v, 8) for v in signal.feature_z_values],
            "temperature": round(signal.temperature, 8),
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:20]

    def evaluate(
        self,
        signal: BreakerSignalInput,
        config_hash: str | None = None,
    ) -> BreakerVerdict:
        """Assess retest-rate guardrail and Helmholtz + Z-norm OOD conditions."""
        sig_key = self._signal_fingerprint(signal)
        with self._lock:
            active_hash = config_hash or self._config_hash
            if config_hash is not None and config_hash != self._config_hash:
                self._cache.clear()
                self._config_hash = config_hash
            cached = self._cache.get((active_hash, sig_key))
            if cached is not None:
                return BreakerVerdict(
                    exp_code=cached.exp_code,
                    config_hash=cached.config_hash,
                    cache_hit=True,
                    tripped=cached.tripped,
                    ood_rejected=cached.ood_rejected,
                    active_arm=cached.active_arm,
                    observed_retest_rate=cached.observed_retest_rate,
                    free_energy=cached.free_energy,
                    z_norm=cached.z_norm,
                    softmax_probs=cached.softmax_probs,
                    trigger_reasons=cached.trigger_reasons,
                )

        probs = compute_shifted_softmax(signal.logits, temperature=signal.temperature)
        free_energy = compute_helmholtz_free_energy(signal.logits, temperature=signal.temperature)
        z_norm = math.sqrt(sum(v * v for v in signal.feature_z_values)) if signal.feature_z_values else 0.0

        reasons: list[str] = []
        retest_breached = signal.observed_retest_rate > self.policy.retest_rate_ceiling
        if retest_breached:
            reasons.append(
                f"RETEST_RATE_BREACH({signal.observed_retest_rate:.4f}>{self.policy.retest_rate_ceiling:.4f})"
            )

        energy_ood = free_energy > self.policy.ood_free_energy_ceiling
        znorm_ood = z_norm > self.policy.ood_znorm_ceiling
        if energy_ood:
            reasons.append(
                f"HELMHOLTZ_ENERGY_OOD({free_energy:.4f}>{self.policy.ood_free_energy_ceiling:.4f})"
            )
        if znorm_ood:
            reasons.append(
                f"TELEMETRY_ZNORM_OOD({z_norm:.4f}>{self.policy.ood_znorm_ceiling:.4f})"
            )

        ood_rejected = energy_ood or znorm_ood
        tripped = retest_breached or ood_rejected
        active_arm = self.policy.control_baseline_arm if tripped else signal.candidate_arm

        verdict = BreakerVerdict(
            exp_code=signal.exp_code,
            config_hash=active_hash,
            cache_hit=False,
            tripped=tripped,
            ood_rejected=ood_rejected,
            active_arm=active_arm,
            observed_retest_rate=signal.observed_retest_rate,
            free_energy=round(free_energy, 8),
            z_norm=round(z_norm, 8),
            softmax_probs=probs,
            trigger_reasons=tuple(reasons),
        )

        with self._lock:
            if active_hash == self.config_hash:
                self._cache[(active_hash, sig_key)] = verdict
        return verdict
