"""End-to-end orchestration pipeline wiring routing, mutex arbitration, breaker, and ledger."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from lab_calib_ab.calib_exp_registry import (
    CalibrationExperimentRegistry,
    TransitionRequest,
)
from lab_calib_ab.calib_guard_eval import CalibrationGuardEvaluator, GuardProbeConfig
from lab_calib_ab.calib_release_gate import (
    CalibReleasePolicy,
    CalibrationReleaseGate,
    ReleaseEvaluationInput,
)
from lab_calib_ab.calib_release_gate.persistence import ReleaseGateStateRepository
from lab_calib_ab.calib_srm_probe import CalibrationSrmProbe
from lab_calib_ab.calib_wal_db import LabWalStorage
from lab_calib_ab.cert_mutex_matrix import CertMutexMatrixArbitrator
from lab_calib_ab.metro_ab_ledger import MetrologyAbLedger
from lab_calib_ab.metro_req_router import IntakeOrder, MetrologyRequestRouter
from lab_calib_ab.metro_uplift_eval import CohortObservation, MetrologyUpliftEvaluator
from lab_calib_ab.retest_breaker_gate import (
    BreakerPolicyConfig,
    BreakerSignalInput,
    RetestBreakerGate,
)


def default_repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_policy_settings(policy_path: str | Path | None = None) -> dict[str, Any]:
    target = Path(policy_path) if policy_path else (default_repo_root() / "configs" / "calib_exp_policy.json")
    if target.is_file():
        return dict(json.loads(target.read_text(encoding="utf-8")))
    return {
        "routing_salt": "metrology-ab-salt-2026",
        "slot_count": 10000,
        "srm_alpha": 0.001,
        "retest_rate_ceiling": 0.085,
        "helmholtz_temperature": 1.0,
        "ood_free_energy_ceiling": -1.25,
        "ood_znorm_ceiling": 4.5,
        "welford_eps": 1e-9,
        "control_baseline_arm": "control_baseline",
    }


class CalibrationPipeline:
    """Unified runtime coordinating all 8 metrology experimentation & safety subsystems."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
        export_dir: str | Path | None = None,
    ) -> None:
        self.policy = load_policy_settings(policy_path)
        self.export_dir = Path(
            export_dir
            or os.environ.get("LAB_CALIB_EXPORT_DIR")
            or self.policy.get("default_export_dir", "/tmp/lab_calib_exports")
        )
        self.storage = LabWalStorage(db_path=db_path or self.policy.get("default_db_path"))
        resolved_seed = Path(seed_path) if seed_path else (default_repo_root() / "configs" / "metro_layers_seed.json")
        if resolved_seed.is_file():
            self.storage.seed_from_file(resolved_seed)

        self.router = MetrologyRequestRouter(
            routing_salt=str(self.policy.get("routing_salt", "metrology-ab-salt-2026")),
            slot_count=int(self.policy.get("slot_count", 10000)),
        )
        self.srm_probe = CalibrationSrmProbe(
            default_alpha=float(self.policy.get("srm_alpha", 0.001)),
            variance_eps=float(self.policy.get("welford_eps", 1e-9)),
        )
        breaker_policy = BreakerPolicyConfig(
            retest_rate_ceiling=float(self.policy.get("retest_rate_ceiling", 0.085)),
            ood_free_energy_ceiling=float(self.policy.get("ood_free_energy_ceiling", -1.25)),
            ood_znorm_ceiling=float(self.policy.get("ood_znorm_ceiling", 4.5)),
            default_temperature=float(self.policy.get("helmholtz_temperature", 1.0)),
            control_baseline_arm=str(self.policy.get("control_baseline_arm", "control_baseline")),
        )
        self.arbitrator = CertMutexMatrixArbitrator()
        self.breaker = RetestBreakerGate(policy=breaker_policy)
        self.ledger = MetrologyAbLedger(storage=self.storage)
        release_policy = CalibReleasePolicy(
            min_calibration_samples=int(self.policy.get("release_min_calibration_samples", 8)),
            tolerance_sigma=float(self.policy.get("release_tolerance_sigma", 3.0)),
            shift_suspicion_sigma=float(self.policy.get("release_shift_suspicion_sigma", 2.0)),
            variance_eps=float(self.policy.get("welford_eps", 1e-9)),
            allow_legacy_fallback=bool(self.policy.get("release_allow_legacy_fallback", True)),
        )
        self.release_gate = CalibrationReleaseGate(policy=release_policy)
        self.release_repo = ReleaseGateStateRepository(self.storage)
        self.registry = CalibrationExperimentRegistry(
            storage=self.storage,
            mutex_arbitrator=self.arbitrator,
            breaker_gate=self.breaker,
            ledger=self.ledger,
            release_gate=self.release_gate,
        )
        snap = self.registry.snapshot()
        self.arbitrator.invalidate_cache(snap.config_hash)
        self.breaker.invalidate_cache(snap.config_hash)
        self.ledger.invalidate_cache(snap.config_hash)
        self.release_gate.invalidate_cache(snap.config_hash)
        # Restore release-gate samples/baselines/verdicts across process restarts.
        self.release_repo.hydrate(self.release_gate)
        self.release_gate.invalidate_cache(snap.config_hash)

        self.uplift_eval = MetrologyUpliftEvaluator(
            retest_rate_ceiling=float(self.policy.get("retest_rate_ceiling", 0.085)),
            min_cohort_size=int(self.policy.get("uplift_min_samples", 2)),
        )
        self.guard_eval = CalibrationGuardEvaluator(
            router=self.router,
            arbitrator=self.arbitrator,
            srm_probe=self.srm_probe,
            breaker_gate=self.breaker,
            uplift_eval=self.uplift_eval,
        )

    def dispatch_order(
        self,
        order_payload: dict[str, Any],
        observed_retest_rate: float = 0.035,
        logits: tuple[float, ...] = (3.4, 0.3, -1.1),
        auto_trip_registry: bool = False,
    ) -> dict[str, Any]:
        """Run full intake -> route -> mutex arbitrate -> breaker -> hash-chained ledger."""
        order = IntakeOrder.from_payload(order_payload)
        snap = self.registry.snapshot()
        specs = [rec.to_window_spec() for rec in snap.experiments]
        routing = self.router.route_order(order, specs)
        arbitration = self.arbitrator.arbitrate_windows(
            routing.eligible_experiments,
            config_hash=snap.config_hash,
        )

        baseline_arm = str(self.policy.get("control_baseline_arm", "control_baseline"))
        primary_verdict = arbitration.domain_verdicts[0] if arbitration.domain_verdicts else None
        target_exp = primary_verdict.winner.exp_code if primary_verdict else "BASELINE_ONLY"
        target_arm = primary_verdict.winner.treatment_arm if primary_verdict else baseline_arm

        sig = BreakerSignalInput(
            exp_code=target_exp,
            candidate_arm=target_arm,
            observed_retest_rate=observed_retest_rate,
            logits=tuple(logits),
            feature_z_values=order.telemetry_features,
            temperature=float(self.policy.get("helmholtz_temperature", 1.0)),
        )
        breaker_res = self.breaker.evaluate(sig, config_hash=snap.config_hash)

        event_kind = "BREAKER_TRIP" if breaker_res.tripped else "ASSIGNMENT"
        ledger_rec = self.ledger.append_event(
            event_type=event_kind,
            order_id=order.order_id,
            exp_code=target_exp,
            assigned_arm=breaker_res.active_arm,
            config_hash=snap.config_hash,
            payload={
                "discipline": routing.scope_profile.discipline_code,
                "uncertainty_class": routing.scope_profile.uncertainty_class,
                "tripped": breaker_res.tripped,
                "ood_rejected": breaker_res.ood_rejected,
                "reasons": list(breaker_res.trigger_reasons),
            },
        )

        trip_receipt: dict[str, Any] | None = None
        if auto_trip_registry and breaker_res.tripped and primary_verdict is not None:
            exp_rec = next((r for r in snap.experiments if r.exp_code == target_exp), None)
            if exp_rec is not None and exp_rec.status == "ACTIVE":
                receipt = self.registry.apply_transition(
                    TransitionRequest(
                        exp_code=target_exp,
                        action="TRIP",
                        expected_version=exp_rec.version,
                        reason=";".join(breaker_res.trigger_reasons) or "breaker_trip",
                    )
                )
                trip_receipt = receipt.to_dict()

        return {
            "order_id": order.order_id,
            "config_hash": snap.config_hash,
            "active_arm": breaker_res.active_arm,
            "routing": routing.to_dict(),
            "arbitration": arbitration.to_dict(),
            "breaker": breaker_res.to_dict(),
            "ledger_entry": ledger_rec.to_dict(),
            "registry_trip_receipt": trip_receipt,
        }

    # ------------------------------------------------- calibration release gate
    def _synced_release_config_hash(self) -> str:
        """Bind the release gate to the registry's current config_hash."""
        snap = self.registry.snapshot()
        self.release_gate.invalidate_cache(snap.config_hash)
        return snap.config_hash

    def ingest_release_telemetry(self, payload: dict[str, Any]) -> dict[str, Any]:
        from lab_calib_ab.calib_release_gate import RawTelemetryIngest

        self._synced_release_config_hash()
        receipt = self.release_gate.ingest_telemetry(RawTelemetryIngest.from_payload(payload))
        if receipt.accepted:
            self.release_repo.persist_sample(receipt.sample)
        return receipt.to_dict()

    def retract_release_sample(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._synced_release_config_hash()
        receipt = self.release_gate.retract_sample(
            sample_id=str(payload["sample_id"]),
            reason=str(payload.get("reason", "late_wrong_sample_withdrawal")),
        )
        if receipt.retracted:
            retracted = next(
                sample
                for sample in self.release_gate.list_samples()
                if sample.sample_id == receipt.sample_id
            )
            self.release_repo.persist_sample(retracted)
            self.release_repo.replace_baselines(list(self.release_gate.list_baselines()))
            for verdict_id in receipt.revoked_verdict_ids:
                self.release_repo.persist_verdict(self.release_gate.get_verdict(verdict_id))
        return receipt.to_dict()

    def promote_calibration_baseline(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload or {}
        min_required = payload.get("min_required_samples")
        receipt = self.release_gate.promote_baseline(
            min_required_samples=int(min_required) if min_required is not None else None
        )
        if receipt.promoted:
            self.release_repo.replace_baselines(list(self.release_gate.list_baselines()))
        return receipt.to_dict()

    def release_evidence(self) -> dict[str, Any]:
        self._synced_release_config_hash()
        return self.release_gate.evidence_snapshot().to_dict()

    def check_release_status(self, evaluation_id: str) -> dict[str, Any]:
        """Re-validate a past verdict against the current calibration state."""
        self._synced_release_config_hash()
        verdict = self.release_gate.check_releasable(evaluation_id)
        self.release_repo.persist_verdict(verdict)
        return verdict.to_dict()

    def evaluate_release(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Adjudicate release admissibility and append a same-basis ledger entry."""
        self._synced_release_config_hash()
        request = ReleaseEvaluationInput.from_payload(payload)
        order_id = str(payload.get("order_id", f"EVAL-{request.evaluation_id}"))
        exp_code = str(payload.get("exp_code", "CALIBRATION_RELEASE"))
        result = self.release_gate.submit_release_evaluation(
            request=request,
            ledger=self.ledger,
            order_id=order_id,
            exp_code=exp_code,
        )
        self.release_repo.persist_verdict(
            self.release_gate.get_verdict(request.evaluation_id)
        )
        return result

    def run_demo_workflow(self) -> dict[str, Any]:
        """Execute end-to-end sample workflow using bundled dirty intake & telemetry feeds."""
        root = default_repo_root()
        orders = json.loads((root / "sample_data" / "dirty_intake_orders.json").read_text(encoding="utf-8"))
        telem = json.loads((root / "sample_data" / "retest_telemetry_feed.json").read_text(encoding="utf-8"))
        cohorts = json.loads((root / "sample_data" / "calib_eval_cohorts.json").read_text(encoding="utf-8"))

        dispatches = [
            self.dispatch_order(orders[0], observed_retest_rate=0.032, logits=(3.6, 0.2, -1.4)),
            self.dispatch_order(orders[1], observed_retest_rate=0.041, logits=(3.1, 0.1, -0.9)),
            self.dispatch_order(orders[2], observed_retest_rate=0.124, logits=(0.04, -0.02, 0.01), auto_trip_registry=True),
        ]
        srm_report = self.srm_probe.run_probe(
            cohort_id=str(telem["cohort_id"]),
            expected_ratios=telem["expected_ratios"],
            observed_counts=telem["observed_counts"],
            telemetry_series=telem["retest_drift_offset_series"],
        )
        healthy = cohorts["healthy_cohort"]
        uplift = self.uplift_eval.evaluate(
            cohort_name=healthy["cohort_name"],
            treatment_records=[CohortObservation.from_payload(r) for r in healthy["treatment_records"]],
            control_records=[CohortObservation.from_payload(r) for r in healthy["control_records"]],
        )
        guard_probe = self.guard_eval.run_probe(GuardProbeConfig())
        export_path = self.export_dir / "demo_ledger_export.json"
        export_receipt = self.ledger.export_atomic_json(export_path)
        return {
            "storage": self.storage.health_snapshot().to_dict(),
            "dispatches": dispatches,
            "srm_probe": srm_report.to_dict(),
            "uplift_eval": uplift.to_dict(),
            "guard_probe": guard_probe.to_dict(),
            "ledger_export": export_receipt.to_dict(),
        }

    def run_degraded_workflow(self) -> dict[str, Any]:
        """Demonstrate blocker-file SQLite fallback + OOD/retest breaker rollback + audit verification."""
        with tempfile.TemporaryDirectory(prefix="lab_calib_degraded_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            blocker = tmp_root / "blocker_file"
            blocker.write_text("regular file blocking sqlite mkdir", encoding="utf-8")
            degraded_pipeline = CalibrationPipeline(
                db_path=blocker / "nested.sqlite3",
                export_dir=tmp_root / "exports",
            )
            breach_dispatch = degraded_pipeline.dispatch_order(
                {
                    "order_id": "ORD-DEGRADED-01",
                    "clerk_id": "CLK-01",
                    "instrument_tag": "INS-OOD-99",
                    "raw_scope_text": "\ufeff热工校准 0.05级 ISO17025",
                    "requested_at": "2026-12-06T08:00:00Z",
                    "urgency_tier": "EMERGENCY",
                    "telemetry_features": [4.2, -3.1, 2.7],
                },
                observed_retest_rate=0.145,
                logits=(0.05, -0.02, 0.01),
                auto_trip_registry=True,
            )
            audit = degraded_pipeline.ledger.verify_chain()
            return {
                "storage": degraded_pipeline.storage.health_snapshot().to_dict(),
                "breach_dispatch": breach_dispatch,
                "chain_audit": audit.to_dict(),
            }
