"""Tests for SQLite WAL persistence of the calibration release gate state."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lab_calib_ab.calib_release_gate import (
    CalibReleasePolicy,
    CalibrationReleaseGate,
    RawTelemetryIngest,
    ReleaseEvaluationInput,
)
from lab_calib_ab.calib_release_gate.persistence import ReleaseGateStateRepository
from lab_calib_ab.calib_wal_db import LabWalStorage


def _feed(gate: CalibrationReleaseGate, values: list[float], batch_id: str = "B1") -> None:
    for idx, value in enumerate(values):
        gate.ingest_telemetry(
            RawTelemetryIngest(
                sample_id=f"s{idx}",
                value=value,
                batch_id=batch_id,
                instrument_tag="INS",
                received_at="2026-12-08T00:00:00Z",
            )
        )


class TestReleaseGatePersistence(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="release_persist_")
        self.tmp_path = Path(self._tmp.name)
        self.storage = LabWalStorage(db_path=self.tmp_path / "release.sqlite3")
        self.repo = ReleaseGateStateRepository(self.storage)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _fresh_gate(self) -> CalibrationReleaseGate:
        return CalibrationReleaseGate(
            policy=CalibReleasePolicy(min_calibration_samples=3),
            initial_config_hash="cfg-v1",
        )

    def test_samples_baselines_and_verdicts_survive_rehydration(self) -> None:
        gate = self._fresh_gate()
        _feed(gate, [10.0, 10.1, 9.9])
        for sample in gate._samples.values():  # noqa: SLF001
            self.repo.persist_sample(sample)
        receipt = gate.promote_baseline()
        self.assertTrue(receipt.promoted)
        self.repo.replace_baselines(list(gate._baselines))  # noqa: SLF001

        verdict = gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="EV1", observed_value=10.0)
        )
        self.repo.persist_verdict(verdict)

        # Simulate a full process restart with a brand-new gate instance.
        rebuilt = self._fresh_gate()
        restored = self.repo.hydrate(rebuilt)
        self.assertEqual(restored, 3)
        self.assertEqual(rebuilt.sample_count, 3)
        self.assertEqual(rebuilt.baseline_count, 1)
        self.assertEqual(rebuilt.verdict_count, 1)

        restored_verdict = rebuilt.get_verdict("EV1")
        self.assertEqual(restored_verdict.baseline_version, 1)
        self.assertTrue(restored_verdict.releasable)
        self.assertEqual(
            restored_verdict.evidence.active_baseline.mean_value,
            verdict.evidence.active_baseline.mean_value,
        )

    def test_retraction_state_is_durable_across_restart(self) -> None:
        gate = self._fresh_gate()
        _feed(gate, [10.0, 10.1, 9.9])
        for sample in gate._samples.values():  # noqa: SLF001
            self.repo.persist_sample(sample)
        gate.promote_baseline()
        self.repo.replace_baselines(list(gate._baselines))  # noqa: SLF001
        verdict = gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="EV2", observed_value=10.0)
        )
        self.repo.persist_verdict(verdict)

        retraction = gate.retract_sample("s1")
        self.assertTrue(retraction.retracted)
        retracted_sample = gate._samples[("B1", "s1")]  # noqa: SLF001
        self.repo.persist_sample(retracted_sample)
        self.repo.replace_baselines(list(gate._baselines))  # noqa: SLF001
        for verdict_id in retraction.revoked_verdict_ids:
            self.repo.persist_verdict(gate.get_verdict(verdict_id))

        rebuilt = self._fresh_gate()
        self.repo.hydrate(rebuilt)
        self.assertTrue(rebuilt._samples[("B1", "s1")].is_retracted)  # noqa: SLF001
        current = rebuilt._baselines[-1]  # noqa: SLF001
        self.assertEqual(current.status, "TAINTED")
        self.assertIn("s1", current.source_sample_ids)
        restored_verdict = rebuilt.get_verdict("EV2")
        self.assertTrue(restored_verdict.revoked)
        self.assertFalse(restored_verdict.releasable)

    def test_dedup_key_holds_after_rehydration(self) -> None:
        gate = self._fresh_gate()
        _feed(gate, [1.0, 2.0])
        for sample in gate._samples.values():  # noqa: SLF001
            self.repo.persist_sample(sample)

        rebuilt = self._fresh_gate()
        self.repo.hydrate(rebuilt)
        retry = rebuilt.ingest_telemetry(
            RawTelemetryIngest(
                sample_id="s0",
                value=1.0,
                batch_id="B1",
                instrument_tag="INS",
                received_at="2026-12-08T00:00:00Z",
            )
        )
        self.assertTrue(retry.duplicate)
        self.assertFalse(retry.accepted)
        self.assertEqual(rebuilt.sample_count, 2)

    def test_snapshot_gate_round_trip_full_state(self) -> None:
        gate = self._fresh_gate()
        gate.seed_legacy_baseline([5.0, 5.1, 4.9])
        _feed(gate, [5.05])
        gate.evaluate_release(
            ReleaseEvaluationInput(evaluation_id="EV3", observed_value=5.05)
        )
        counts = self.repo.snapshot_gate(gate)
        self.assertEqual(counts["samples"], 1)
        self.assertEqual(counts["baselines"], 1)
        self.assertEqual(counts["verdicts"], 1)

        rebuilt = self._fresh_gate()
        self.repo.hydrate(rebuilt)
        self.assertEqual(rebuilt.baseline_count, 1)
        self.assertTrue(rebuilt._baselines[0].is_legacy)  # noqa: SLF001
        self.assertEqual(rebuilt.get_verdict("EV3").evaluation_id, "EV3")


if __name__ == "__main__":
    unittest.main()
