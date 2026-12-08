"""Unit tests for calib_release_gate: raw-telemetry evidence and release verdicts.

Covers the five release-gate invariants:

1. same-batch断线重试幂等去重，不重复计入基准；
2. 校准样本不足时旧基准可放行但必须显式标注，且检出新偏移即拦截；
3. 晚到错样本撤回污染基准并撤回依赖它的旧判定；
4. 校准换版与评估并发时，判定与台账只引用同一 (baseline_version, config_hash)；
5. 每条判定内嵌完整校准证据。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from lab_calib_ab.calib_release_gate import (
    BaselinePromotionError,
    CalibReleasePolicy,
    CalibrationReleaseGate,
    RawTelemetryIngest,
    ReleaseEvaluationInput,
    ReleaseGateError,
    RetractionError,
    VERDICT_HOLD,
    VERDICT_REJECTED,
    VERDICT_RELEASABLE,
)
from lab_calib_ab.calib_wal_db import LabWalStorage
from lab_calib_ab.metro_ab_ledger import MetrologyAbLedger


def _ingest(
    gate: CalibrationReleaseGate,
    sample_id: str,
    value: float,
    batch_id: str = "BATCH-1",
    received_at: str = "2026-12-08T00:00:00Z",
) -> object:
    return gate.ingest_telemetry(
        RawTelemetryIngest(
            sample_id=sample_id,
            value=value,
            batch_id=batch_id,
            instrument_tag="INS-TEST",
            received_at=received_at,
        )
    )


class TestTelemetryIdempotency(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = CalibrationReleaseGate(
            policy=CalibReleasePolicy(min_calibration_samples=4),
            initial_config_hash="cfg-v1",
        )

    def test_same_batch_retry_is_deduplicated_and_counted_once(self) -> None:
        first = _ingest(self.gate, "s1", 1.0, batch_id="B1")
        self.assertTrue(first.accepted)
        self.assertFalse(first.duplicate)

        retry = _ingest(self.gate, "s1", 1.0, batch_id="B1")
        self.assertFalse(retry.accepted)
        self.assertTrue(retry.duplicate)
        self.assertEqual(retry.status, "CONFIRMED")
        self.assertEqual(self.gate.sample_count, 1)

    def test_same_sample_id_in_different_batches_are_distinct(self) -> None:
        _ingest(self.gate, "s1", 1.0, batch_id="B1")
        other = _ingest(self.gate, "s1", 2.0, batch_id="B2")
        self.assertTrue(other.accepted)
        self.assertFalse(other.duplicate)
        self.assertEqual(self.gate.sample_count, 2)

    def test_rejected_non_finite_and_missing_identity(self) -> None:
        with self.assertRaises(ReleaseGateError):
            RawTelemetryIngest.from_payload(
                {"sample_id": "s", "batch_id": "b", "value": float("nan"), "received_at": "t"}
            )
        with self.assertRaises(ReleaseGateError):
            RawTelemetryIngest.from_payload(
                {"sample_id": "", "batch_id": "b", "value": 1.0, "received_at": "t"}
            )


class TestLegacyFallbackAndShift(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = CalibrationReleaseGate(
            policy=CalibReleasePolicy(
                min_calibration_samples=4,
                tolerance_sigma=3.0,
                shift_suspicion_sigma=2.0,
            ),
            initial_config_hash="cfg-v1",
        )
        self.gate.seed_legacy_baseline([100.0, 100.2, 99.8, 100.1])

    def test_insufficient_new_samples_uses_legacy_basis_when_in_band(self) -> None:
        for idx, value in enumerate([100.05, 100.1, 99.95]):
            _ingest(self.gate, f"s{idx}", value)
        verdict = self.gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="E1", observed_value=100.1)
        )
        self.assertEqual(verdict.admissibility, VERDICT_RELEASABLE)
        self.assertTrue(verdict.releasable)
        self.assertTrue(verdict.is_legacy_basis)
        self.assertEqual(verdict.baseline_version, 1)
        self.assertIn("LEGACY_BASELINE_FALLBACK", verdict.reason_codes)
        self.assertIn("INSUFFICIENT_CALIBRATION_SAMPLES", verdict.reason_codes)

    def test_legacy_basis_blocks_release_when_pending_shift_suspected(self) -> None:
        for idx, value in enumerate([100.05, 100.1, 99.95]):
            _ingest(self.gate, f"s{idx}", value)
        # A freshly shifted telemetry observation arrives before the new cohort is full.
        _ingest(self.gate, "shift-1", 105.0, batch_id="BATCH-SHIFT")
        verdict = self.gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="E2", observed_value=100.1)
        )
        self.assertEqual(verdict.admissibility, VERDICT_HOLD)
        self.assertFalse(verdict.releasable)
        self.assertIn("PENDING_SHIFT_SUSPECTED", verdict.reason_codes)

    def test_legacy_fallback_disabled_forces_hold(self) -> None:
        strict = CalibrationReleaseGate(
            policy=CalibReleasePolicy(min_calibration_samples=4, allow_legacy_fallback=False)
        )
        strict.seed_legacy_baseline([100.0, 100.0, 100.0, 100.0])
        verdict = strict.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="E", observed_value=100.0)
        )
        self.assertEqual(verdict.admissibility, VERDICT_HOLD)
        self.assertFalse(verdict.releasable)

    def test_tolerance_breach_rejects_even_on_legacy_fallback(self) -> None:
        flat = CalibrationReleaseGate(
            policy=CalibReleasePolicy(min_calibration_samples=2, tolerance_sigma=3.0)
        )
        flat.seed_legacy_baseline([100.0, 100.0, 100.0, 100.0])
        verdict = flat.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="E", observed_value=102.0)
        )
        self.assertEqual(verdict.admissibility, VERDICT_REJECTED)
        self.assertIn("TELEMETRY_TOLERANCE_BREACH", verdict.reason_codes)

    def test_no_basis_and_too_few_samples_holds_without_crash(self) -> None:
        empty = CalibrationReleaseGate(policy=CalibReleasePolicy(min_calibration_samples=4))
        _ingest(empty, "a", 1.0)
        verdict = empty.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="E", observed_value=1.0)
        )
        self.assertEqual(verdict.admissibility, VERDICT_HOLD)
        self.assertIsNone(verdict.baseline_version)
        self.assertIsNone(verdict.z_score)


class TestBaselinePromotionAndNewBasis(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = CalibrationReleaseGate(
            policy=CalibReleasePolicy(min_calibration_samples=4),
            initial_config_hash="cfg-v1",
        )

    def test_promotion_blocked_until_enough_confirmed_samples(self) -> None:
        for idx, value in enumerate([1.0, 2.0, 3.0]):
            _ingest(self.gate, f"s{idx}", value)
        receipt = self.gate.promote_baseline()
        self.assertFalse(receipt.promoted)
        self.assertIn("INSUFFICIENT_CALIBRATION_SAMPLES", receipt.reason_codes)
        self.assertEqual(self.gate.baseline_count, 0)

    def test_promotion_supersedes_legacy_and_nonlegacy_basis_releases(self) -> None:
        self.gate.seed_legacy_baseline([100.0, 100.2, 99.8, 100.1])
        for idx, value in enumerate([105.0, 105.2, 104.8, 105.1]):
            _ingest(self.gate, f"n{idx}", value)
        receipt = self.gate.promote_baseline()
        self.assertTrue(receipt.promoted)
        self.assertEqual(receipt.new_baseline.baseline_version, 2)
        self.assertFalse(receipt.new_baseline.is_legacy)
        self.assertEqual(receipt.previous_baseline.status, "ACTIVE")

        evidence = self.gate.evidence_snapshot()
        self.assertEqual(evidence.active_baseline_version, 2)
        legacy = next(b for b in evidence.baseline_versions if b.baseline_version == 1)
        self.assertEqual(legacy.status, "SUPERSEDED")

        verdict = self.gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="E3", observed_value=105.0)
        )
        self.assertEqual(verdict.admissibility, VERDICT_RELEASABLE)
        self.assertFalse(verdict.is_legacy_basis)
        self.assertEqual(verdict.baseline_version, 2)

    def test_seed_legacy_rejected_when_active_basis_exists(self) -> None:
        self.gate.seed_legacy_baseline([1.0, 2.0])
        with self.assertRaises(BaselinePromotionError):
            self.gate.seed_legacy_baseline([3.0, 4.0])


class TestRetraction(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = CalibrationReleaseGate(
            policy=CalibReleasePolicy(min_calibration_samples=3),
            initial_config_hash="cfg-v1",
        )

    def _promote_with_verdict(self) -> str:
        for idx, value in enumerate([10.0, 10.1, 9.9]):
            _ingest(self.gate, f"c{idx}", value, batch_id="CAL")
        self.gate.promote_baseline()
        verdict = self.gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="EV-1", observed_value=10.0)
        )
        self.assertTrue(verdict.releasable)
        return verdict.verdict_id

    def test_late_retraction_taints_baseline_and_revokes_verdict(self) -> None:
        self._promote_with_verdict()
        receipt = self.gate.retract_sample("c1", reason="wrong_sample")
        self.assertTrue(receipt.retracted)
        self.assertIn(1, receipt.tainted_baseline_versions)
        self.assertIn("EV-1", receipt.revoked_verdict_ids)

        verdict = self.gate.get_verdict("EV-1")
        self.assertTrue(verdict.revoked)
        self.assertFalse(verdict.releasable)
        self.assertIn("SOURCE_SAMPLE_RETRACTED", verdict.revocation_reasons)
        self.assertIn("CALIBRATION_BASELINE_TAINTED", verdict.revocation_reasons)

        evidence = self.gate.evidence_snapshot()
        self.assertEqual(evidence.active_baseline.status, "TAINTED")
        self.assertEqual(evidence.retracted_sample_count, 1)

    def test_subsequent_evaluation_rejects_tainted_basis(self) -> None:
        self._promote_with_verdict()
        self.gate.retract_sample("c0")
        verdict = self.gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="EV-2", observed_value=10.0)
        )
        self.assertEqual(verdict.admissibility, VERDICT_REJECTED)
        self.assertIn("CALIBRATION_BASELINE_TAINTED", verdict.reason_codes)

    def test_retraction_of_unknown_sample_raises_and_is_idempotent(self) -> None:
        with self.assertRaises(RetractionError):
            self.gate.retract_sample("ghost")
        self._promote_with_verdict()
        first = self.gate.retract_sample("c0")
        self.assertTrue(first.retracted)
        second = self.gate.retract_sample("c0")
        self.assertFalse(second.retracted)

    def test_superseded_verdict_can_no_longer_back_new_release(self) -> None:
        self.gate.seed_legacy_baseline([10.0, 10.0, 10.0])
        legacy_verdict = self.gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="OLD-EV", observed_value=10.0)
        )
        self.assertTrue(legacy_verdict.releasable)
        for idx, value in enumerate([11.0, 11.1, 10.9]):
            _ingest(self.gate, f"n{idx}", value, batch_id="NEW")
        self.gate.promote_baseline()
        rechecked = self.gate.check_releasable("OLD-EV")
        self.assertFalse(rechecked.releasable)
        self.assertTrue(rechecked.revoked)
        self.assertIn("BASELINE_VERSION_SUPERSEDED", rechecked.revocation_reasons)

    def test_rebuild_clean_basis_after_taint_restores_release(self) -> None:
        self._promote_with_verdict()
        self.gate.retract_sample("c1")
        blocked = self.gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="EV-AFTER-TAINT", observed_value=10.0)
        )
        self.assertEqual(blocked.admissibility, VERDICT_REJECTED)

        # Re-calibrate from the remaining confirmed samples plus fresh ones.
        for idx, value in enumerate([10.05, 9.95]):
            _ingest(self.gate, f"fresh{idx}", value, batch_id="FRESH")
        receipt = self.gate.promote_baseline()
        self.assertTrue(receipt.promoted)
        self.assertEqual(receipt.new_baseline.status, "ACTIVE")
        self.assertFalse(receipt.new_baseline.tainted)

        restored = self.gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="EV-RESTORED", observed_value=10.0)
        )
        self.assertEqual(restored.admissibility, VERDICT_RELEASABLE)
        self.assertFalse(restored.is_legacy_basis)
        self.assertEqual(restored.baseline_version, receipt.new_baseline.baseline_version)


class TestLedgerSameBasisAndConcurrency(unittest.TestCase):
    def test_verdict_and_ledger_record_cite_same_basis(self) -> None:
        with tempfile.TemporaryDirectory(prefix="release_ledger_") as tmp_dir:
            storage = LabWalStorage(db_path=Path(tmp_dir) / "release.sqlite3")
            ledger = MetrologyAbLedger(storage=storage, initial_config_hash="cfg-v1")
            gate = CalibrationReleaseGate(
                policy=CalibReleasePolicy(min_calibration_samples=3),
                initial_config_hash="cfg-v1",
            )
            gate.seed_legacy_baseline([5.0, 5.1, 4.9])
            result = gate.submit_release_evaluation(
                request=ReleaseEvaluationInput(
                    evaluation_id="EV-L1", observed_value=5.05
                ),
                ledger=ledger,
                order_id="ORD-REL-1",
                exp_code="EXP_RELEASE",
            )
            verdict = result["verdict"]
            entry = result["ledger_entry"]
            self.assertEqual(
                (verdict["baseline_version"], verdict["config_hash"]),
                (entry["payload"]["baseline_version"], entry["config_hash"]),
            )
            self.assertEqual(entry["event_type"], "RELEASE_GRANT")
            audit = ledger.verify_chain()
            self.assertTrue(audit.intact)
            self.assertEqual(audit.record_count, 1)

    def test_concurrent_promotion_cannot_mix_versions_into_inflight_evaluation(self) -> None:
        gate = CalibrationReleaseGate(
            policy=CalibReleasePolicy(min_calibration_samples=3),
            initial_config_hash="cfg-v1",
        )
        gate.seed_legacy_baseline([5.0, 5.1, 4.9])
        for idx, value in enumerate([9.0, 9.1, 8.9]):
            _ingest(gate, f"n{idx}", value, batch_id="NEW")

        basis_seen: list[tuple[int | None, str]] = []
        barrier = threading.Barrier(2)

        def evaluate() -> None:
            barrier.wait()
            verdict = gate.evaluate_release(
                ReleaseEvaluationInput(evaluation_id="CONCURRENT-EV", observed_value=5.05)
            )
            basis_seen.append(verdict.basis_fingerprint)

        def promote() -> None:
            barrier.wait()
            gate.promote_baseline()

        t1 = threading.Thread(target=evaluate)
        t2 = threading.Thread(target=promote)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        # Whichever order the lock serialized, the verdict basis is internally
        # consistent and never a mixture of two baseline versions.
        self.assertEqual(len(basis_seen), 1)
        version, cfg_hash = basis_seen[0]
        self.assertEqual(cfg_hash, "cfg-v1")
        self.assertIn(version, (1, 2))
        stored = gate.get_verdict("CONCURRENT-EV")
        self.assertEqual(stored.basis_fingerprint, (version, cfg_hash))

    def test_config_hash_propagates_to_new_verdicts_after_invalidation(self) -> None:
        gate = CalibrationReleaseGate(
            policy=CalibReleasePolicy(min_calibration_samples=2),
            initial_config_hash="cfg-v1",
        )
        gate.seed_legacy_baseline([1.0, 1.0, 1.0])
        gate.invalidate_cache("cfg-v2")
        verdict = gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="HASH-EV", observed_value=1.0)
        )
        self.assertEqual(verdict.config_hash, "cfg-v2")
        payload = json.loads(json.dumps(verdict.to_dict()))
        self.assertEqual(payload["config_hash"], "cfg-v2")
        self.assertIn("evidence", payload)


class TestEvidenceSnapshot(unittest.TestCase):
    def test_evidence_lists_confirmed_pending_and_retracted_samples(self) -> None:
        gate = CalibrationReleaseGate(policy=CalibReleasePolicy(min_calibration_samples=3))
        gate.seed_legacy_baseline([1.0, 2.0, 3.0])
        _ingest(gate, "p1", 1.5)
        _ingest(gate, "p2", 1.6)
        gate.retract_sample("p1")
        evidence = gate.evidence_snapshot()
        self.assertEqual(evidence.confirmed_sample_count, 1)
        self.assertEqual(evidence.retracted_sample_count, 1)
        self.assertIn("p2", evidence.unconfirmed_sample_ids)
        self.assertIn("p1", evidence.retracted_sample_ids)
        self.assertEqual(evidence.active_baseline_version, 1)
        serialized = evidence.to_dict()
        self.assertEqual(serialized["active_baseline"]["sample_count"], 3)


if __name__ == "__main__":
    unittest.main()
