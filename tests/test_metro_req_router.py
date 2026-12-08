"""Unit tests for metro_req_router sanitization, ISO-17025 parsing, UTC windows, and SHA-256 routing."""

from __future__ import annotations

import unittest

from lab_calib_ab.metro_req_router import (
    ExperimentWindowSpec,
    IntakeOrder,
    MetrologyRequestRouter,
    normalize_utc_epoch,
    sanitize_metrology_text,
)


class TestMetroReqRouter(unittest.TestCase):
    def setUp(self) -> None:
        self.router = MetrologyRequestRouter(routing_salt="test-salt-7521", slot_count=10000)

    def test_sanitizes_bom_zero_width_and_fullwidth_scope(self) -> None:
        dirty = "\ufeff\u3000热工校准\u200b　ＩＳＯ１７０２５　０．１级\u200d"
        cleaned = sanitize_metrology_text(dirty)
        self.assertEqual(cleaned, "热工校准 ISO17025 0.1级")

        order = IntakeOrder.from_payload(
            {
                "order_id": "\ufeffORD-100\u200b",
                "clerk_id": "CLK-01",
                "instrument_tag": "INS-TH-\u200c22",
                "raw_scope_text": dirty,
                "requested_at": "2026-12-06T12:00:00+08:00",
                "urgency_tier": "expedited",
            }
        )
        self.assertEqual(order.order_id, "ORD-100")
        self.assertEqual(order.instrument_tag, "INS-TH-22")
        self.assertEqual(order.urgency_tier, "EXPEDITED")

    def test_parses_iso17025_disciplines_and_uncertainty_classes(self) -> None:
        therm = self.router.parse_iso17025_scope("热工校准 ISO-17025 0.05级 热电偶")
        self.assertEqual(therm.discipline_code, "THERM")
        self.assertEqual(therm.accreditation_std, "ISO17025")
        self.assertEqual(therm.uncertainty_class, "CLASS_005")
        self.assertEqual(therm.uncertainty_ppm, 50.0)

        elec = self.router.parse_iso17025_scope("电磁计量 CMC_002 标准源 CNAS-CL01")
        self.assertEqual(elec.discipline_code, "ELEC")
        self.assertEqual(elec.accreditation_std, "CNAS-CL01")
        self.assertEqual(elec.uncertainty_class, "CMC_002")

    def test_half_open_utc_window_and_overlap_detection(self) -> None:
        # +08:00 timestamp 18:00:00 equals 10:00:00Z
        self.assertEqual(
            normalize_utc_epoch("2026-12-06T18:00:00+08:00"),
            normalize_utc_epoch("2026-12-06T10:00:00Z"),
        )
        spec_a = ExperimentWindowSpec(
            exp_code="EXP_A",
            layer_id="layer_1",
            mutex_domain="dom_core",
            priority_rank=10,
            traffic_weight=0.5,
            treatment_arm="arm_a",
            start_utc="2026-12-06T08:00:00Z",
            end_utc="2026-12-06T10:00:00Z",
            bucket_low=0,
            bucket_high=10000,
        )
        spec_b = ExperimentWindowSpec(
            exp_code="EXP_B",
            layer_id="layer_2",
            mutex_domain="dom_core",
            priority_rank=20,
            traffic_weight=0.5,
            treatment_arm="arm_b",
            start_utc="2026-12-06T17:30:00+08:00",  # 09:30:00Z -> overlaps [09:30, 10:00)
            end_utc="2026-12-06T11:00:00Z",
            bucket_low=0,
            bucket_high=10000,
        )
        # Half-open boundary checks: included at start, excluded at exact end
        self.assertTrue(spec_a.contains_epoch(normalize_utc_epoch("2026-12-06T08:00:00Z")))
        self.assertFalse(spec_a.contains_epoch(normalize_utc_epoch("2026-12-06T10:00:00Z")))

        overlaps = self.router.detect_window_overlaps([spec_a, spec_b])
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0].mutex_domain, "dom_core")
        self.assertEqual(overlaps[0].overlap_start_epoch, normalize_utc_epoch("2026-12-06T09:30:00Z"))
        self.assertEqual(overlaps[0].overlap_end_epoch, normalize_utc_epoch("2026-12-06T10:00:00Z"))

    def test_touching_adjacent_windows_not_flagged_as_overlap(self) -> None:
        first = ExperimentWindowSpec(
            exp_code="EXP_EARLY",
            layer_id="l1",
            mutex_domain="dom_seq",
            priority_rank=10,
            traffic_weight=0.5,
            treatment_arm="arm_1",
            start_utc="2026-12-06T00:00:00Z",
            end_utc="2026-12-06T06:00:00Z",
            bucket_low=0,
            bucket_high=5000,
        )
        second = ExperimentWindowSpec(
            exp_code="EXP_LATE",
            layer_id="l2",
            mutex_domain="dom_seq",
            priority_rank=10,
            traffic_weight=0.5,
            treatment_arm="arm_2",
            start_utc="2026-12-06T06:00:00Z",
            end_utc="2026-12-06T12:00:00Z",
            bucket_low=0,
            bucket_high=5000,
        )
        self.assertEqual(self.router.detect_window_overlaps([first, second]), [])

    def test_sha256_salted_bucketing_deterministic_and_layer_independent(self) -> None:
        b1 = self.router.compute_bucket("CLK-1:INS-1:THERM", "layer_slot_ranker")
        b2 = self.router.compute_bucket("CLK-1:INS-1:THERM", "layer_slot_ranker")
        self.assertEqual(b1, b2)
        self.assertTrue(0 <= b1 < 10000)

        order = IntakeOrder.from_payload(
            {
                "order_id": "ORD-202",
                "clerk_id": "CLK-1",
                "instrument_tag": "INS-1",
                "raw_scope_text": "热工校准 0.1级",
                "requested_at": "2026-12-06T08:30:00Z",
            }
        )
        active = ExperimentWindowSpec(
            exp_code="EXP_FULL",
            layer_id="layer_slot_ranker",
            mutex_domain="dom_a",
            priority_rank=1,
            traffic_weight=1.0,
            treatment_arm="arm_full",
            start_utc="2026-12-06T00:00:00Z",
            end_utc="2026-12-06T12:00:00Z",
            bucket_low=0,
            bucket_high=10000,
        )
        decision = self.router.route_order(order, [active])
        self.assertEqual(len(decision.eligible_experiments), 1)
        self.assertEqual(decision.eligible_experiments[0].exp_code, "EXP_FULL")

    def test_rejects_inverted_window_and_bad_timestamp(self) -> None:
        inverted = ExperimentWindowSpec(
            exp_code="EXP_BAD",
            layer_id="l1",
            mutex_domain="dom",
            priority_rank=1,
            traffic_weight=0.5,
            treatment_arm="arm",
            start_utc="2026-12-06T10:00:00Z",
            end_utc="2026-12-06T09:00:00Z",
            bucket_low=0,
            bucket_high=5000,
        )
        with self.assertRaises(ValueError):
            inverted.bounds_epoch()
        with self.assertRaises(ValueError):
            normalize_utc_epoch("not-a-timestamp")


if __name__ == "__main__":
    unittest.main()
