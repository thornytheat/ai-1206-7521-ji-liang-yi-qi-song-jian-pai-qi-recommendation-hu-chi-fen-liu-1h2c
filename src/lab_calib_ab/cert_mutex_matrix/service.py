"""Order-invariant mutex arbitration engine with config_hash cache invalidation."""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Iterable, Sequence

from lab_calib_ab.cert_mutex_matrix.contracts import (
    ArbitrationMatrixResult,
    DomainCandidate,
    MutexDomainVerdict,
)
from lab_calib_ab.metro_req_router.contracts import ExperimentWindowSpec


class CertMutexMatrixArbitrator:
    """Resolves mutually exclusive experiment conflicts deterministically regardless of input order."""

    def __init__(self, initial_config_hash: str = "bootstrap-v1") -> None:
        self._lock = threading.RLock()
        self._config_hash = initial_config_hash
        self._cache: dict[tuple[str, str], ArbitrationMatrixResult] = {}

    @property
    def config_hash(self) -> str:
        with self._lock:
            return self._config_hash

    @property
    def cache_size(self) -> int:
        with self._lock:
            return len(self._cache)

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Drop all cached arbitration matrices and optionally advance config_hash."""
        with self._lock:
            evicted = len(self._cache)
            self._cache.clear()
            if new_config_hash is not None:
                self._config_hash = str(new_config_hash)
            return evicted

    def _canonical_signature(self, candidates: Sequence[DomainCandidate]) -> str:
        """Compute an input-permutation-invariant SHA-256 signature over candidate tuples."""
        ordered_payload = [
            {
                "exp_code": c.exp_code,
                "layer_id": c.layer_id,
                "mutex_domain": c.mutex_domain,
                "priority_rank": c.priority_rank,
                "traffic_weight": round(c.traffic_weight, 9),
                "treatment_arm": c.treatment_arm,
            }
            for c in sorted(candidates, key=lambda item: (item.mutex_domain, *item.sort_tuple()))
        ]
        encoded = json.dumps(ordered_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()[:20]

    def arbitrate(
        self,
        candidates: Iterable[DomainCandidate],
        config_hash: str | None = None,
    ) -> ArbitrationMatrixResult:
        """Select exactly one winning experiment per mutex domain, invariant to input list order."""
        dedup_map: dict[tuple[str, str], DomainCandidate] = {}
        for item in candidates:
            key = (item.mutex_domain, item.exp_code)
            existing = dedup_map.get(key)
            if existing is None or item.sort_tuple() < existing.sort_tuple():
                dedup_map[key] = item

        canonical_list = list(dedup_map.values())
        sig = self._canonical_signature(canonical_list)

        with self._lock:
            active_hash = config_hash or self._config_hash
            if active_hash != self._config_hash and config_hash is not None:
                self._cache.clear()
                self._config_hash = active_hash
            cache_key = (active_hash, sig)
            cached = self._cache.get(cache_key)
            if cached is not None:
                return ArbitrationMatrixResult(
                    config_hash=cached.config_hash,
                    cache_hit=True,
                    order_invariant_digest=cached.order_invariant_digest,
                    domain_verdicts=cached.domain_verdicts,
                    active_arms_by_domain=dict(cached.active_arms_by_domain),
                )

        grouped: dict[str, list[DomainCandidate]] = {}
        for cand in canonical_list:
            grouped.setdefault(cand.mutex_domain, []).append(cand)

        verdicts: list[MutexDomainVerdict] = []
        arms_by_domain: dict[str, str] = {}
        for domain in sorted(grouped):
            ranked = sorted(grouped[domain], key=lambda item: item.sort_tuple())
            winner = ranked[0]
            suppressed = tuple(item.exp_code for item in ranked[1:])
            verdicts.append(
                MutexDomainVerdict(
                    mutex_domain=domain,
                    winner=winner,
                    suppressed_codes=suppressed,
                    conflict_count=len(suppressed),
                )
            )
            arms_by_domain[domain] = winner.treatment_arm

        result = ArbitrationMatrixResult(
            config_hash=active_hash,
            cache_hit=False,
            order_invariant_digest=sig,
            domain_verdicts=tuple(verdicts),
            active_arms_by_domain=arms_by_domain,
        )

        with self._lock:
            if active_hash == self._config_hash:
                self._cache[(active_hash, sig)] = result
        return result

    def arbitrate_windows(
        self,
        specs: Iterable[ExperimentWindowSpec],
        config_hash: str | None = None,
    ) -> ArbitrationMatrixResult:
        """Convenience adapter converting active ExperimentWindowSpec entries to DomainCandidates."""
        candidates = [DomainCandidate.from_window_spec(spec) for spec in specs]
        return self.arbitrate(candidates, config_hash=config_hash)
