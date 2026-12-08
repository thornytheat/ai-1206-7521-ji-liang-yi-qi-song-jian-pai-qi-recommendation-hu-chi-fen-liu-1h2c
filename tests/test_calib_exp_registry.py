"""Unit tests for calib_exp_registry WAL optimistic locking, blocker fallback, and cache invalidation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lab_calib_ab.calib_exp_registry import (
    CalibrationExperimentRegistry,
    ExperimentRecord,
    TransitionRequest,
)
from lab_calib_ab.calib_wal_db import LabWalStorage, VersionConflictError
from lab_calib_ab.cert_mutex_matrix import CertMutexMatrixArbitrator, DomainCandidate
from lab_calib_ab.metro_ab_ledger import MetrologyAbLedger
from lab_calib_ab.retest_breaker_gate import BreakerSignalInput, RetestBreakerGate


def _sample_record(exp_code: str = "EXP_TEST_01") -> ExperimentRecord:
    return ExperimentRecord(
        exp_code=exp_code,
        layer_id="layer_slot_ranker",
        mutex_domain="domain_core",
        priority_rank=10,
        traffic_weight=0.5,
        treatment_arm="ranker_v2",
        start_utc="2026-01-01T00:00:00Z",
        end_utc="2027-01-01T00:00:00Z",
        bucket_low=0,
        bucket_high=5000,
        status="ACTIVE",
        version=1,
        updated_at="2026-12-06T00:00:00Z",
    )


class TestCalibExpRegistry(unittest.TestCase):
    def test_stale_expected_version_rejected_and_blocker_path_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reg_blocker_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            blocker = tmp_path / "blocker_regular_file"
            blocker.write_text("file blocking directory creation", encoding="utf-8")

            storage = LabWalStorage(blocker / "nested.sqlite")
            health = storage.health_snapshot()
            self.assertTrue(health.degraded)
            self.assertIn("regular file", health.degrade_reason)
            self.assertTrue(health.schema_ready)
            self.assertEqual(health.journal_mode, "wal")

            registry = CalibrationExperimentRegistry(storage=storage)
            registry.register_experiment(_sample_record("EXP_LOCK_01"))

            receipt = registry.apply_transition(
                TransitionRequest(exp_code="EXP_LOCK_01", action="PAUSE", expected_version=1)
            )
            self.assertEqual(receipt.new_version, 2)
            self.assertEqual(receipt.new_status, "PAUSED")

            with self.assertRaises(VersionConflictError):
                registry.apply_transition(
                    TransitionRequest(exp_code="EXP_LOCK_01", action="ROLLOUT", expected_version=1)
                )

    def test_transition_updates_config_hash_and_invalidates_three_caches(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reg_cache_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "reg.sqlite3")
            arb = CertMutexMatrixArbitrator()
            gate = RetestBreakerGate()
            ledger = MetrologyAbLedger(storage=storage)
            registry = CalibrationExperimentRegistry(
                storage=storage,
                mutex_arbitrator=arb,
                breaker_gate=gate,
                ledger=ledger,
            )
            registry.register_experiment(_sample_record("EXP_CACHE_01"))
            initial_hash = registry.snapshot().config_hash

            # Warm all 3 downstream caches
            cand = [DomainCandidate("EXP_CACHE_01", "layer_slot_ranker", "domain_core", 10, 0.5, "ranker_v2")]
            self.assertFalse(arb.arbitrate(cand, config_hash=initial_hash).cache_hit)
            self.assertTrue(arb.arbitrate(cand, config_hash=initial_hash).cache_hit)

            sig = BreakerSignalInput("EXP_CACHE_01", "ranker_v2", 0.03, (3.4, 0.1, -1.0), (0.1, 0.2))
            self.assertFalse(gate.evaluate(sig, config_hash=initial_hash).cache_hit)
            self.assertTrue(gate.evaluate(sig, config_hash=initial_hash).cache_hit)

            self.assertFalse(ledger.summarize(config_hash=initial_hash).cache_hit)
            self.assertTrue(ledger.summarize(config_hash=initial_hash).cache_hit)

            self.assertEqual(arb.cache_size, 1)
            self.assertEqual(gate.cache_size, 1)
            self.assertEqual(ledger.cache_size, 1)

            receipt = registry.apply_transition(
                TransitionRequest(exp_code="EXP_CACHE_01", action="TRIP", expected_version=1)
            )
            self.assertNotEqual(receipt.new_config_hash, initial_hash)
            self.assertEqual(receipt.invalidated_modules["cert_mutex_matrix"], 1)
            self.assertEqual(receipt.invalidated_modules["retest_breaker_gate"], 1)
            self.assertEqual(receipt.invalidated_modules["metro_ab_ledger"], 1)

            self.assertEqual(arb.cache_size, 0)
            self.assertEqual(gate.cache_size, 0)
            self.assertEqual(ledger.cache_size, 0)
            self.assertFalse(arb.arbitrate(cand).cache_hit)
            self.assertFalse(gate.evaluate(sig).cache_hit)
            self.assertFalse(ledger.summarize().cache_hit)

    def test_trip_transition_zeroes_traffic_bucket_range(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reg_trip_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "trip.sqlite3")
            registry = CalibrationExperimentRegistry(storage=storage)
            registry.register_experiment(_sample_record("EXP_TRIP_01"))

            receipt = registry.apply_transition(
                TransitionRequest(exp_code="EXP_TRIP_01", action="TRIP", expected_version=1)
            )
            self.assertEqual(receipt.new_status, "TRIPPED")
            snap = registry.snapshot()
            rec = snap.experiments[0]
            self.assertEqual(rec.bucket_high, rec.bucket_low)

    def test_rollback_and_pause_transitions_increment_version(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reg_rb_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "rb.sqlite3")
            registry = CalibrationExperimentRegistry(storage=storage)
            registry.register_experiment(_sample_record("EXP_RB_01"))

            r1 = registry.apply_transition(
                TransitionRequest(exp_code="EXP_RB_01", action="PAUSE", expected_version=1, new_traffic_weight=0.25)
            )
            self.assertEqual(r1.new_version, 2)
            r2 = registry.apply_transition(
                TransitionRequest(exp_code="EXP_RB_01", action="ROLLBACK", expected_version=2)
            )
            self.assertEqual(r2.new_version, 3)
            self.assertEqual(r2.new_status, "ROLLED_BACK")

    def test_missing_experiment_raises_key_error(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reg_miss_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "miss.sqlite3")
            registry = CalibrationExperimentRegistry(storage=storage)
            with self.assertRaises(KeyError):
                registry.apply_transition(
                    TransitionRequest(exp_code="NO_SUCH_EXP", action="ROLLOUT", expected_version=1)
                )

    def test_wal_journal_mode_enabled_and_seeded(self) -> None:
        with tempfile.TemporaryDirectory(prefix="reg_wal_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "wal.sqlite3")
            seed_path = Path(__file__).resolve().parents[1] / "configs" / "metro_layers_seed.json"
            inserted = storage.seed_from_file(seed_path)
            self.assertEqual(inserted, 3)
            self.assertEqual(storage.health_snapshot().journal_mode, "wal")
            registry = CalibrationExperimentRegistry(storage=storage)
            self.assertEqual(len(registry.snapshot().experiments), 3)


if __name__ == "__main__":
    unittest.main()
