"""End-to-end integration tests covering pipeline, CLI subcommands, and HTTP JSON server."""

from __future__ import annotations

import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from lab_calib_ab.cli import main as cli_main
from lab_calib_ab.pipeline import CalibrationPipeline
from lab_calib_ab.server import start_background_server


def _http_call(url: str, method: str = "GET", payload: dict[str, object] | None = None) -> tuple[int, dict[str, object]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndWorkflow(unittest.TestCase):
    def test_pipeline_demo_and_degraded_workflows(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_pipe_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            pipe = CalibrationPipeline(
                db_path=tmp_path / "e2e.sqlite3",
                export_dir=tmp_path / "exports",
            )
            demo = pipe.run_demo_workflow()
            self.assertFalse(demo["storage"]["degraded"])
            self.assertEqual(len(demo["dispatches"]), 3)
            self.assertEqual(demo["dispatches"][2]["active_arm"], "control_baseline")
            self.assertTrue(demo["ledger_export"]["chain_intact"])

            degraded = pipe.run_degraded_workflow()
            self.assertTrue(degraded["storage"]["degraded"])
            self.assertEqual(degraded["breach_dispatch"]["active_arm"], "control_baseline")
            self.assertTrue(degraded["chain_audit"]["intact"])

    def test_cli_demo_degraded_assign_breaker_eval_subcommands(self) -> None:
        commands = [
            ["demo"],
            ["degraded"],
            ["assign", "--order-id", "CLI-1", "--clerk", "CLK-7", "--scope", "热工校准 0.1级"],
            ["breaker", "--retest-rate", "0.13", "--logits", "3.0,0.2,-1.0"],
            ["eval", "--probe-samples", "200"],
        ]
        for argv in commands:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(argv)
            self.assertEqual(rc, 0)
            parsed = json.loads(buf.getvalue())
            self.assertIsInstance(parsed, dict)

    def test_http_server_healthz_routes_and_domain_endpoints(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_http_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            pipe = CalibrationPipeline(db_path=tmp_path / "http.sqlite3", export_dir=tmp_path / "exports")
            httpd, thread = start_background_server("127.0.0.1", 0, pipeline=pipe)
            port = httpd.server_address[1]
            base = f"http://127.0.0.1:{port}"
            try:
                code, health = _http_call(f"{base}/healthz")
                self.assertEqual(code, 200)
                self.assertEqual(health["status"], "ok")

                code, routes = _http_call(f"{base}/routes")
                self.assertEqual(code, 200)
                self.assertGreaterEqual(len(routes["routes"]), 10)

                code, dispatched = _http_call(
                    f"{base}/api/v1/pipeline/dispatch",
                    method="POST",
                    payload={
                        "order": {
                            "order_id": "HTTP-ORD-1",
                            "clerk_id": "CLK-03",
                            "instrument_tag": "INS-PR-09",
                            "raw_scope_text": "压力校准 0.05级 ISO17025",
                            "requested_at": "2026-12-06T08:00:00Z",
                            "telemetry_features": [0.2, -0.1, 0.1],
                        },
                        "observed_retest_rate": 0.03,
                        "logits": [3.5, 0.1, -1.0],
                    },
                )
                self.assertEqual(code, 200)
                self.assertIn("active_arm", dispatched)

                code, guard = _http_call(
                    f"{base}/api/v1/guard/probe",
                    method="POST",
                    payload={"probe_sample_count": 200},
                )
                self.assertEqual(code, 200)
                self.assertEqual(guard["overall_status"], "PASS")
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2)

    def test_http_server_returns_400_on_malformed_or_invalid_inputs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_400_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            pipe = CalibrationPipeline(db_path=tmp_path / "bad.sqlite3", export_dir=tmp_path / "exports")
            httpd, thread = start_background_server("127.0.0.1", 0, pipeline=pipe)
            port = httpd.server_address[1]
            base = f"http://127.0.0.1:{port}"
            try:
                code, err1 = _http_call(
                    f"{base}/api/v1/breaker/assess",
                    method="POST",
                    payload={"exp_code": "EXP_X", "observed_retest_rate": 1.8, "logits": [1.0]},
                )
                self.assertEqual(code, 400)
                self.assertIn("error", err1)

                code, err2 = _http_call(
                    f"{base}/api/v1/router/assign",
                    method="POST",
                    payload={"order_id": "", "clerk_id": "", "requested_at": "bad-time"},
                )
                self.assertEqual(code, 400)
                self.assertIn("error", err2)
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2)

    def test_http_server_returns_409_on_stale_version_conflict(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_409_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            pipe = CalibrationPipeline(db_path=tmp_path / "conflict.sqlite3", export_dir=tmp_path / "exports")
            httpd, thread = start_background_server("127.0.0.1", 0, pipeline=pipe)
            port = httpd.server_address[1]
            base = f"http://127.0.0.1:{port}"
            try:
                c1, _ = _http_call(
                    f"{base}/api/v1/registry/transition",
                    method="POST",
                    payload={"exp_code": "EXP_THERM_PRIORITY_V2", "action": "PAUSE", "expected_version": 1},
                )
                self.assertEqual(c1, 200)
                c2, err = _http_call(
                    f"{base}/api/v1/registry/transition",
                    method="POST",
                    payload={"exp_code": "EXP_THERM_PRIORITY_V2", "action": "ROLLOUT", "expected_version": 1},
                )
                self.assertEqual(c2, 409)
                self.assertTrue(err["conflict"])
            finally:
                httpd.shutdown()
                httpd.server_close()
                thread.join(timeout=2)

    def test_end_to_end_dispatch_trip_and_atomic_export(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_trip_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            pipe = CalibrationPipeline(db_path=tmp_path / "trip.sqlite3", export_dir=tmp_path / "exports")
            res = pipe.dispatch_order(
                {
                    "order_id": "ORD-TRIP-99",
                    "clerk_id": "CLK-01",
                    "instrument_tag": "INS-TH-88",
                    "raw_scope_text": "热工校准 0.1级 ISO17025",
                    "requested_at": "2026-12-06T09:00:00Z",
                    "telemetry_features": [0.3, -0.2, 0.1],
                },
                observed_retest_rate=0.14,
                logits=(3.4, 0.2, -1.0),
                auto_trip_registry=True,
            )
            self.assertEqual(res["active_arm"], "control_baseline")
            self.assertTrue(res["breaker"]["tripped"])
            receipt = pipe.ledger.export_atomic_json(tmp_path / "exports" / "final_audit.json")
            self.assertTrue(receipt.chain_intact)
            self.assertEqual(receipt.record_count, 1)

    def test_release_gate_lifecycle_persists_across_pipeline_restarts(self) -> None:
        with tempfile.TemporaryDirectory(prefix="e2e_release_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_file = tmp_path / "release.sqlite3"
            pipe = CalibrationPipeline(db_path=db_file, export_dir=tmp_path / "exports")

            for idx, value in enumerate([10.0, 10.1, 9.9, 10.05]):
                receipt = pipe.ingest_release_telemetry(
                    {
                        "sample_id": f"r{idx}",
                        "batch_id": "RB",
                        "value": value,
                        "instrument_tag": "INS-R",
                        "received_at": "2026-12-08T08:00:00Z",
                    }
                )
                self.assertTrue(receipt["accepted"])
            # Same-batch retry is idempotent within the process.
            duplicate = pipe.ingest_release_telemetry(
                {
                    "sample_id": "r0",
                    "batch_id": "RB",
                    "value": 10.0,
                    "instrument_tag": "INS-R",
                    "received_at": "2026-12-08T08:00:00Z",
                }
            )
            self.assertTrue(duplicate["duplicate"])

            promotion = pipe.promote_calibration_baseline({"min_required_samples": 4})
            self.assertTrue(promotion["promoted"])
            release = pipe.evaluate_release(
                {"evaluation_id": "E2E-REL", "observed_value": 10.0, "order_id": "ORD-E2E"}
            )
            self.assertTrue(release["verdict"]["releasable"])
            self.assertEqual(
                (
                    release["verdict"]["baseline_version"],
                    release["verdict"]["config_hash"],
                ),
                (
                    release["ledger_entry"]["payload"]["baseline_version"],
                    release["ledger_entry"]["config_hash"],
                ),
            )

            # Rebuild the pipeline (new process) against the same WAL database.
            restarted = CalibrationPipeline(db_path=db_file, export_dir=tmp_path / "exports")
            self.assertEqual(restarted.release_gate.sample_count, 4)
            retry_after_restart = restarted.ingest_release_telemetry(
                {
                    "sample_id": "r0",
                    "batch_id": "RB",
                    "value": 10.0,
                    "instrument_tag": "INS-R",
                    "received_at": "2026-12-08T08:00:00Z",
                }
            )
            self.assertTrue(retry_after_restart["duplicate"])

            # Late wrong-sample withdrawal in the restarted process revokes the verdict.
            retraction = restarted.retract_release_sample({"sample_id": "r1"})
            self.assertIn("E2E-REL", retraction["revoked_verdict_ids"])
            rechecked = restarted.check_release_status("E2E-REL")
            self.assertFalse(rechecked["releasable"])
            self.assertTrue(rechecked["revoked"])
            self.assertTrue(restarted.ledger.verify_chain().intact)


if __name__ == "__main__":
    unittest.main()
