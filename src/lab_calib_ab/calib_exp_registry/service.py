"""SQLite WAL BEGIN IMMEDIATE experiment registry with downstream cache invalidation."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from lab_calib_ab.calib_exp_registry.contracts import (
    ALLOWED_TRANSITION_ACTIONS,
    ExperimentRecord,
    RegistrySnapshot,
    TransitionReceipt,
    TransitionRequest,
)
from lab_calib_ab.calib_wal_db import LabWalStorage, VersionConflictError
from lab_calib_ab.cert_mutex_matrix.service import CertMutexMatrixArbitrator
from lab_calib_ab.metro_ab_ledger.service import MetrologyAbLedger
from lab_calib_ab.retest_breaker_gate.service import RetestBreakerGate


def _utc_iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _hash_registry_rows(rows: list[dict[str, Any]], meta_version: int) -> str:
    canonical = json.dumps(
        {
            "meta_version": meta_version,
            "experiments": sorted(rows, key=lambda r: str(r["exp_code"])),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


class CalibrationExperimentRegistry:
    """Manages experiment lifecycle under WAL BEGIN IMMEDIATE and broadcasts config_hash updates."""

    def __init__(
        self,
        storage: LabWalStorage,
        mutex_arbitrator: CertMutexMatrixArbitrator | None = None,
        breaker_gate: RetestBreakerGate | None = None,
        ledger: MetrologyAbLedger | None = None,
        release_gate: Any = None,
    ) -> None:
        self.storage = storage
        self.mutex_arbitrator = mutex_arbitrator
        self.breaker_gate = breaker_gate
        self.ledger = ledger
        self.release_gate = release_gate

    def _row_to_record(self, row: Any) -> ExperimentRecord:
        return ExperimentRecord(
            exp_code=str(row["exp_code"]),
            layer_id=str(row["layer_id"]),
            mutex_domain=str(row["mutex_domain"]),
            priority_rank=int(row["priority_rank"]),
            traffic_weight=float(row["traffic_weight"]),
            treatment_arm=str(row["treatment_arm"]),
            start_utc=str(row["start_utc"]),
            end_utc=str(row["end_utc"]),
            bucket_low=int(row["bucket_low"]),
            bucket_high=int(row["bucket_high"]),
            status=str(row["status"]),
            version=int(row["version"]),
            updated_at=str(row["updated_at"]),
        )

    def register_experiment(self, spec: ExperimentRecord) -> ExperimentRecord:
        now_str = _utc_iso_now()
        with self.storage.begin_immediate_tx() as conn:
            conn.execute(
                """
                INSERT INTO calib_experiments (
                    exp_code, layer_id, mutex_domain, priority_rank,
                    traffic_weight, treatment_arm, start_utc, end_utc,
                    bucket_low, bucket_high, status, version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(exp_code) DO UPDATE SET
                    layer_id = excluded.layer_id,
                    mutex_domain = excluded.mutex_domain,
                    priority_rank = excluded.priority_rank,
                    traffic_weight = excluded.traffic_weight,
                    treatment_arm = excluded.treatment_arm,
                    start_utc = excluded.start_utc,
                    end_utc = excluded.end_utc,
                    bucket_low = excluded.bucket_low,
                    bucket_high = excluded.bucket_high,
                    status = excluded.status,
                    version = calib_experiments.version + 1,
                    updated_at = excluded.updated_at;
                """,
                (
                    spec.exp_code,
                    spec.layer_id,
                    spec.mutex_domain,
                    spec.priority_rank,
                    spec.traffic_weight,
                    spec.treatment_arm,
                    spec.start_utc,
                    spec.end_utc,
                    spec.bucket_low,
                    spec.bucket_high,
                    spec.status,
                    spec.version,
                    now_str,
                ),
            )
            meta = conn.execute(
                "SELECT meta_val, version FROM calib_registry_meta WHERE meta_key = 'config_hash';"
            ).fetchone()
            next_meta_ver = (int(meta["version"]) + 1) if meta is not None else 1
            rows = [dict(r) for r in conn.execute("SELECT * FROM calib_experiments ORDER BY exp_code;").fetchall()]
            new_hash = _hash_registry_rows(rows, next_meta_ver)
            conn.execute(
                """
                INSERT INTO calib_registry_meta (meta_key, meta_val, version, updated_at)
                VALUES ('config_hash', ?, ?, ?)
                ON CONFLICT(meta_key) DO UPDATE SET
                    meta_val = excluded.meta_val,
                    version = excluded.version,
                    updated_at = excluded.updated_at;
                """,
                (new_hash, next_meta_ver, now_str),
            )
            row = conn.execute(
                "SELECT * FROM calib_experiments WHERE exp_code = ?;",
                (spec.exp_code,),
            ).fetchone()
        self._invalidate_downstream_caches(new_hash)
        return self._row_to_record(row)

    def snapshot(self) -> RegistrySnapshot:
        with self.storage.read_session() as conn:
            meta = conn.execute(
                "SELECT meta_val, version FROM calib_registry_meta WHERE meta_key = 'config_hash';"
            ).fetchone()
            cfg_hash = str(meta["meta_val"]) if meta is not None else "bootstrap-v1"
            meta_ver = int(meta["version"]) if meta is not None else 0
            rows = conn.execute("SELECT * FROM calib_experiments ORDER BY exp_code ASC;").fetchall()
        records = tuple(self._row_to_record(r) for r in rows)
        return RegistrySnapshot(
            config_hash=cfg_hash,
            meta_version=meta_ver,
            experiments=records,
        )

    def _invalidate_downstream_caches(self, new_config_hash: str) -> dict[str, int]:
        evicted: dict[str, int] = {}
        if self.mutex_arbitrator is not None:
            evicted["cert_mutex_matrix"] = self.mutex_arbitrator.invalidate_cache(new_config_hash)
        if self.breaker_gate is not None:
            evicted["retest_breaker_gate"] = self.breaker_gate.invalidate_cache(new_config_hash)
        if self.ledger is not None:
            evicted["metro_ab_ledger"] = self.ledger.invalidate_cache(new_config_hash)
        if self.release_gate is not None:
            evicted["calib_release_gate"] = self.release_gate.invalidate_cache(new_config_hash)
        return evicted

    def apply_transition(self, req: TransitionRequest) -> TransitionReceipt:
        """Apply ROLLOUT/TRIP/ROLLBACK/PAUSE under BEGIN IMMEDIATE optimistic version locking."""
        target_status = ALLOWED_TRANSITION_ACTIONS[req.action]
        now_str = _utc_iso_now()
        with self.storage.begin_immediate_tx() as conn:
            current = conn.execute(
                "SELECT * FROM calib_experiments WHERE exp_code = ?;",
                (req.exp_code,),
            ).fetchone()
            if current is None:
                raise KeyError(f"experiment not found: {req.exp_code}")
            curr_ver = int(current["version"])
            if curr_ver != req.expected_version:
                raise VersionConflictError(
                    f"stale expected_version for {req.exp_code}: expected {req.expected_version}, actual {curr_ver}"
                )
            prev_status = str(current["status"])
            new_ver = curr_ver + 1
            new_weight = float(req.new_traffic_weight) if req.new_traffic_weight is not None else float(current["traffic_weight"])
            new_bucket_high = int(round(new_weight * 10000))
            if target_status == "TRIPPED":
                new_bucket_high = int(current["bucket_low"])

            conn.execute(
                """
                UPDATE calib_experiments
                SET status = ?, traffic_weight = ?, bucket_high = ?, version = ?, updated_at = ?
                WHERE exp_code = ? AND version = ?;
                """,
                (
                    target_status,
                    new_weight,
                    new_bucket_high,
                    new_ver,
                    now_str,
                    req.exp_code,
                    req.expected_version,
                ),
            )
            meta = conn.execute(
                "SELECT meta_val, version FROM calib_registry_meta WHERE meta_key = 'config_hash';"
            ).fetchone()
            prev_hash = str(meta["meta_val"]) if meta is not None else "bootstrap-v1"
            next_meta_ver = (int(meta["version"]) + 1) if meta is not None else 1
            all_rows = [dict(r) for r in conn.execute("SELECT * FROM calib_experiments ORDER BY exp_code;").fetchall()]
            new_hash = _hash_registry_rows(all_rows, next_meta_ver)
            conn.execute(
                """
                INSERT INTO calib_registry_meta (meta_key, meta_val, version, updated_at)
                VALUES ('config_hash', ?, ?, ?)
                ON CONFLICT(meta_key) DO UPDATE SET
                    meta_val = excluded.meta_val,
                    version = excluded.version,
                    updated_at = excluded.updated_at;
                """,
                (new_hash, next_meta_ver, now_str),
            )

        evicted = self._invalidate_downstream_caches(new_hash)
        return TransitionReceipt(
            exp_code=req.exp_code,
            previous_status=prev_status,
            new_status=target_status,
            previous_version=req.expected_version,
            new_version=new_ver,
            previous_config_hash=prev_hash,
            new_config_hash=new_hash,
            invalidated_modules=evicted,
        )
