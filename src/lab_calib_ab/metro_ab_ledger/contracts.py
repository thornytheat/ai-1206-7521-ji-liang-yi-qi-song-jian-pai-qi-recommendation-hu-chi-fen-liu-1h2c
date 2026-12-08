"""Contracts and digest calculation for the hash-chained A/B assignment ledger."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

GENESIS_CHAIN_DIGEST = "0" * 64


def compute_chain_digest(
    event_type: str,
    order_id: str,
    exp_code: str,
    assigned_arm: str,
    config_hash: str,
    payload_json: str,
    prev_digest: str,
) -> str:
    """Compute canonical SHA-256 entry digest linking the previous chain digest."""
    body = json.dumps(
        {
            "event_type": event_type,
            "order_id": order_id,
            "exp_code": exp_code,
            "assigned_arm": assigned_arm,
            "config_hash": config_hash,
            "payload_json": payload_json,
            "prev_digest": prev_digest,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class LedgerRecord:
    """Immutable hash-chained entry persisted in calib_audit_chain."""

    seq_id: int
    event_type: str
    order_id: str
    exp_code: str
    assigned_arm: str
    config_hash: str
    payload_json: str
    prev_digest: str
    entry_digest: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_id": self.seq_id,
            "event_type": self.event_type,
            "order_id": self.order_id,
            "exp_code": self.exp_code,
            "assigned_arm": self.assigned_arm,
            "config_hash": self.config_hash,
            "payload": json.loads(self.payload_json),
            "prev_digest": self.prev_digest,
            "entry_digest": self.entry_digest,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class ChainAuditResult:
    """Verification report checking SHA-256 chain continuity across all ledger rows."""

    intact: bool
    record_count: int
    head_digest: str
    broken_seq_ids: tuple[int, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "intact": self.intact,
            "record_count": self.record_count,
            "head_digest": self.head_digest,
            "broken_seq_ids": list(self.broken_seq_ids),
        }


@dataclass(frozen=True, slots=True)
class LedgerSummary:
    """Config-hash-cached summary counts over recorded assignments and breaker trips."""

    config_hash: str
    cache_hit: bool
    total_records: int
    breaker_trip_count: int
    arm_distribution: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "total_records": self.total_records,
            "breaker_trip_count": self.breaker_trip_count,
            "arm_distribution": dict(self.arm_distribution),
        }


@dataclass(frozen=True, slots=True)
class LedgerExportReceipt:
    """Receipt returned after an atomic fsync + os.replace JSON export."""

    output_path: str
    record_count: int
    chain_intact: bool
    bytes_written: int
    head_digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": self.output_path,
            "record_count": self.record_count,
            "chain_intact": self.chain_intact,
            "bytes_written": self.bytes_written,
            "head_digest": self.head_digest,
        }
