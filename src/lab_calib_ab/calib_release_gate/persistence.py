"""SQLite WAL persistence for the in-memory CalibrationReleaseGate.

The gate itself stays a pure, lock-protected domain engine. This repository
hydrates gate state from the shared WAL database on startup and snapshots every
mutation back, so late sample retractions and idempotent retry keys survive
process restarts and CLI re-invocations. All writes run inside the storage's
``BEGIN IMMEDIATE`` transactions, matching the registry/ledger concurrency model.
"""

from __future__ import annotations

import json
from typing import Any

from lab_calib_ab.calib_release_gate.contracts import (
    CalibrationBaseline,
    RawTelemetrySample,
    ReleaseVerdict,
    SAMPLE_CONFIRMED,
)
from lab_calib_ab.calib_release_gate.service import CalibrationReleaseGate
from lab_calib_ab.calib_wal_db import LabWalStorage


class ReleaseGateStateRepository:
    """Hydrate and persist release-gate samples, baselines, and verdicts."""

    def __init__(self, storage: LabWalStorage) -> None:
        self.storage = storage

    def hydrate(self, gate: CalibrationReleaseGate) -> int:
        """Rebuild gate memory from durable rows; returns restored sample count."""
        with self.storage.read_session() as conn:
            sample_rows = conn.execute(
                """
                SELECT batch_id, sample_id, value, instrument_tag, received_at,
                       status, retracted_at, retraction_reason
                FROM calib_release_samples
                ORDER BY rowid ASC;
                """
            ).fetchall()
            baseline_rows = conn.execute(
                """
                SELECT baseline_version, config_hash, mean_value, population_variance,
                       sample_variance, stable_std, sample_count, status, is_legacy,
                       source_sample_ids, created_at, taint_reasons
                FROM calib_release_baselines
                ORDER BY baseline_version ASC;
                """
            ).fetchall()
            verdict_rows = conn.execute(
                "SELECT evaluation_id, verdict_json FROM calib_release_verdicts ORDER BY rowid ASC;"
            ).fetchall()

        with gate._lock:  # noqa: SLF001 - coordinated hydration of the domain engine
            gate._samples.clear()
            for row in sample_rows:
                sample = RawTelemetrySample(
                    sample_id=str(row["sample_id"]),
                    value=float(row["value"]),
                    batch_id=str(row["batch_id"]),
                    instrument_tag=str(row["instrument_tag"]),
                    received_at=str(row["received_at"]),
                    status=str(row["status"]),
                    retracted_at=row["retracted_at"],
                    retraction_reason=row["retraction_reason"],
                )
                gate._samples[sample.dedup_key] = sample

            gate._baselines.clear()
            for row in baseline_rows:
                gate._baselines.append(
                    CalibrationBaseline(
                        baseline_version=int(row["baseline_version"]),
                        config_hash=str(row["config_hash"]),
                        mean_value=float(row["mean_value"]),
                        population_variance=float(row["population_variance"]),
                        sample_variance=float(row["sample_variance"]),
                        stable_std=float(row["stable_std"]),
                        sample_count=int(row["sample_count"]),
                        status=str(row["status"]),
                        is_legacy=bool(row["is_legacy"]),
                        source_sample_ids=tuple(
                            json.loads(str(row["source_sample_ids"]))
                        ),
                        created_at=str(row["created_at"]),
                        taint_reasons=tuple(json.loads(str(row["taint_reasons"]))),
                    )
                )

            gate._verdicts.clear()
            for row in verdict_rows:
                payload = json.loads(str(row["verdict_json"]))
                gate._verdicts[str(row["evaluation_id"])] = self._verdict_from_dict(payload)

        return len(sample_rows)

    def persist_sample(self, sample: RawTelemetrySample) -> None:
        """Upsert a single sample (ingestion or retraction status change)."""
        with self.storage.begin_immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO calib_release_samples (
                    batch_id, sample_id, value, instrument_tag, received_at,
                    status, retracted_at, retraction_reason
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(batch_id, sample_id) DO UPDATE SET
                    value = excluded.value,
                    instrument_tag = excluded.instrument_tag,
                    received_at = excluded.received_at,
                    status = excluded.status,
                    retracted_at = excluded.retracted_at,
                    retraction_reason = excluded.retraction_reason;
                """,
                (
                    sample.batch_id,
                    sample.sample_id,
                    sample.value,
                    sample.instrument_tag,
                    sample.received_at,
                    sample.status,
                    sample.retracted_at,
                    sample.retraction_reason,
                ),
            )

    def replace_baselines(self, baselines: list[CalibrationBaseline]) -> None:
        """Snapshot the full baseline list after promotion, supersede, or taint."""
        with self.storage.begin_immediate_tx() as conn:
            conn.execute("DELETE FROM calib_release_baselines;")
            for baseline in baselines:
                conn.execute(
                    """
                    INSERT INTO calib_release_baselines (
                        baseline_version, config_hash, mean_value, population_variance,
                        sample_variance, stable_std, sample_count, status, is_legacy,
                        source_sample_ids, created_at, taint_reasons
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        baseline.baseline_version,
                        baseline.config_hash,
                        baseline.mean_value,
                        baseline.population_variance,
                        baseline.sample_variance,
                        baseline.stable_std,
                        baseline.sample_count,
                        baseline.status,
                        1 if baseline.is_legacy else 0,
                        json.dumps(list(baseline.source_sample_ids), ensure_ascii=False),
                        baseline.created_at,
                        json.dumps(list(baseline.taint_reasons), ensure_ascii=False),
                    ),
                )

    def persist_verdict(self, verdict: ReleaseVerdict) -> None:
        with self.storage.begin_immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO calib_release_verdicts (evaluation_id, verdict_json)
                VALUES (?, ?)
                ON CONFLICT(evaluation_id) DO UPDATE SET
                    verdict_json = excluded.verdict_json;
                """,
                (verdict.evaluation_id, json.dumps(verdict.to_dict(), ensure_ascii=False)),
            )

    def snapshot_gate(self, gate: CalibrationReleaseGate) -> dict[str, int]:
        """Persist every mutable gate collection; primarily for tests/checkpoints."""
        with gate._lock:  # noqa: SLF001
            samples = list(gate._samples.values())
            baselines = list(gate._baselines)
            verdicts = list(gate._verdicts.values())
        with self.storage.begin_immediate_tx() as conn:
            conn.execute("DELETE FROM calib_release_samples;")
            conn.execute("DELETE FROM calib_release_baselines;")
            conn.execute("DELETE FROM calib_release_verdicts;")
        for sample in samples:
            self.persist_sample(sample)
        self.replace_baselines(baselines)
        for verdict in verdicts:
            self.persist_verdict(verdict)
        return {
            "samples": len(samples),
            "baselines": len(baselines),
            "verdicts": len(verdicts),
        }

    # ------------------------------------------------------------- rebuilding
    def _verdict_from_dict(self, payload: dict[str, Any]) -> ReleaseVerdict:
        evidence_payload = payload["evidence"]
        active_baseline_payload = evidence_payload.get("active_baseline")
        active_baseline = (
            self._baseline_from_dict(active_baseline_payload)
            if active_baseline_payload
            else None
        )
        from lab_calib_ab.calib_release_gate.contracts import CalibrationEvidence

        evidence = CalibrationEvidence(
            config_hash=str(evidence_payload["config_hash"]),
            active_baseline_version=evidence_payload.get("active_baseline_version"),
            active_baseline=active_baseline,
            confirmed_sample_count=int(evidence_payload["confirmed_sample_count"]),
            retracted_sample_count=int(evidence_payload["retracted_sample_count"]),
            unconfirmed_sample_count=int(evidence_payload["unconfirmed_sample_count"]),
            unconfirmed_sample_ids=tuple(evidence_payload["unconfirmed_sample_ids"]),
            confirmed_sample_ids=tuple(evidence_payload["confirmed_sample_ids"]),
            retracted_sample_ids=tuple(evidence_payload["retracted_sample_ids"]),
            baseline_versions=tuple(
                self._baseline_from_dict(item)
                for item in evidence_payload.get("baseline_versions", [])
            ),
        )
        return ReleaseVerdict(
            verdict_id=str(payload["verdict_id"]),
            evaluation_id=str(payload["evaluation_id"]),
            admissibility=str(payload["admissibility"]),
            releasable=bool(payload["releasable"]),
            baseline_version=payload.get("baseline_version"),
            config_hash=str(payload["config_hash"]),
            baseline_status=payload.get("baseline_status"),
            is_legacy_basis=bool(payload["is_legacy_basis"]),
            observed_value=float(payload["observed_value"]),
            z_score=payload.get("z_score"),
            tolerance_sigma=payload.get("tolerance_sigma"),
            evidence=evidence,
            reason_codes=tuple(payload.get("reason_codes", [])),
            revoked=bool(payload.get("revoked", False)),
            revocation_reasons=tuple(payload.get("revocation_reasons", [])),
            created_at=str(payload.get("created_at", "")),
        )

    @staticmethod
    def _baseline_from_dict(payload: dict[str, Any]) -> CalibrationBaseline:
        return CalibrationBaseline(
            baseline_version=int(payload["baseline_version"]),
            config_hash=str(payload["config_hash"]),
            mean_value=float(payload["mean_value"]),
            population_variance=float(payload["population_variance"]),
            sample_variance=float(payload["sample_variance"]),
            stable_std=float(payload["stable_std"]),
            sample_count=int(payload["sample_count"]),
            status=str(payload["status"]),
            is_legacy=bool(payload["is_legacy"]),
            source_sample_ids=tuple(payload["source_sample_ids"]),
            created_at=str(payload["created_at"]),
            taint_reasons=tuple(payload.get("taint_reasons", [])),
        )
