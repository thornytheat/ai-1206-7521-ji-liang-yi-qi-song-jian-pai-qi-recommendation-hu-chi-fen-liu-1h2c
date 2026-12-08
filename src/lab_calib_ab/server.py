"""Pure-stdlib ThreadingHTTPServer exposing health, route catalog, and calibration A/B APIs."""

from __future__ import annotations

import argparse
import json
import os
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from lab_calib_ab.calib_exp_registry import TransitionRequest
from lab_calib_ab.calib_guard_eval import GuardProbeConfig
from lab_calib_ab.calib_wal_db import VersionConflictError
from lab_calib_ab.cert_mutex_matrix import DomainCandidate
from lab_calib_ab.metro_req_router import ExperimentWindowSpec, IntakeOrder
from lab_calib_ab.metro_uplift_eval import CohortObservation
from lab_calib_ab.pipeline import CalibrationPipeline
from lab_calib_ab.retest_breaker_gate import BreakerSignalInput

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service and SQLite WAL health check"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP API routes"},
    {"method": "GET", "path": "/api/v1/registry/state", "summary": "Inspect experiment registry & config_hash"},
    {"method": "GET", "path": "/api/v1/ledger/entries", "summary": "Fetch hash-chained ledger entries & audit status"},
    {"method": "POST", "path": "/api/v1/router/assign", "summary": "Sanitize order, parse ISO-17025, check UTC window & route"},
    {"method": "POST", "path": "/api/v1/mutex/arbitrate", "summary": "Order-invariant mutex conflict arbitration"},
    {"method": "POST", "path": "/api/v1/srm/probe", "summary": "SRM chi-square test and Welford telemetry stats"},
    {"method": "POST", "path": "/api/v1/breaker/assess", "summary": "Retest-rate and Helmholtz OOD breaker verdict"},
    {"method": "POST", "path": "/api/v1/uplift/evaluate", "summary": "Offline uplift & guardrail evaluation"},
    {"method": "POST", "path": "/api/v1/registry/transition", "summary": "WAL optimistic-lock experiment transition"},
    {"method": "POST", "path": "/api/v1/ledger/export", "summary": "Atomic fsync+os.replace JSON ledger export"},
    {"method": "POST", "path": "/api/v1/guard/probe", "summary": "Offline SRM calibration, invariance & OOD probe"},
    {"method": "POST", "path": "/api/v1/pipeline/dispatch", "summary": "End-to-end intake dispatch & ledger append"},
    {"method": "POST", "path": "/api/v1/release/telemetry", "summary": "Ingest raw calibration telemetry with batch idempotency"},
    {"method": "POST", "path": "/api/v1/release/retract", "summary": "Withdraw a wrong sample, taint baselines, revoke verdicts"},
    {"method": "POST", "path": "/api/v1/release/baseline/promote", "summary": "Promote a new calibration baseline version from confirmed samples"},
    {"method": "GET", "path": "/api/v1/release/evidence", "summary": "Inspect calibration evidence, samples, and baseline versions"},
    {"method": "POST", "path": "/api/v1/release/evaluate", "summary": "Release-admissibility verdict on raw telemetry with same-basis ledger entry"},
    {"method": "GET", "path": "/api/v1/release/verdict", "summary": "Re-validate a past release verdict against current calibration state"},
)


class CalibrationHttpServer(ThreadingHTTPServer):
    """HTTP server carrying a shared CalibrationPipeline instance."""

    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: CalibrationPipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, CalibrationRequestHandler)


