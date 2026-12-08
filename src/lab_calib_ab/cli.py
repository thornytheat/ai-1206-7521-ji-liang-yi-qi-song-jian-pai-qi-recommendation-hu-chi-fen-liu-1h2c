"""Command-line interface exposing demo, degraded, assign, breaker, and eval subcommands."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from lab_calib_ab.calib_guard_eval import GuardProbeConfig
from lab_calib_ab.metro_uplift_eval import CohortObservation
from lab_calib_ab.pipeline import CalibrationPipeline, default_repo_root
from lab_calib_ab.retest_breaker_gate import BreakerSignalInput


def _parse_float_csv(raw_text: str) -> tuple[float, ...]:
    parts = [seg.strip() for seg in raw_text.split(",") if seg.strip()]
    if not parts:
        raise ValueError("expected non-empty comma-separated floats")
    return tuple(float(item) for item in parts)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lab_calib_ab.cli",
        description="Metrology instrument calibration A/B mutex router and retest circuit breaker CLI.",
    )
    parser.add_argument("--db-path", help="Override SQLite WAL database path")
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("demo", help="Run full demo workflow on bundled sample data")
    subparsers.add_parser("degraded", help="Run blocker-file fallback & circuit breaker rollback demo")

    assign_cmd = subparsers.add_parser("assign", help="Route and arbitrate a single calibration intake order")
    assign_cmd.add_argument("--order-id", required=True, help="Calibration order ID")
    assign_cmd.add_argument("--clerk", required=True, help="Intake clerk ID")
    assign_cmd.add_argument("--scope", required=True, help="Raw ISO-17025 metrology scope description")
    assign_cmd.add_argument("--instrument-tag", default="INS-STD-001", help="Instrument asset tag")
    assign_cmd.add_argument("--requested-at", default="2026-12-06T08:00:00Z", help="ISO-8601 timestamp")
    assign_cmd.add_argument("--urgency", default="NORMAL", choices=["NORMAL", "EXPEDITED", "EMERGENCY"])
    assign_cmd.add_argument("--retest-rate", type=float, default=0.03, help="Observed retest failure rate")
    assign_cmd.add_argument("--logits", default="3.4,0.2,-1.1", help="Comma-separated ranking logits")
    assign_cmd.add_argument("--features", default="0.2,-0.1,0.3", help="Comma-separated telemetry Z features")

    breaker_cmd = subparsers.add_parser("breaker", help="Evaluate retest-rate and Helmholtz OOD breaker gate")
    breaker_cmd.add_argument("--exp-code", default="EXP_THERM_PRIORITY_V2", help="Experiment code")
    breaker_cmd.add_argument("--candidate-arm", default="ranker_iso_therm_v2", help="Treatment arm name")
    breaker_cmd.add_argument("--retest-rate", type=float, required=True, help="Observed retest failure rate")
    breaker_cmd.add_argument("--logits", required=True, help="Comma-separated logits")
    breaker_cmd.add_argument("--features", default="0.0,0.0", help="Comma-separated telemetry Z features")
    breaker_cmd.add_argument("--temperature", type=float, default=1.0, help="Helmholtz temperature (>0)")

    eval_cmd = subparsers.add_parser("eval", help="Run offline uplift & guard probe evaluation")
    eval_cmd.add_argument(
        "--scenario-file",
        default=str(default_repo_root() / "sample_data" / "calib_eval_cohorts.json"),
        help="Path to cohort evaluation JSON file",
    )
    eval_cmd.add_argument("--probe-samples", type=int, default=300, help="Synthetic routing probe sample count")

    release_cmd = subparsers.add_parser(
        "release",
        help="Raw-telemetry calibration release gate (ingest/retract/promote/evaluate)",
    )
    release_cmd.add_argument(
        "--mode",
        required=True,
        choices=["ingest", "retract", "promote", "evaluate", "evidence"],
        help="Release-gate operation to execute",
    )
    release_cmd.add_argument("--sample-id", help="Raw telemetry sample ID (ingest/retract)")
    release_cmd.add_argument("--batch-id", help="Telemetry batch ID for retry idempotency (ingest)")
    release_cmd.add_argument("--value", type=float, help="Raw telemetry value (ingest)")
    release_cmd.add_argument("--evaluation-id", help="Idempotent release evaluation ID (evaluate)")
    release_cmd.add_argument("--observed-value", type=float, help="Observed raw telemetry under evaluation")
    release_cmd.add_argument("--order-id", help="Ledger order ID for release evaluation")
    release_cmd.add_argument("--min-required-samples", type=int, help="Override required calibration sample count")
    release_cmd.add_argument("--reason", default="late_wrong_sample_withdrawal", help="Retraction reason")
    return parser


def _run_assign(pipeline: CalibrationPipeline, args: argparse.Namespace) -> dict[str, Any]:
    payload = {
        "order_id": args.order_id,
        "clerk_id": args.clerk,
        "instrument_tag": args.instrument_tag,
        "raw_scope_text": args.scope,
        "requested_at": args.requested_at,
        "urgency_tier": args.urgency,
        "telemetry_features": list(_parse_float_csv(args.features)),
    }
    return pipeline.dispatch_order(
        payload,
        observed_retest_rate=args.retest_rate,
        logits=_parse_float_csv(args.logits),
    )


def _run_breaker(pipeline: CalibrationPipeline, args: argparse.Namespace) -> dict[str, Any]:
    signal = BreakerSignalInput(
        exp_code=args.exp_code,
        candidate_arm=args.candidate_arm,
        observed_retest_rate=args.retest_rate,
        logits=_parse_float_csv(args.logits),
        feature_z_values=_parse_float_csv(args.features),
        temperature=args.temperature,
    )
    verdict = pipeline.breaker.evaluate(signal)
    return verdict.to_dict()


def _run_eval(pipeline: CalibrationPipeline, args: argparse.Namespace) -> dict[str, Any]:
    scenario_path = Path(args.scenario_file)
    if not scenario_path.is_file():
        raise FileNotFoundError(f"scenario file not found: {scenario_path}")
    raw = json.loads(scenario_path.read_text(encoding="utf-8"))
    cohort_reports: dict[str, Any] = {}
    for key, section in raw.items():
        if not isinstance(section, dict):
            continue
        t_recs = [CohortObservation.from_payload(r) for r in section.get("treatment_records", [])]
        c_recs = [CohortObservation.from_payload(r) for r in section.get("control_records", [])]
        report = pipeline.uplift_eval.evaluate(
            cohort_name=str(section.get("cohort_name", key)),
            treatment_records=t_recs,
            control_records=c_recs,
        )
        cohort_reports[key] = report.to_dict()
    guard_report = pipeline.guard_eval.run_probe(
        GuardProbeConfig(probe_sample_count=args.probe_samples)
    )
    return {
        "cohorts": cohort_reports,
        "guard_probe": guard_report.to_dict(),
    }


def _run_release(pipeline: CalibrationPipeline, args: argparse.Namespace) -> dict[str, Any]:
    if args.mode == "ingest":
        if not args.sample_id or not args.batch_id or args.value is None:
            raise ValueError("ingest requires --sample-id, --batch-id, and --value")
        return pipeline.ingest_release_telemetry(
            {
                "sample_id": args.sample_id,
                "batch_id": args.batch_id,
                "value": args.value,
                "instrument_tag": "CLI-INSTRUMENT",
                "received_at": "2026-12-08T00:00:00Z",
            }
        )
    if args.mode == "retract":
        if not args.sample_id:
            raise ValueError("retract requires --sample-id")
        return pipeline.retract_release_sample(
            {"sample_id": args.sample_id, "reason": args.reason}
        )
    if args.mode == "promote":
        payload = (
            {"min_required_samples": args.min_required_samples}
            if args.min_required_samples is not None
            else {}
        )
        return pipeline.promote_calibration_baseline(payload)
    if args.mode == "evidence":
        return pipeline.release_evidence()
    if args.mode == "evaluate":
        if not args.evaluation_id or args.observed_value is None:
            raise ValueError("evaluate requires --evaluation-id and --observed-value")
        payload: dict[str, Any] = {
            "evaluation_id": args.evaluation_id,
            "observed_value": args.observed_value,
        }
        if args.order_id:
            payload["order_id"] = args.order_id
        if args.min_required_samples is not None:
            payload["min_required_samples"] = args.min_required_samples
        return pipeline.evaluate_release(payload)
    raise ValueError(f"unsupported release mode: {args.mode}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "degraded":
            with tempfile.TemporaryDirectory(prefix="lab_calib_cli_") as tmp_dir:
                pipe = CalibrationPipeline(db_path=args.db_path or (Path(tmp_dir) / "cli.sqlite3"))
                output = pipe.run_degraded_workflow()
        else:
            db_target = args.db_path
            if db_target is None and args.command in {"demo", "assign", "breaker", "eval", "release"}:
                with tempfile.TemporaryDirectory(prefix="lab_calib_cli_") as tmp_dir:
                    pipe = CalibrationPipeline(
                        db_path=Path(tmp_dir) / "cli.sqlite3",
                        export_dir=Path(tmp_dir) / "exports",
                    )
                    output = _dispatch_subcommand(pipe, args)
                    print(json.dumps(output, ensure_ascii=False, indent=2))
                    return 0
            pipe = CalibrationPipeline(db_path=db_target)
            output = _dispatch_subcommand(pipe, args)

        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        err_payload = {"ok": False, "error": str(exc), "error_type": type(exc).__name__}
        print(json.dumps(err_payload, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1


def _dispatch_subcommand(pipeline: CalibrationPipeline, args: argparse.Namespace) -> dict[str, Any]:
    if args.command == "demo":
        return pipeline.run_demo_workflow()
    if args.command == "assign":
        return _run_assign(pipeline, args)
    if args.command == "breaker":
        return _run_breaker(pipeline, args)
    if args.command == "eval":
        return _run_eval(pipeline, args)
    if args.command == "release":
        return _run_release(pipeline, args)
    raise ValueError(f"unsupported command: {args.command}")


if __name__ == "__main__":
    raise SystemExit(main())
