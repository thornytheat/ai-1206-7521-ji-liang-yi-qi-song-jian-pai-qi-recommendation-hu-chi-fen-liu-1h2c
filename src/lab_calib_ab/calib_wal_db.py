"""SQLite WAL storage substrate with blocker-path fallback and BEGIN IMMEDIATE locking."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class VersionConflictError(RuntimeError):
    """Raised when an optimistic version check fails inside BEGIN IMMEDIATE."""


@dataclass(frozen=True, slots=True)
class StorageHealthSnapshot:
    """Operational telemetry describing the active SQLite WAL storage target."""

    requested_path: str
    active_path: str
    degraded: bool
    degrade_reason: str
    journal_mode: str
    schema_ready: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_path": self.requested_path,
            "active_path": self.active_path,
            "degraded": self.degraded,
            "degrade_reason": self.degrade_reason,
            "journal_mode": self.journal_mode,
            "schema_ready": self.schema_ready,
        }


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _compute_seed_config_hash(experiments: list[dict[str, Any]]) -> str:
    canonical = json.dumps(
        sorted(experiments, key=lambda item: str(item.get("exp_code", ""))),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


class LabWalStorage:
    """Thread-safe SQLite WAL manager supporting atomic transactions and graceful path fallback."""

    _SCHEMA_DDL = """
    CREATE TABLE IF NOT EXISTS calib_experiments (
        exp_code TEXT PRIMARY KEY,
        layer_id TEXT NOT NULL,
        mutex_domain TEXT NOT NULL,
        priority_rank INTEGER NOT NULL,
        traffic_weight REAL NOT NULL,
        treatment_arm TEXT NOT NULL,
        start_utc TEXT NOT NULL,
        end_utc TEXT NOT NULL,
        bucket_low INTEGER NOT NULL,
        bucket_high INTEGER NOT NULL,
        status TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS calib_registry_meta (
        meta_key TEXT PRIMARY KEY,
        meta_val TEXT NOT NULL,
        version INTEGER NOT NULL DEFAULT 1,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS calib_audit_chain (
        seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_type TEXT NOT NULL,
        order_id TEXT NOT NULL,
        exp_code TEXT NOT NULL,
        assigned_arm TEXT NOT NULL,
        config_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        prev_digest TEXT NOT NULL,
        entry_digest TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS calib_breaker_events (
        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
        exp_code TEXT NOT NULL,
        retest_rate REAL NOT NULL,
        free_energy REAL NOT NULL,
        z_norm REAL NOT NULL,
        tripped INTEGER NOT NULL,
        reason_text TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS calib_release_samples (
        batch_id TEXT NOT NULL,
        sample_id TEXT NOT NULL,
        value REAL NOT NULL,
        instrument_tag TEXT NOT NULL,
        received_at TEXT NOT NULL,
        status TEXT NOT NULL,
        retracted_at TEXT,
        retraction_reason TEXT,
        PRIMARY KEY (batch_id, sample_id)
    );

    CREATE TABLE IF NOT EXISTS calib_release_baselines (
        baseline_version INTEGER PRIMARY KEY,
        config_hash TEXT NOT NULL,
        mean_value REAL NOT NULL,
        population_variance REAL NOT NULL,
        sample_variance REAL NOT NULL,
        stable_std REAL NOT NULL,
        sample_count INTEGER NOT NULL,
        status TEXT NOT NULL,
        is_legacy INTEGER NOT NULL,
        source_sample_ids TEXT NOT NULL,
        created_at TEXT NOT NULL,
        taint_reasons TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS calib_release_verdicts (
        evaluation_id TEXT PRIMARY KEY,
        verdict_json TEXT NOT NULL
    );
    """

    def __init__(self, db_path: str | Path | None = None) -> None:
        raw_target = db_path or os.environ.get("LAB_CALIB_DB_PATH") or "/tmp/lab_calib_ab.sqlite3"
        self.requested_path = Path(raw_target)
        self._lock = threading.RLock()
        self.degraded = False
        self.degrade_reason = ""
        self.active_path = self._prepare_target_path(self.requested_path)
        self.journal_mode = "unknown"
        self.schema_ready = False
        self._bootstrap_database()

    def _has_file_blocker(self, target: Path) -> str | None:
        probe = target
        while probe != probe.parent:
            if probe.exists() and probe.is_file() and probe != target:
                return f"ancestor path is a regular file: {probe}"
            probe = probe.parent
        if target.exists() and target.is_dir():
            return f"target path is a directory: {target}"
        return None

    def _fallback_sqlite_path(self, reason: str) -> Path:
        digest = hashlib.sha256(str(self.requested_path).encode("utf-8")).hexdigest()[:10]
        fallback_dir = Path(tempfile.gettempdir()) / "lab_calib_ab_fallback"
        fallback_dir.mkdir(parents=True, exist_ok=True)
        self.degraded = True
        self.degrade_reason = reason
        return fallback_dir / f"fallback_{digest}.sqlite3"

    def _prepare_target_path(self, target: Path) -> Path:
        blocker = self._has_file_blocker(target)
        if blocker is not None:
            return self._fallback_sqlite_path(blocker)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            probe_conn = sqlite3.connect(str(target), timeout=5.0, isolation_level=None)
            probe_conn.execute("PRAGMA journal_mode=WAL;")
            probe_conn.close()
            return target
        except (OSError, sqlite3.Error) as exc:
            return self._fallback_sqlite_path(f"unwritable sqlite target ({type(exc).__name__}: {exc})")

    def open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.active_path),
            timeout=5.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        mode_row = conn.execute("PRAGMA journal_mode=WAL;").fetchone()
        if mode_row is not None:
            self.journal_mode = str(mode_row[0]).lower()
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _bootstrap_database(self) -> None:
        with self._lock:
            try:
                conn = self.open_connection()
                try:
                    conn.executescript(self._SCHEMA_DDL)
                    self.schema_ready = True
                finally:
                    conn.close()
            except (OSError, sqlite3.Error) as exc:
                self.active_path = self._fallback_sqlite_path(f"bootstrap failure ({exc})")
                conn = self.open_connection()
                try:
                    conn.executescript(self._SCHEMA_DDL)
                    self.schema_ready = True
                finally:
                    conn.close()

    @contextmanager
    def begin_immediate_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self.open_connection()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    @contextmanager
    def read_session(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self.open_connection()
            try:
                yield conn
            finally:
                conn.close()

    def seed_from_file(self, seed_path: str | Path) -> int:
        raw = json.loads(Path(seed_path).read_text(encoding="utf-8"))
        experiments = list(raw.get("experiments") or [])
        now_str = _utc_now_iso()
        inserted = 0
        with self.begin_immediate_tx() as conn:
            existing = conn.execute("SELECT COUNT(*) FROM calib_experiments;").fetchone()[0]
            if existing == 0:
                for exp in experiments:
                    low_bps, high_bps = exp.get("bucket_range", [0, 5000])
                    conn.execute(
                        """
                        INSERT INTO calib_experiments (
                            exp_code, layer_id, mutex_domain, priority_rank,
                            traffic_weight, treatment_arm, start_utc, end_utc,
                            bucket_low, bucket_high, status, version, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            str(exp["exp_code"]),
                            str(exp["layer_id"]),
                            str(exp["mutex_domain"]),
                            int(exp["priority_rank"]),
                            float(exp["traffic_weight"]),
                            str(exp["treatment_arm"]),
                            str(exp["start_utc"]),
                            str(exp["end_utc"]),
                            int(low_bps),
                            int(high_bps),
                            str(exp.get("status", "ACTIVE")),
                            int(exp.get("version", 1)),
                            now_str,
                        ),
                    )
                    inserted += 1
            meta_row = conn.execute(
                "SELECT meta_val FROM calib_registry_meta WHERE meta_key = 'config_hash';"
            ).fetchone()
            if meta_row is None:
                rows = [dict(r) for r in conn.execute("SELECT * FROM calib_experiments ORDER BY exp_code;").fetchall()]
                cfg_hash = _compute_seed_config_hash(rows)
                conn.execute(
                    """
                    INSERT INTO calib_registry_meta (meta_key, meta_val, version, updated_at)
                    VALUES ('config_hash', ?, 1, ?);
                    """,
                    (cfg_hash, now_str),
                )
        return inserted

    def health_snapshot(self) -> StorageHealthSnapshot:
        return StorageHealthSnapshot(
            requested_path=str(self.requested_path),
            active_path=str(self.active_path),
            degraded=self.degraded,
            degrade_reason=self.degrade_reason,
            journal_mode=self.journal_mode,
            schema_ready=self.schema_ready,
        )
