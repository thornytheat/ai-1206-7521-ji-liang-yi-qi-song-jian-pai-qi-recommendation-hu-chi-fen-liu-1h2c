"""Unit tests for metro_ab_ledger SHA-256 hash chaining and atomic fsync+os.replace export."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from lab_calib_ab.calib_wal_db import LabWalStorage
from lab_calib_ab.metro_ab_ledger import GENESIS_CHAIN_DIGEST, MetrologyAbLedger


class TestMetroAbLedger(unittest.TestCase):
    def test_hash_chain_links_prev_digest_to_entry_digest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ledger_chain_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "ledger.sqlite3")
            ledger = MetrologyAbLedger(storage=storage, initial_config_hash="cfg-1")
            r1 = ledger.append_event("ASSIGNMENT", "ORD-1", "EXP_A", "arm_v2", "cfg-1", {"bucket": 120})
            r2 = ledger.append_event("BREAKER_TRIP", "ORD-2", "EXP_A", "control_baseline", "cfg-1", {"tripped": True})

            self.assertEqual(r1.prev_digest, GENESIS_CHAIN_DIGEST)
            self.assertEqual(r2.prev_digest, r1.entry_digest)
            audit = ledger.verify_chain()
            self.assertTrue(audit.intact)
            self.assertEqual(audit.record_count, 2)
            self.assertEqual(audit.head_digest, r2.entry_digest)

    def test_tampered_payload_detected_by_verify_chain(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ledger_tamper_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "tamper.sqlite3")
            ledger = MetrologyAbLedger(storage=storage)
            ledger.append_event("ASSIGNMENT", "ORD-1", "EXP_A", "arm_v2", "cfg-1", {"k": 1})
            ledger.append_event("ASSIGNMENT", "ORD-2", "EXP_A", "arm_v2", "cfg-1", {"k": 2})

            with storage.begin_immediate_tx() as conn:
                conn.execute("UPDATE calib_audit_chain SET assigned_arm = 'tampered_arm' WHERE seq_id = 1;")

            audit = ledger.verify_chain()
            self.assertFalse(audit.intact)
            self.assertIn(1, audit.broken_seq_ids)

    def test_atomic_json_export_leaves_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ledger_export_") as tmp_dir:
            tmp_path = Path(tmp_dir)
            storage = LabWalStorage(tmp_path / "export.sqlite3")
            ledger = MetrologyAbLedger(storage=storage)
            ledger.append_event("ASSIGNMENT", "ORD-9", "EXP_A", "arm_v2", "cfg-1", {"scope": "THERM"})

            export_dir = tmp_path / "out"
            dest = export_dir / "ledger.json"
            receipt = ledger.export_atomic_json(dest)

            self.assertTrue(dest.is_file())
            self.assertEqual(receipt.record_count, 1)
            self.assertTrue(receipt.chain_intact)
            self.assertGreater(receipt.bytes_written, 10)
            leftovers = [p.name for p in export_dir.iterdir() if p.name != "ledger.json"]
            self.assertEqual(leftovers, [])
            loaded = json.loads(dest.read_text(encoding="utf-8"))
            self.assertEqual(loaded["chain_audit"]["record_count"], 1)

    def test_ledger_summary_cache_hit_and_invalidation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ledger_sum_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "sum.sqlite3")
            ledger = MetrologyAbLedger(storage=storage, initial_config_hash="cfg-v1")
            ledger.append_event("ASSIGNMENT", "ORD-1", "EXP_A", "arm_a", "cfg-v1", {})
            ledger.append_event("BREAKER_TRIP", "ORD-2", "EXP_A", "control_baseline", "cfg-v1", {})

            s1 = ledger.summarize("cfg-v1")
            self.assertFalse(s1.cache_hit)
            self.assertEqual(s1.breaker_trip_count, 1)
            s2 = ledger.summarize("cfg-v1")
            self.assertTrue(s2.cache_hit)

            evicted = ledger.invalidate_cache("cfg-v2")
            self.assertEqual(evicted, 1)
            s3 = ledger.summarize()
            self.assertFalse(s3.cache_hit)
            self.assertEqual(s3.config_hash, "cfg-v2")

    def test_pagination_limit_and_offset(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ledger_page_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "page.sqlite3")
            ledger = MetrologyAbLedger(storage=storage)
            for idx in range(5):
                ledger.append_event("ASSIGNMENT", f"ORD-{idx}", "EXP_A", "arm_a", "cfg-1", {"idx": idx})

            page1 = ledger.fetch_records(limit=2, offset=0)
            page2 = ledger.fetch_records(limit=2, offset=2)
            self.assertEqual([r.order_id for r in page1], ["ORD-0", "ORD-1"])
            self.assertEqual([r.order_id for r in page2], ["ORD-2", "ORD-3"])

    def test_empty_ledger_verifies_intact_at_genesis(self) -> None:
        with tempfile.TemporaryDirectory(prefix="ledger_empty_") as tmp_dir:
            storage = LabWalStorage(Path(tmp_dir) / "empty.sqlite3")
            ledger = MetrologyAbLedger(storage=storage)
            audit = ledger.verify_chain()
            self.assertTrue(audit.intact)
            self.assertEqual(audit.record_count, 0)
            self.assertEqual(audit.head_digest, GENESIS_CHAIN_DIGEST)


if __name__ == "__main__":
    unittest.main()