class CalibrationRequestHandler(BaseHTTPRequestHandler):
    """JSON API request dispatcher with strict HTTP 400/404/409 error semantics."""

    server_version = "LabCalibAB/0.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, body: dict[str, Any]) -> None:
        raw = (json.dumps(body, ensure_ascii=False) + "\n").encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValueError("missing Content-Length header")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("invalid Content-Length header") from exc
        if length <= 0 or length > 2_000_000:
            raise ValueError("request body length must be in (0, 2000000]")
        raw_bytes = self.rfile.read(length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"malformed JSON body: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON request body must be an object")
        return parsed

    @property
    def pipe(self) -> CalibrationPipeline:
        return self.server.pipeline  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        try:
            if path == "/healthz":
                snap = self.pipe.storage.health_snapshot()
                reg = self.pipe.registry.snapshot()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "lab_calib_ab",
                        "config_hash": reg.config_hash,
                        "storage": snap.to_dict(),
                    },
                )
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": list(ROUTE_CATALOG)})
                return
            if path == "/api/v1/registry/state":
                self._send_json(HTTPStatus.OK, self.pipe.registry.snapshot().to_dict())
                return
            if path == "/api/v1/ledger/entries":
                limit = int(query.get("limit", ["100"])[0])
                offset = int(query.get("offset", ["0"])[0])
                records = self.pipe.ledger.fetch_records(limit=limit, offset=offset)
                audit = self.pipe.ledger.verify_chain()
                summary = self.pipe.ledger.summarize(self.pipe.registry.snapshot().config_hash)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "chain_audit": audit.to_dict(),
                        "summary": summary.to_dict(),
                        "records": [r.to_dict() for r in records],
                    },
                )
                return
            if path == "/api/v1/release/evidence":
                self._send_json(HTTPStatus.OK, self.pipe.release_evidence())
                return
            if path == "/api/v1/release/verdict":
                evaluation_id = query.get("evaluation_id", [""])[0].strip()
                if not evaluation_id:
                    raise ValueError("evaluation_id query parameter is required")
                self._send_json(
                    HTTPStatus.OK,
                    self.pipe.check_release_status(evaluation_id),
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"route not found: {path}"})
        except (ValueError, KeyError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        handlers: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
            "/api/v1/router/assign": self._handle_router_assign,
            "/api/v1/mutex/arbitrate": self._handle_mutex_arbitrate,
            "/api/v1/srm/probe": self._handle_srm_probe,
            "/api/v1/breaker/assess": self._handle_breaker_assess,
            "/api/v1/uplift/evaluate": self._handle_uplift_eval,
            "/api/v1/registry/transition": self._handle_registry_transition,
            "/api/v1/ledger/export": self._handle_ledger_export,
            "/api/v1/guard/probe": self._handle_guard_probe,
            "/api/v1/pipeline/dispatch": self._handle_pipeline_dispatch,
            "/api/v1/release/telemetry": self._handle_release_telemetry,
            "/api/v1/release/retract": self._handle_release_retract,
            "/api/v1/release/baseline/promote": self._handle_release_baseline_promote,
            "/api/v1/release/evaluate": self._handle_release_evaluate,
        }
        handler = handlers.get(path)
        if handler is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"route not found: {path}"})
            return
        try:
            body = self._read_json_body()
            result = handler(body)
            self._send_json(HTTPStatus.OK, result)
        except VersionConflictError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc), "conflict": True})
        except (ValueError, KeyError, TypeError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def _handle_router_assign(self, body: dict[str, Any]) -> dict[str, Any]:
        order = IntakeOrder.from_payload(body.get("order") if "order" in body else body)
        raw_exps = body.get("experiments")
        if raw_exps is not None:
            if not isinstance(raw_exps, list):
                raise ValueError("experiments must be a list")
            specs = [
                ExperimentWindowSpec(
                    exp_code=str(item["exp_code"]),
                    layer_id=str(item["layer_id"]),
                    mutex_domain=str(item["mutex_domain"]),
                    priority_rank=int(item["priority_rank"]),
                    traffic_weight=float(item["traffic_weight"]),
                    treatment_arm=str(item["treatment_arm"]),
                    start_utc=str(item["start_utc"]),
                    end_utc=str(item["end_utc"]),
                    bucket_low=int(item["bucket_low"]),
                    bucket_high=int(item["bucket_high"]),
                    status=str(item.get("status", "ACTIVE")),
                )
                for item in raw_exps
            ]
        else:
            specs = [rec.to_window_spec() for rec in self.pipe.registry.snapshot().experiments]
        return self.pipe.router.route_order(order, specs).to_dict()

    def _handle_mutex_arbitrate(self, body: dict[str, Any]) -> dict[str, Any]:
        raw_candidates = body.get("candidates")
        if not isinstance(raw_candidates, list) or not raw_candidates:
            raise ValueError("candidates must be a non-empty list")
        candidates = [DomainCandidate.from_payload(item) for item in raw_candidates]
        cfg_hash = body.get("config_hash")
        return self.pipe.arbitrator.arbitrate(candidates, config_hash=cfg_hash).to_dict()

    def _handle_srm_probe(self, body: dict[str, Any]) -> dict[str, Any]:
        cohort_id = str(body.get("cohort_id", "HTTP-COHORT")).strip() or "HTTP-COHORT"
        expected = body.get("expected_ratios")
        observed = body.get("observed_counts")
        series = body.get("telemetry_series")
        if not isinstance(expected, dict) or not isinstance(observed, dict) or not isinstance(series, list):
            raise ValueError("expected_ratios (dict), observed_counts (dict), and telemetry_series (list) are required")
        alpha = float(body["alpha"]) if "alpha" in body else None
        return self.pipe.srm_probe.run_probe(
            cohort_id=cohort_id,
            expected_ratios=expected,
            observed_counts=observed,
            telemetry_series=[float(x) for x in series],
            alpha=alpha,
        ).to_dict()

    def _handle_breaker_assess(self, body: dict[str, Any]) -> dict[str, Any]:
        signal = BreakerSignalInput.from_payload(body)
        return self.pipe.breaker.evaluate(signal).to_dict()

    def _handle_uplift_eval(self, body: dict[str, Any]) -> dict[str, Any]:
        cohort_name = str(body.get("cohort_name", "COHORT")).strip() or "COHORT"
        raw_t = body.get("treatment_records")
        raw_c = body.get("control_records")
        if not isinstance(raw_t, list) or not isinstance(raw_c, list):
            raise ValueError("treatment_records and control_records must be lists")
        t_recs = [CohortObservation.from_payload(item) for item in raw_t]
        c_recs = [CohortObservation.from_payload(item) for item in raw_c]
        return self.pipe.uplift_eval.evaluate(cohort_name, t_recs, c_recs).to_dict()

    def _handle_registry_transition(self, body: dict[str, Any]) -> dict[str, Any]:
        req = TransitionRequest.from_payload(body)
        return self.pipe.registry.apply_transition(req).to_dict()

    def _handle_ledger_export(self, body: dict[str, Any]) -> dict[str, Any]:
        filename = str(body.get("filename", "ledger_export.json")).strip()
        if not filename or "/" in filename or "\\" in filename:
            raise ValueError("filename must be a safe single-segment file name")
        dest = self.pipe.export_dir / filename
        return self.pipe.ledger.export_atomic_json(dest).to_dict()

    def _handle_guard_probe(self, body: dict[str, Any]) -> dict[str, Any]:
        cfg = GuardProbeConfig.from_payload(body)
        return self.pipe.guard_eval.run_probe(cfg).to_dict()

    def _handle_pipeline_dispatch(self, body: dict[str, Any]) -> dict[str, Any]:
        order_payload = body.get("order") if isinstance(body.get("order"), dict) else body
        retest_rate = float(body.get("observed_retest_rate", 0.035))
        raw_logits = body.get("logits", [3.4, 0.3, -1.1])
        if not isinstance(raw_logits, list) or not raw_logits:
            raise ValueError("logits must be a non-empty list")
        logits = tuple(float(v) for v in raw_logits)
        auto_trip = bool(body.get("auto_trip_registry", False))
        return self.pipe.dispatch_order(
            order_payload,
            observed_retest_rate=retest_rate,
            logits=logits,
            auto_trip_registry=auto_trip,
        )

    def _handle_release_telemetry(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.pipe.ingest_release_telemetry(body)

    def _handle_release_retract(self, body: dict[str, Any]) -> dict[str, Any]:
        if not str(body.get("sample_id", "")).strip():
            raise ValueError("sample_id is required")
        return self.pipe.retract_release_sample(body)

    def _handle_release_baseline_promote(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.pipe.promote_calibration_baseline(body)

    def _handle_release_evaluate(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.pipe.evaluate_release(body)


def start_background_server(
    host: str = "127.0.0.1",
    port: int = 0,
    pipeline: CalibrationPipeline | None = None,
) -> tuple[CalibrationHttpServer, threading.Thread]:
    pipe = pipeline or CalibrationPipeline()
    httpd = CalibrationHttpServer((host, port), pipe)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, thread


def main() -> int:
    parser = argparse.ArgumentParser(description="Run lab_calib_ab HTTP JSON API server.")
    parser.add_argument("--host", default=os.environ.get("LAB_CALIB_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("LAB_CALIB_PORT", "8000")))
    parser.add_argument("--db-path", default=os.environ.get("LAB_CALIB_DB_PATH"))
    parser.add_argument("--export-dir", default=os.environ.get("LAB_CALIB_EXPORT_DIR"))
    args = parser.parse_args()

    pipe = CalibrationPipeline(
        db_path=Path(args.db_path) if args.db_path else None,
        export_dir=Path(args.export_dir) if args.export_dir else None,
    )
    httpd = CalibrationHttpServer((args.host, args.port), pipe)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
