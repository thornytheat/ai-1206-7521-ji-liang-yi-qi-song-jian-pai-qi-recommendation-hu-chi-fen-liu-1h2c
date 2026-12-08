"""Raw-telemetry calibration release gate service.

The gate turns *raw* (unsmoothed) telemetry into an explicit, auditable
release-admissibility decision while enforcing five invariants:

1. Same-batch retries of one telemetry feed are deduplicated on
   ``(batch_id, sample_id)`` and never counted twice into a baseline.
2. Calibration baselines are built only from CONFIRMED samples. When not enough
   new samples exist, the previous (legacy) baseline may still back a release,
   but only if the unconfirmed samples do not already look like a fresh shift.
3. A late wrong-sample withdrawal marks every baseline that absorbed it as
   TAINTED and revokes every verdict derived from those baselines, so an old
   decision can no longer be used to release anything.
4. Each evaluation pins an immutable ``(baseline_version, config_hash)`` basis;
   re-baselining mid-flight cannot mix versions because all state transitions
   are serialized under one lock and baselines are immutable once created.
5. Every verdict embeds the full calibration evidence it was based on.
"""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime, timezone
from typing import Any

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
    REASON_BASELINE_TAINTED,
    REASON_INSUFFICIENT_SAMPLES,
    REASON_LEGACY_FALLBACK,
    REASON_RETRACTED_SAMPLE,
    REASON_SHIFT_SUSPECTED,
    REASON_TOLERANCE_BREACH,
    REASON_VERSION_SUPERSEDED,
    ReleaseEvaluationInput,
    ReleaseGateError,
    ReleaseVerdict,
    RetractionError,
    SAMPLE_CONFIRMED,
    SAMPLE_RETRACTED,
    SampleRetractionReceipt,
    TelemetryIngestReceipt,
    VERDICT_HOLD,
    VERDICT_REJECTED,
    VERDICT_RELEASABLE,
)
from lab_calib_ab.calib_srm_probe import WelfordOnlineAccumulator


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class CalibrationReleaseGate:
    """Stateful, thread-safe calibration evidence store and release arbiter."""

    def __init__(
        self,
        policy: CalibReleasePolicy | None = None,
        initial_config_hash: str = "bootstrap-v1",
    ) -> None:
        self.policy = policy or CalibReleasePolicy()
        self.policy.validate()
        self._lock = threading.RLock()
        self._config_hash = str(initial_config_hash)
        # dedup key (batch_id, sample_id) -> sample; preserves first-seen order.
        self._samples: dict[tuple[str, str], RawTelemetrySample] = {}
        self._baselines: list[CalibrationBaseline] = []
        self._verdicts: dict[str, ReleaseVerdict] = {}

    # ------------------------------------------------------------------ utils
    @property
    def config_hash(self) -> str:
        with self._lock:
            return self._config_hash

    @property
    def sample_count(self) -> int:
        with self._lock:
            return len(self._samples)

    @property
    def baseline_count(self) -> int:
        with self._lock:
            return len(self._baselines)

    @property
    def verdict_count(self) -> int:
        with self._lock:
            return len(self._verdicts)

    def invalidate_cache(self, new_config_hash: str | None = None) -> int:
        """Bind a refreshed config_hash, mirroring the other gate/ledger modules."""
        with self._lock:
            if new_config_hash is not None:
                self._config_hash = str(new_config_hash)
            return 0

    def _confirmed_samples_locked(self) -> list[RawTelemetrySample]:
        return [s for s in self._samples.values() if s.status == SAMPLE_CONFIRMED]

    def _pending_samples_locked(self) -> list[RawTelemetrySample]:
        """Unconfirmed = samples not yet absorbed by the current baseline version."""
        current = self._current_baseline_locked()
        if current is None:
            return list(self._samples.values())
        absorbed = set(current.source_sample_ids)
        return [s for s in self._samples.values() if s.sample_id not in absorbed]

    def _current_baseline_locked(self) -> CalibrationBaseline | None:
        """The most recently promoted baseline, regardless of its lifecycle status."""
        return self._baselines[-1] if self._baselines else None

    def _welford_baseline_locked(
        self,
        version: int,
        is_legacy: bool,
        source_ids: tuple[str, ...],
        values: list[float],
        status: str,
        taint_reasons: tuple[str, ...] = (),
    ) -> CalibrationBaseline:
        accumulator = WelfordOnlineAccumulator(variance_eps=self.policy.variance_eps)
        accumulator.extend(values)
        stats = accumulator.finalize()
        return CalibrationBaseline(
            baseline_version=version,
            config_hash=self._config_hash,
            mean_value=stats.mean_value,
            population_variance=stats.population_variance,
            sample_variance=stats.sample_variance,
            stable_std=stats.stable_std,
            sample_count=stats.sample_count,
            status=status,
            is_legacy=is_legacy,
            source_sample_ids=source_ids,
            created_at=_utc_now_iso(),
            taint_reasons=taint_reasons,
        )

    # ------------------------------------------------------------ ingestion
    def ingest_telemetry(self, ingest: RawTelemetryIngest) -> TelemetryIngestReceipt:
        """Ingest one raw telemetry sample; same-batch retries are idempotent."""
        with self._lock:
            key = (ingest.batch_id, ingest.sample_id)
            existing = self._samples.get(key)
            if existing is not None:
                # Re-delivery (e.g.断线重试) must never enter the baseline twice.
                return TelemetryIngestReceipt(
                    sample_id=existing.sample_id,
                    batch_id=existing.batch_id,
                    dedup_key=key,
                    accepted=False,
                    duplicate=True,
                    status=existing.status,
                    sample=existing,
                )
            sample = RawTelemetrySample(
                sample_id=ingest.sample_id,
                value=ingest.value,
                batch_id=ingest.batch_id,
                instrument_tag=ingest.instrument_tag,
                received_at=ingest.received_at,
                status=SAMPLE_CONFIRMED,
            )
            self._samples[key] = sample
            return TelemetryIngestReceipt(
                sample_id=sample.sample_id,
                batch_id=sample.batch_id,
                dedup_key=key,
                accepted=True,
                duplicate=False,
                status=sample.status,
                sample=sample,
            )

    # ----------------------------------------------------------- retraction
    def retract_sample(
        self,
        sample_id: str,
        reason: str = "late_wrong_sample_withdrawal",
        retracted_at: str | None = None,
    ) -> SampleRetractionReceipt:
        """Withdraw a wrong sample, taint dependent baselines, revoke verdicts."""
        with self._lock:
            target: RawTelemetrySample | None = None
            for sample in self._samples.values():
                if sample.sample_id == sample_id:
                    target = sample
                    break
            if target is None:
                raise RetractionError(f"cannot retract unknown sample_id: {sample_id}")

            if target.is_retracted:
                # Idempotent retraction: report the already-applied consequences.
                tainted = tuple(
                    b.baseline_version
                    for b in self._baselines
                    if sample_id in b.source_sample_ids
                )
                revoked = tuple(
                    v.verdict_id
                    for v in self._verdicts.values()
                    if v.baseline_version in tainted and v.revoked
                )
                return SampleRetractionReceipt(
                    sample_id=sample_id,
                    retracted=False,
                    tainted_baseline_versions=tainted,
                    revoked_verdict_ids=revoked,
                    config_hash=self._config_hash,
                    reason_codes=(REASON_RETRACTED_SAMPLE,),
                )

            retracted_sample = RawTelemetrySample(
                sample_id=target.sample_id,
                value=target.value,
                batch_id=target.batch_id,
                instrument_tag=target.instrument_tag,
                received_at=target.received_at,
                status=SAMPLE_RETRACTED,
                retracted_at=retracted_at or _utc_now_iso(),
                retraction_reason=reason,
            )
            self._samples[target.dedup_key] = retracted_sample

            tainted_versions: list[int] = []
            for idx, baseline in enumerate(self._baselines):
                if sample_id in baseline.source_sample_ids:
                    tainted_versions.append(baseline.baseline_version)
                    self._baselines[idx] = CalibrationBaseline(
                        baseline_version=baseline.baseline_version,
                        config_hash=baseline.config_hash,
                        mean_value=baseline.mean_value,
                        population_variance=baseline.population_variance,
                        sample_variance=baseline.sample_variance,
                        stable_std=baseline.stable_std,
                        sample_count=baseline.sample_count,
                        status=BASELINE_TAINTED,
                        is_legacy=baseline.is_legacy,
                        source_sample_ids=baseline.source_sample_ids,
                        created_at=baseline.created_at,
                        taint_reasons=baseline.taint_reasons
                        + (f"{REASON_RETRACTED_SAMPLE}:{sample_id}",),
                    )

            tainted_set = set(tainted_versions)
            revoked_ids: list[str] = []
            for verdict_id, verdict in list(self._verdicts.items()):
                if verdict.baseline_version in tainted_set and not verdict.revoked:
                    self._verdicts[verdict_id] = ReleaseVerdict(
                        verdict_id=verdict.verdict_id,
                        evaluation_id=verdict.evaluation_id,
                        admissibility=verdict.admissibility,
                        releasable=False,
                        baseline_version=verdict.baseline_version,
                        config_hash=verdict.config_hash,
                        baseline_status=verdict.baseline_status,
                        is_legacy_basis=verdict.is_legacy_basis,
                        observed_value=verdict.observed_value,
                        z_score=verdict.z_score,
                        tolerance_sigma=verdict.tolerance_sigma,
                        evidence=verdict.evidence,
                        reason_codes=verdict.reason_codes,
                        revoked=True,
                        revocation_reasons=verdict.revocation_reasons
                        + (
                            REASON_RETRACTED_SAMPLE,
                            REASON_BASELINE_TAINTED,
                        ),
                        created_at=verdict.created_at,
                    )
                    revoked_ids.append(verdict_id)

            return SampleRetractionReceipt(
                sample_id=sample_id,
                retracted=True,
                tainted_baseline_versions=tuple(tainted_versions),
                revoked_verdict_ids=tuple(revoked_ids),
                config_hash=self._config_hash,
                reason_codes=(REASON_RETRACTED_SAMPLE, REASON_BASELINE_TAINTED),
            )

    # ------------------------------------------------------- baseline version
    def promote_baseline(
        self,
        min_required_samples: int | None = None,
    ) -> BaselinePromotionReceipt:
        """Re-baseline from all confirmed samples once enough are available."""
        with self._lock:
            required = (
                int(min_required_samples)
                if min_required_samples is not None
                else self.policy.min_calibration_samples
            )
            if required < 1:
                raise BaselinePromotionError("min_required_samples must be >= 1")

            previous = self._current_baseline_locked()
            confirmed = self._confirmed_samples_locked()
            reason_codes: list[str] = []

            if len(confirmed) < required:
                reason_codes.append(REASON_INSUFFICIENT_SAMPLES)
                return BaselinePromotionReceipt(
                    promoted=False,
                    new_baseline=None,
                    previous_baseline=previous,
                    confirmed_sample_count=len(confirmed),
                    required_sample_count=required,
                    config_hash=self._config_hash,
                    reason_codes=tuple(reason_codes),
                )

            # Supersede every prior baseline: an old basis must never be silently
            # reused once a freshly confirmed calibration version exists.
            for idx, baseline in enumerate(self._baselines):
                if baseline.status == BASELINE_ACTIVE:
                    self._baselines[idx] = CalibrationBaseline(
                        baseline_version=baseline.baseline_version,
                        config_hash=baseline.config_hash,
                        mean_value=baseline.mean_value,
                        population_variance=baseline.population_variance,
                        sample_variance=baseline.sample_variance,
                        stable_std=baseline.stable_std,
                        sample_count=baseline.sample_count,
                        status=BASELINE_SUPERSEDED,
                        is_legacy=baseline.is_legacy,
                        source_sample_ids=baseline.source_sample_ids,
                        created_at=baseline.created_at,
                        taint_reasons=baseline.taint_reasons,
                    )

            next_version = (
                max((b.baseline_version for b in self._baselines), default=0) + 1
            )
            source_ids = tuple(s.sample_id for s in confirmed)
            values = [s.value for s in confirmed]
            new_baseline = self._welford_baseline_locked(
                version=next_version,
                is_legacy=False,
                source_ids=source_ids,
                values=values,
                status=BASELINE_ACTIVE,
            )
            self._baselines.append(new_baseline)
            return BaselinePromotionReceipt(
                promoted=True,
                new_baseline=new_baseline,
                previous_baseline=previous,
                confirmed_sample_count=len(confirmed),
                required_sample_count=required,
                config_hash=self._config_hash,
                reason_codes=tuple(reason_codes),
            )

    def seed_legacy_baseline(
        self,
        values: list[float],
        source_sample_ids: tuple[str, ...] | None = None,
    ) -> CalibrationBaseline:
        """Register an externally supplied legacy calibration basis."""
        with self._lock:
            if not values:
                raise BaselinePromotionError("legacy baseline requires at least one value")
            for baseline in self._baselines:
                if baseline.status == BASELINE_ACTIVE:
                    raise BaselinePromotionError(
                        "an ACTIVE baseline already exists; promote before seeding a legacy basis"
                    )
            next_version = (
                max((b.baseline_version for b in self._baselines), default=0) + 1
            )
            ids = source_sample_ids or tuple(
                f"legacy-{next_version}-{idx}" for idx in range(len(values))
            )
            baseline = self._welford_baseline_locked(
                version=next_version,
                is_legacy=True,
                source_ids=ids,
                values=[float(v) for v in values],
                status=BASELINE_ACTIVE,
            )
            self._baselines.append(baseline)
            return baseline

    # --------------------------------------------------------------- evidence
    def evidence_snapshot(self) -> CalibrationEvidence:
        """Report exactly which calibration evidence is currently held."""
        with self._lock:
            active = self._current_baseline_locked()
            absorbed: set[str] = set()
            if active is not None:
                absorbed = set(active.source_sample_ids)
            confirmed = self._confirmed_samples_locked()
            retracted = [s for s in self._samples.values() if s.is_retracted]
            pending = [s for s in self._samples.values() if s.sample_id not in absorbed]
            return CalibrationEvidence(
                config_hash=self._config_hash,
                active_baseline_version=active.baseline_version if active else None,
                active_baseline=active,
                confirmed_sample_count=len(confirmed),
                retracted_sample_count=len(retracted),
                unconfirmed_sample_count=len(pending),
                unconfirmed_sample_ids=tuple(s.sample_id for s in pending),
                confirmed_sample_ids=tuple(s.sample_id for s in confirmed),
                retracted_sample_ids=tuple(s.sample_id for s in retracted),
                baseline_versions=tuple(self._baselines),
            )

    # ------------------------------------------------------------- evaluation
    def _z_score_locked(self, baseline: CalibrationBaseline, value: float) -> float:
        return (value - baseline.mean_value) / baseline.stable_std

    def _pending_shift_suspected_locked(
        self,
        baseline: CalibrationBaseline,
        min_required: int,
    ) -> tuple[bool, list[float]]:
        """Detect a fresh shift in samples not yet absorbed into the baseline.

        Only the not-yet-complete new cohort is inspected; a single consistently
        out-of-band observation is enough to flag that the legacy basis may be
        stale, so waiting for the full cohort never blinds the gate to a shift
        that already happened.
        """
        pending = [
            s
            for s in self._pending_samples_locked()
            if s.status == SAMPLE_CONFIRMED
        ]
        if not pending:
            return False, []
        z_scores = [self._z_score_locked(baseline, s.value) for s in pending]
        shifted = [z for z in z_scores if abs(z) > self.policy.shift_suspicion_sigma]
        return len(shifted) >= 1, z_scores

    def _verdict_id_locked(
        self,
        evaluation_id: str,
        baseline_version: int | None,
        observed_value: float,
    ) -> str:
        canonical = json.dumps(
            {
                "evaluation_id": evaluation_id,
                "baseline_version": baseline_version,
                "config_hash": self._config_hash,
                "observed_value": observed_value,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:20]

    def evaluate_release(
        self,
        request: ReleaseEvaluationInput,
    ) -> ReleaseVerdict:
        """Adjudicate whether the raw telemetry may back a release right now."""
        with self._lock:
            cached = self._verdicts.get(request.evaluation_id)
            if cached is not None:
                return cached

            min_required = (
                request.min_required_samples
                if request.min_required_samples is not None
                else self.policy.min_calibration_samples
            )
            evidence = self.evidence_snapshot()
            active = self._current_baseline_locked()
            reasons: list[str] = []
            baseline_version: int | None = None
            baseline_status: str | None = None
            is_legacy = False
            z_score: float | None = None
            admissibility = VERDICT_HOLD

            # Sufficiency is measured against the *calibrated* evidence: only
            # samples absorbed by the current non-legacy baseline count as a basis.
            # A legacy baseline is never a sufficient new-cohort basis on its own;
            # it may only be used through the shift-checked fallback branch below.
            calibrated_basis_ready = (
                active is not None
                and not active.tainted
                and not active.is_legacy
                and active.sample_count >= min_required
            )

            if calibrated_basis_ready:
                baseline_version = active.baseline_version
                baseline_status = active.status
                z_score = self._z_score_locked(active, request.observed_value)
                if abs(z_score) > self.policy.tolerance_sigma:
                    admissibility = VERDICT_REJECTED
                    reasons.append(REASON_TOLERANCE_BREACH)
                else:
                    admissibility = VERDICT_RELEASABLE
            else:
                # The new calibration cohort has not produced a sufficient basis yet.
                reasons.append(REASON_INSUFFICIENT_SAMPLES)
                if active is not None and active.tainted:
                    admissibility = VERDICT_REJECTED
                    baseline_version = active.baseline_version
                    baseline_status = active.status
                    reasons.append(REASON_BASELINE_TAINTED)
                elif active is None or not self.policy.allow_legacy_fallback:
                    # Nothing trustworthy to fall back to: wait for new samples.
                    admissibility = VERDICT_HOLD
                else:
                    shifted, _ = self._pending_shift_suspected_locked(
                        active, min_required
                    )
                    if shifted:
                        # Stale legacy basis would let a just-happened shift through.
                        admissibility = VERDICT_HOLD
                        reasons.append(REASON_SHIFT_SUSPECTED)
                    else:
                        admissibility = VERDICT_RELEASABLE
                        baseline_version = active.baseline_version
                        baseline_status = active.status
                        is_legacy = active.is_legacy
                        z_score = self._z_score_locked(active, request.observed_value)
                        reasons.append(REASON_LEGACY_FALLBACK)
                        if abs(z_score) > self.policy.tolerance_sigma:
                            admissibility = VERDICT_REJECTED
                            reasons.append(REASON_TOLERANCE_BREACH)

            verdict_id = self._verdict_id_locked(
                request.evaluation_id,
                baseline_version,
                request.observed_value,
            )
            verdict = ReleaseVerdict(
                verdict_id=verdict_id,
                evaluation_id=request.evaluation_id,
                admissibility=admissibility,
                releasable=admissibility == VERDICT_RELEASABLE,
                baseline_version=baseline_version,
                config_hash=self._config_hash,
                baseline_status=baseline_status,
                is_legacy_basis=is_legacy,
                observed_value=request.observed_value,
                z_score=round(z_score, 8) if z_score is not None else None,
                tolerance_sigma=(
                    self.policy.tolerance_sigma
                    if baseline_version is not None
                    else None
                ),
                evidence=evidence,
                reason_codes=tuple(reasons),
                created_at=_utc_now_iso(),
            )
            self._verdicts[request.evaluation_id] = verdict
            return verdict

    def get_verdict(self, evaluation_id: str) -> ReleaseVerdict | None:
        with self._lock:
            return self._verdicts.get(evaluation_id)

    def list_samples(self) -> tuple[RawTelemetrySample, ...]:
        with self._lock:
            return tuple(self._samples.values())

    def list_baselines(self) -> tuple[CalibrationBaseline, ...]:
        with self._lock:
            return tuple(self._baselines)

    def check_releasable(self, evaluation_id: str) -> ReleaseVerdict:
        """Re-validate a past verdict against the *current* calibration state."""
        with self._lock:
            verdict = self._verdicts.get(evaluation_id)
            if verdict is None:
                raise ReleaseGateError(f"unknown evaluation_id: {evaluation_id}")
            if verdict.revoked:
                return verdict
            if verdict.baseline_version is None:
                return verdict
            baseline = next(
                (b for b in self._baselines if b.baseline_version == verdict.baseline_version),
                None,
            )
            extra: list[str] = []
            if baseline is None:
                extra.append(REASON_VERSION_SUPERSEDED)
            elif baseline.tainted:
                extra.append(REASON_BASELINE_TAINTED)
            elif baseline.status == BASELINE_SUPERSEDED:
                # A superseded-but-untainted historical verdict stays documented but
                # can no longer back a *new* release action.
                extra.append(REASON_VERSION_SUPERSEDED)
            if not extra:
                return verdict
            updated = ReleaseVerdict(
                verdict_id=verdict.verdict_id,
                evaluation_id=verdict.evaluation_id,
                admissibility=verdict.admissibility,
                releasable=False,
                baseline_version=verdict.baseline_version,
                config_hash=verdict.config_hash,
                baseline_status=verdict.baseline_status,
                is_legacy_basis=verdict.is_legacy_basis,
                observed_value=verdict.observed_value,
                z_score=verdict.z_score,
                tolerance_sigma=verdict.tolerance_sigma,
                evidence=verdict.evidence,
                reason_codes=verdict.reason_codes,
                revoked=True,
                revocation_reasons=verdict.revocation_reasons + tuple(extra),
                created_at=verdict.created_at,
            )
            self._verdicts[evaluation_id] = updated
            return updated

    # -------------------------------------------------- ledger-coupled release
    def submit_release_evaluation(
        self,
        request: ReleaseEvaluationInput,
        ledger: Any,
        order_id: str,
        exp_code: str,
    ) -> dict[str, Any]:
        """Evaluate and append the ledger entry atomically against one basis.

        The verdict and the hash-chained ledger record cite the exact same
        ``(baseline_version, config_hash)``. A re-baseline racing with this call
        cannot interleave because both steps run while the gate lock is held and
        the ledger write is issued before the lock is released.
        """
        with self._lock:
            verdict = self.evaluate_release(request)
            event_type = "RELEASE_GRANT" if verdict.releasable else "RELEASE_BLOCKED"
            payload = {
                "verdict_id": verdict.verdict_id,
                "evaluation_id": verdict.evaluation_id,
                "admissibility": verdict.admissibility,
                "baseline_version": verdict.baseline_version,
                "baseline_status": verdict.baseline_status,
                "is_legacy_basis": verdict.is_legacy_basis,
                "z_score": verdict.z_score,
                "reason_codes": list(verdict.reason_codes),
                "evidence": verdict.evidence.to_dict(),
            }
            ledger_record = ledger.append_event(
                event_type=event_type,
                order_id=order_id,
                exp_code=exp_code,
                assigned_arm=(
                    "released" if verdict.releasable else "control_baseline"
                ),
                config_hash=verdict.config_hash,
                payload=payload,
            )
            return {
                "verdict": verdict.to_dict(),
                "basis": {
                    "baseline_version": verdict.baseline_version,
                    "config_hash": verdict.config_hash,
                },
                "ledger_entry": ledger_record.to_dict(),
            }
