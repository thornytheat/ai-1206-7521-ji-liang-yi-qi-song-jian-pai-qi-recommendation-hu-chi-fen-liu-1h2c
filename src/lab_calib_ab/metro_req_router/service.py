"""Metrology scope parser, UTC half-open flight window checker, and salted SHA-256 bucketer."""

from __future__ import annotations

import hashlib
import re
from typing import Iterable, Sequence

from lab_calib_ab.metro_req_router.contracts import (
    ExperimentWindowSpec,
    IntakeOrder,
    LayerRoutingDecision,
    MetrologyScopeProfile,
    WindowOverlapConflict,
    normalize_utc_epoch,
    sanitize_metrology_text,
)

_DISCIPLINE_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("THERM", ("热工", "温度", "热电偶", "therm", "temperature", "rtd")),
    ("PRESS", ("压力", "气压", "液压", "力学", "press", "barometer", "gauge")),
    ("ELEC", ("电磁", "电学", "标准源", "万用表", "elec", "voltage", "ohm")),
    ("MASS", ("质量", "天平", "砝码", "mass", "balance", "weight")),
    ("DIMEN", ("几何", "长度", "三坐标", "卡尺", "dimen", "cmm", "length")),
    ("TORQ", ("扭矩", "力矩", "扳手", "torq", "torque")),
    ("FLOW", ("流量", "流速", "水表", "flow", "meter")),
    ("TIMEFREQ", ("时间", "频率", "晶振", "timefreq", "frequency", "oscillator")),
)

_STD_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ISO17025", re.compile(r"ISO[\s\-/]*17025", re.I)),
    ("CNAS-CL01", re.compile(r"CNAS[\s\-]*CL01", re.I)),
    ("JJG", re.compile(r"\bJJG\b", re.I)),
    ("JJF", re.compile(r"\bJJF\b", re.I)),
)

_UNCERTAINTY_RULES: tuple[tuple[str, float, re.Pattern[str]], ...] = (
    ("CMC_002", 20.0, re.compile(r"CMC[_\s\-]*0*02|0\.02\s*级", re.I)),
    ("CLASS_005", 50.0, re.compile(r"CLASS[_\s\-]*0*05|0\.05\s*级", re.I)),
    ("CLASS_01", 100.0, re.compile(r"CLASS[_\s\-]*0*1|0\.1\s*级", re.I)),
    ("CLASS_02", 200.0, re.compile(r"CLASS[_\s\-]*0*2|0\.2\s*级", re.I)),
    ("CLASS_05", 500.0, re.compile(r"CLASS[_\s\-]*0*5|0\.5\s*级", re.I)),
    ("CLASS_10", 1000.0, re.compile(r"CLASS[_\s\-]*1\.?0|1\.0\s*级", re.I)),
)


class MetrologyRequestRouter:
    """Deterministic SHA-256 router for calibration intake orders across mutex layers."""

    def __init__(self, routing_salt: str = "metrology-ab-salt-2026", slot_count: int = 10000) -> None:
        if slot_count <= 0:
            raise ValueError("slot_count must be positive")
        self.routing_salt = routing_salt
        self.slot_count = slot_count

    def parse_iso17025_scope(self, raw_scope_text: str) -> MetrologyScopeProfile:
        """Sanitize intake scope description and map to ISO-17025 discipline & uncertainty tier."""
        cleaned = sanitize_metrology_text(raw_scope_text)
        lowered = cleaned.lower()

        discipline = "GENERAL_METRO"
        for code, tokens in _DISCIPLINE_KEYWORDS:
            if any(tok in lowered for tok in tokens):
                discipline = code
                break

        std_name = "ISO17025"
        for candidate_std, pat in _STD_PATTERNS:
            if pat.search(cleaned):
                std_name = candidate_std
                break

        unc_class = "CLASS_05"
        unc_ppm = 500.0
        for cls_name, ppm_val, pat in _UNCERTAINTY_RULES:
            if pat.search(cleaned):
                unc_class = cls_name
                unc_ppm = ppm_val
                break

        return MetrologyScopeProfile(
            discipline_code=discipline,
            accreditation_std=std_name,
            uncertainty_class=unc_class,
            uncertainty_ppm=unc_ppm,
            normalized_text=cleaned,
        )

    def compute_bucket(self, routing_key: str, layer_id: str) -> int:
        """Hash (salt, routing_key, layer_id) using SHA-256 into [0, slot_count)."""
        material = f"{self.routing_salt}|{routing_key}|{layer_id}".encode("utf-8")
        digest = hashlib.sha256(material).digest()
        uint_val = int.from_bytes(digest[:8], byteorder="big", signed=False)
        return uint_val % self.slot_count

    def detect_window_overlaps(
        self,
        experiments: Sequence[ExperimentWindowSpec],
    ) -> list[WindowOverlapConflict]:
        """Find pairwise overlapping [start, end) flight windows within each mutex domain."""
        by_domain: dict[str, list[tuple[ExperimentWindowSpec, int, int]]] = {}
        for exp in experiments:
            if exp.status not in {"ACTIVE", "PAUSED"}:
                continue
            s_ep, e_ep = exp.bounds_epoch()
            by_domain.setdefault(exp.mutex_domain, []).append((exp, s_ep, e_ep))

        conflicts: list[WindowOverlapConflict] = []
        for domain, entries in sorted(by_domain.items()):
            ordered = sorted(entries, key=lambda item: (item[1], item[2], item[0].exp_code))
            for idx in range(len(ordered)):
                exp_a, s_a, e_a = ordered[idx]
                for jdx in range(idx + 1, len(ordered)):
                    exp_b, s_b, e_b = ordered[jdx]
                    ov_start = max(s_a, s_b)
                    ov_end = min(e_a, e_b)
                    if ov_start < ov_end:
                        conflicts.append(
                            WindowOverlapConflict(
                                mutex_domain=domain,
                                first_exp=exp_a.exp_code,
                                second_exp=exp_b.exp_code,
                                overlap_start_epoch=ov_start,
                                overlap_end_epoch=ov_end,
                            )
                        )
        return conflicts

    def route_order(
        self,
        order: IntakeOrder,
        experiments: Iterable[ExperimentWindowSpec],
    ) -> LayerRoutingDecision:
        """Evaluate window eligibility, bucket membership, and domain overlaps for an order."""
        exp_list = list(experiments)
        req_epoch = normalize_utc_epoch(order.requested_at)
        scope = self.parse_iso17025_scope(order.raw_scope_text)
        routing_key = f"{order.clerk_id}:{order.instrument_tag}:{scope.discipline_code}"

        overlaps = tuple(self.detect_window_overlaps(exp_list))
        layers = sorted({exp.layer_id for exp in exp_list})
        buckets = {layer: self.compute_bucket(routing_key, layer) for layer in layers}

        eligible: list[ExperimentWindowSpec] = []
        for exp in exp_list:
            if exp.status != "ACTIVE":
                continue
            if not exp.contains_epoch(req_epoch):
                continue
            bucket = buckets[exp.layer_id]
            if exp.bucket_low <= bucket < exp.bucket_high:
                eligible.append(exp)

        return LayerRoutingDecision(
            order_id=order.order_id,
            routing_key=routing_key,
            request_epoch=req_epoch,
            scope_profile=scope,
            bucket_by_layer=buckets,
            eligible_experiments=tuple(eligible),
            window_overlaps=overlaps,
        )
