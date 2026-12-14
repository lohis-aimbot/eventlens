"""Deterministic intraday event runtime and single-process automated Shadow loop."""

import asyncio
import inspect
import json
import logging
import re
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Protocol
from uuid import uuid4

from pydantic import Field

from .contracts import (
    AgentContext,
    AgentDecision,
    AuditRecord,
    Contract,
    Event,
    ExecutionReceipt,
    Identifier,
    MarketSnapshot,
    MemorySnapshot,
    PortfolioSnapshot,
    ReviewConditionEvaluation,
    ReviewContext,
    RiskAssessment,
    Thesis,
)
from .memory import ThesisMemory
from .observer import Basis, CaptureError, ObserverStore, evaluate_observer_stream_health
from .quotes import (
    QuoteStore,
    build_market_snapshot,
    classify_fx_session,
    is_fx_weekend_closed,
    validate_market_quote,
)
from .sources.events import EventFilter
from .trading.agent import (
    QuoteUnavailableForDecisionError,
    SinglePassTradingAgent,
    TradingAgent,
)
from .trading.execution import (
    APPLICATION_ID,
    ShadowExecutor,
    ShadowFill,
    SQLiteShadowLedger,
    build_shadow_audit_metrics,
)
from .trading.portfolio import (
    DeterministicTargetValidator,
    PortfolioState,
    classify_exposure_change,
)
from .trading.risk import DeterministicHardRiskEngine, trading_day_window

logger = logging.getLogger(__name__)

CycleStatus = Literal[
    "filtered_out",
    "awaiting_market_quote",
    "expired",
    "reasoning_failed",
    "no_target",
    "target_rejected",
    "risk_rejected",
    "shadow_recorded",
    "shadow_rejected",
    "recovery_expired",
    "recovery_abandoned",
]


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("Runtime requires timezone-aware timestamps")
    return value.astimezone(UTC)


_STRUCTURED_PRICE_RULE_RE = re.compile(
    r"^\s*(EUR/USD|EURUSD)\s*(?:(mid|bid|ask)\s*)?(>=|<=|>|<)\s*(\d+(?:\.\d+)?)\s*$",
    re.IGNORECASE,
)


class PriceTriggerCondition(Contract):
    """Unambiguous structured EUR/USD price trigger; prose conditions never become this type."""

    instrument: Identifier = "EUR/USD"
    reference: Literal["mid", "bid", "ask"] = "mid"
    operator: Literal[">=", "<=", ">", "<"]
    level: Decimal = Field(gt=0)

    def matches(self, *, bid: Decimal, ask: Decimal, mid: Decimal) -> tuple[bool, Decimal]:
        observed = mid if self.reference == "mid" else (bid if self.reference == "bid" else ask)
        if self.operator == ">=":
            return observed >= self.level, observed
        if self.operator == "<=":
            return observed <= self.level, observed
        if self.operator == ">":
            return observed > self.level, observed
        return observed < self.level, observed


class ConditionParseResult(Contract):
    raw_condition: str
    executable: bool
    status: Literal["executable_price_rule", "unexecutable_natural_language"]
    condition: PriceTriggerCondition | None = None
    detail: str


def parse_invalidation_condition(raw: str) -> ConditionParseResult:
    """Strictly separate single-clause EUR/USD price comparisons from natural-language conditions."""
    if not raw or not raw.strip():
        return ConditionParseResult(
            raw_condition=raw,
            executable=False,
            status="unexecutable_natural_language",
            condition=None,
            detail="Empty condition cannot be executed as a structured price rule.",
        )
    match = _STRUCTURED_PRICE_RULE_RE.match(raw)
    if match is None:
        return ConditionParseResult(
            raw_condition=raw,
            executable=False,
            status="unexecutable_natural_language",
            condition=None,
            detail="Natural-language or unsupported multi-clause/instrument condition; not auto-executable.",
        )
    raw_ref = (match.group(2) or "mid").lower()
    ref: Literal["mid", "bid", "ask"] = (
        "bid" if raw_ref == "bid" else ("ask" if raw_ref == "ask" else "mid")
    )
    raw_op = match.group(3)
    op: Literal[">=", "<=", ">", "<"] = (
        ">=" if raw_op == ">=" else ("<=" if raw_op == "<=" else (">" if raw_op == ">" else "<"))
    )
    level = Decimal(match.group(4))
    if level <= Decimal("0"):
        return ConditionParseResult(
            raw_condition=raw,
            executable=False,
            status="unexecutable_natural_language",
            condition=None,
            detail="Non-positive price level is not executable.",
        )
    cond = PriceTriggerCondition(
        instrument="EUR/USD",
        reference=ref,
        operator=op,
        level=level,
    )
    return ConditionParseResult(
        raw_condition=raw,
        executable=True,
        status="executable_price_rule",
        condition=cond,
        detail=f"Executable structured rule: EUR/USD {ref} {op} {level}",
    )


class ReviewPolicy(Contract):
    """Operator-controlled policy for stateful thesis re-evaluation with dedup, cooldown, and call budgets."""

    enabled: bool = False
    enable_review_at: bool = True
    enable_price_conditions: bool = True
    periodic_review_seconds: float | None = Field(default=None, gt=0)
    breakout_excursion_pips: Decimal | None = Field(default=None, gt=0)
    structured_price_rules: tuple[str, ...] = ()
    cooldown_seconds: float = Field(default=120.0, ge=0)
    max_reviews_per_thesis: int = Field(default=3, ge=1)
    max_total_review_calls: int = Field(default=10, ge=1)
    breakout_only_when_positioned: bool = True


class AuditSink(Protocol):
    async def append(self, record: AuditRecord) -> None:
        """Append structured lifecycle records; exclude credentials and secret prompts."""
        ...


class InMemoryAuditSink:
    """In-memory audit trail for deterministic runtime verification."""

    def __init__(self) -> None:
        self.records: list[AuditRecord] = []

    async def append(self, record: AuditRecord) -> None:
        self.records.append(AuditRecord.model_validate_json(record.model_dump_json()))


class SQLiteRuntimeStore:
    """Durable event lifecycle state machine, audit log, and runner control table."""

    def __init__(self, path: Path) -> None:
        if str(path) == ":memory:":
            raise ValueError("Use a filesystem path for SQLiteRuntimeStore")
        self.path = path.resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._write_seq = 0
        self.db = sqlite3.connect(self.path, timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        with self._lock, self.db:
            self.db.execute("PRAGMA busy_timeout=15000")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA foreign_keys=ON")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS runtime_events (
                    event_id TEXT PRIMARY KEY,
                    source_reference TEXT NOT NULL,
                    state TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    first_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    context_json TEXT,
                    decision_id TEXT,
                    decision_json TEXT,
                    memory_version INTEGER,
                    assessment_id TEXT,
                    assessment_json TEXT,
                    execution_id TEXT,
                    receipt_json TEXT,
                    input_tokens INTEGER NOT NULL DEFAULT 0,
                    output_tokens INTEGER NOT NULL DEFAULT 0,
                    receipt_to_decision_ms INTEGER,
                    receipt_to_fill_ms INTEGER
                );
                CREATE TABLE IF NOT EXISTS runtime_audit_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    audit_id TEXT NOT NULL UNIQUE,
                    occurred_at TEXT NOT NULL,
                    component TEXT NOT NULL,
                    event_id TEXT,
                    decision_id TEXT,
                    outcome TEXT NOT NULL,
                    detail TEXT NOT NULL,
                    record_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shadow_runner_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    status TEXT NOT NULL,
                    started_at TEXT,
                    stopped_at TEXT,
                    heartbeat_at TEXT,
                    duration_seconds REAL,
                    stop_requested INTEGER NOT NULL DEFAULT 0,
                    stop_reason TEXT,
                    summary_json TEXT
                );
                CREATE TABLE IF NOT EXISTS runtime_event_bundles (
                    member_event_id TEXT PRIMARY KEY,
                    bundle_event_id TEXT NOT NULL,
                    source_reference TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    bound_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_runtime_bundle_members
                    ON runtime_event_bundles(bundle_event_id);
                CREATE TABLE IF NOT EXISTS runtime_reviews (
                    review_id TEXT PRIMARY KEY,
                    dedup_key TEXT NOT NULL UNIQUE,
                    trigger_kind TEXT NOT NULL,
                    trigger_detail TEXT NOT NULL,
                    thesis_id TEXT NOT NULL,
                    thesis_revision INTEGER NOT NULL,
                    origin_event_id TEXT NOT NULL,
                    origin_source_timestamp TEXT,
                    origin_received_timestamp TEXT NOT NULL,
                    origin_event_age_seconds REAL NOT NULL,
                    triggered_at TEXT NOT NULL,
                    market_snapshot_id TEXT NOT NULL,
                    market_mid TEXT NOT NULL,
                    condition_evaluations_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    decision_id TEXT,
                    model_version TEXT,
                    portfolio_action TEXT,
                    outcome_reason TEXT,
                    updated_at TEXT NOT NULL
                );
                """
            )
            runner_cols = {
                r["name"]
                for r in self.db.execute("PRAGMA table_info(shadow_runner_state)").fetchall()
            }
            if runner_cols and "stop_reason" not in runner_cols:
                self.db.execute("ALTER TABLE shadow_runner_state ADD COLUMN stop_reason TEXT")
            # Migrate legacy retryable review rows that lacked the ':failed:' dedup suffix
            # so `has_review_dedup_key` and `record_review_started` can never deadlock on UNIQUE(dedup_key).
            self.db.execute(
                """UPDATE runtime_reviews
                SET dedup_key = dedup_key || ':failed:' || review_id
                WHERE state IN ('reasoning_failed', 'expired', 'awaiting_market_quote')
                  AND dedup_key NOT LIKE '%:failed:%'"""
            )
            row = self.db.execute("SELECT 1 FROM shadow_runner_state WHERE id=1").fetchone()
            if row is None:
                self.db.execute(
                    "INSERT INTO shadow_runner_state VALUES (1, 'idle', NULL, NULL, NULL, NULL, 0, NULL, NULL)"
                )
            self.db.execute(f"PRAGMA application_id={APPLICATION_ID}")

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def append_audit(self, record: AuditRecord) -> None:
        with self._lock, self.db:
            self.db.execute(
                """INSERT OR IGNORE INTO runtime_audit_log
                (audit_id, occurred_at, component, event_id, decision_id, outcome, detail, record_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    record.audit_id,
                    record.occurred_at.isoformat(),
                    record.component,
                    record.event_id,
                    record.decision_id,
                    record.outcome,
                    record.detail,
                    record.model_dump_json(),
                ),
            )

    def get_event_state(self, event_id: str) -> sqlite3.Row | None:
        with self._lock:
            row = self.db.execute(
                "SELECT * FROM runtime_events WHERE event_id=?", (event_id,)
            ).fetchone()
            return row if isinstance(row, sqlite3.Row) else None

    def upsert_event_state(
        self,
        *,
        event_id: str,
        source_reference: str,
        received_at: datetime,
        now: datetime,
        state: str,
        reason: str,
        increment_attempts: bool = False,
        context_json: str | None = None,
        decision_id: str | None = None,
        decision_json: str | None = None,
        memory_version: int | None = None,
        assessment_id: str | None = None,
        assessment_json: str | None = None,
        execution_id: str | None = None,
        receipt_json: str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        receipt_to_decision_ms: int | None = None,
        receipt_to_fill_ms: int | None = None,
    ) -> None:
        with self._lock, self.db:
            existing = self.db.execute(
                "SELECT * FROM runtime_events WHERE event_id=?", (event_id,)
            ).fetchone()
            if existing is None:
                attempts = 1 if increment_attempts else 0
                self.db.execute(
                    """INSERT INTO runtime_events VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )""",
                    (
                        event_id,
                        source_reference,
                        state,
                        reason,
                        attempts,
                        now.isoformat(),
                        now.isoformat(),
                        received_at.isoformat(),
                        context_json,
                        decision_id,
                        decision_json,
                        memory_version,
                        assessment_id,
                        assessment_json,
                        execution_id,
                        receipt_json,
                        input_tokens or 0,
                        output_tokens or 0,
                        receipt_to_decision_ms,
                        receipt_to_fill_ms,
                    ),
                )
            else:
                attempts = int(existing["attempts"]) + (1 if increment_attempts else 0)
                self.db.execute(
                    """UPDATE runtime_events
                    SET state=?, reason=?, attempts=?, updated_at=?,
                        context_json=COALESCE(?, context_json),
                        decision_id=COALESCE(?, decision_id),
                        decision_json=COALESCE(?, decision_json),
                        memory_version=COALESCE(?, memory_version),
                        assessment_id=COALESCE(?, assessment_id),
                        assessment_json=COALESCE(?, assessment_json),
                        execution_id=COALESCE(?, execution_id),
                        receipt_json=COALESCE(?, receipt_json),
                        input_tokens=CASE WHEN ? IS NOT NULL THEN ? ELSE input_tokens END,
                        output_tokens=CASE WHEN ? IS NOT NULL THEN ? ELSE output_tokens END,
                        receipt_to_decision_ms=COALESCE(?, receipt_to_decision_ms),
                        receipt_to_fill_ms=COALESCE(?, receipt_to_fill_ms)
                    WHERE event_id=?""",
                    (
                        state,
                        reason,
                        attempts,
                        now.isoformat(),
                        context_json,
                        decision_id,
                        decision_json,
                        memory_version,
                        assessment_id,
                        assessment_json,
                        execution_id,
                        receipt_json,
                        input_tokens,
                        input_tokens,
                        output_tokens,
                        output_tokens,
                        receipt_to_decision_ms,
                        receipt_to_fill_ms,
                        event_id,
                    ),
                )
            self._write_seq += 1

    def event_state_marker(self) -> tuple[int, int]:
        """Return an O(1) marker tracking writes to runtime event/bundle state."""
        with self._lock:
            dv = int(self.db.execute("PRAGMA data_version").fetchone()[0])
            return (self._write_seq, dv)

    def mark_fill_completed(self, fill: ShadowFill) -> None:
        if fill.execution_id is None:
            return
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT * FROM runtime_events WHERE execution_id=?", (fill.execution_id,)
            ).fetchone()
            if row is None:
                return
            received_at = datetime.fromisoformat(row["received_at"])
            lag_ms = max(0, int((fill.filled_at - received_at).total_seconds() * 1000))
            self.db.execute(
                """UPDATE runtime_events
                SET state='completed', reason='shadow_target_filled', updated_at=?, receipt_to_fill_ms=?
                WHERE event_id=?""",
                (fill.filled_at.isoformat(), lag_ms, row["event_id"]),
            )
            self._write_seq += 1

    def mark_order_cancelled(self, execution_id: str, reason: str, now: datetime) -> str | None:
        with self._lock, self.db:
            row = self.db.execute(
                "SELECT event_id FROM runtime_events WHERE execution_id=?",
                (execution_id,),
            ).fetchone()
            if row is None:
                return None
            ev_id = str(row["event_id"])
            self.db.execute(
                """UPDATE runtime_events
                SET state='shadow_rejected', reason=?, updated_at=?
                WHERE event_id=? AND state='shadow_recorded'""",
                (reason, _utc(now).isoformat(), ev_id),
            )
            self._write_seq += 1
            return ev_id

    def get_bound_bundle_id(self, member_event_id: str) -> str | None:
        with self._lock:
            row = self.db.execute(
                "SELECT bundle_event_id FROM runtime_event_bundles WHERE member_event_id=?",
                (member_event_id,),
            ).fetchone()
            return str(row["bundle_event_id"]) if row is not None else None

    def bundle_members(self, bundle_event_id: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self.db.execute(
                    """SELECT * FROM runtime_event_bundles
                    WHERE bundle_event_id=?
                    ORDER BY member_event_id""",
                    (bundle_event_id,),
                ).fetchall()
            )

    def bind_bundle_members(
        self,
        *,
        bundle_event: Event,
        members: Sequence[tuple[str, Event]],
        now: datetime,
    ) -> None:
        """Atomically persist stable bundle membership before any model call or execution."""
        now_utc = _utc(now)
        with self._lock, self.db:
            existing_bundle = self.db.execute(
                "SELECT 1 FROM runtime_events WHERE event_id=?",
                (bundle_event.event_id,),
            ).fetchone()
            if existing_bundle is None:
                self.db.execute(
                    """INSERT INTO runtime_events VALUES (
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                    )""",
                    (
                        bundle_event.event_id,
                        bundle_event.source_reference,
                        "received",
                        "bundle_bound",
                        0,
                        now_utc.isoformat(),
                        now_utc.isoformat(),
                        _utc(bundle_event.received_timestamp).isoformat(),
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        0,
                        0,
                        None,
                        None,
                    ),
                )
            for member_id, member_ev in members:
                bound_row = self.db.execute(
                    "SELECT bundle_event_id FROM runtime_event_bundles WHERE member_event_id=?",
                    (member_id,),
                ).fetchone()
                if (
                    bound_row is not None
                    and str(bound_row["bundle_event_id"]) != bundle_event.event_id
                ):
                    raise ValueError(
                        f"Member {member_id} is already bound to {bound_row['bundle_event_id']}"
                    )
                self.db.execute(
                    "INSERT OR IGNORE INTO runtime_event_bundles VALUES (?, ?, ?, ?, ?)",
                    (
                        member_id,
                        bundle_event.event_id,
                        member_ev.source_reference,
                        _utc(member_ev.received_timestamp).isoformat(),
                        now_utc.isoformat(),
                    ),
                )
                existing_member = self.db.execute(
                    "SELECT state FROM runtime_events WHERE event_id=?",
                    (member_id,),
                ).fetchone()
                if existing_member is None:
                    self.db.execute(
                        """INSERT INTO runtime_events VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )""",
                        (
                            member_id,
                            member_ev.source_reference,
                            "bundle_member_pending",
                            f"bound_to:{bundle_event.event_id}",
                            0,
                            now_utc.isoformat(),
                            now_utc.isoformat(),
                            _utc(member_ev.received_timestamp).isoformat(),
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            0,
                            0,
                            None,
                            None,
                        ),
                    )
            self._write_seq += 1

    def finalize_bundle_members(
        self,
        bundle_event_id: str,
        *,
        now: datetime,
        reason_prefix: str = "bundled_into",
    ) -> int:
        """Mark all durably bound constituents of a finished/exhausted bundle as 'bundled'."""
        members = self.bundle_members(bundle_event_id)
        if not members:
            return 0
        now_utc = _utc(now)
        updated = 0
        for row in members:
            member_id = str(row["member_event_id"])
            current = self.get_event_state(member_id)
            if current is not None and current["state"] == "bundled":
                continue
            self.upsert_event_state(
                event_id=member_id,
                source_reference=str(row["source_reference"]),
                received_at=datetime.fromisoformat(str(row["received_at"])),
                now=now_utc,
                state="bundled",
                reason=f"{reason_prefix}:{bundle_event_id}",
            )
            updated += 1
        return updated

    def unfinalized_bundle_ids(self) -> list[str]:
        """Return bundle_event_ids that still have at least one member not marked 'bundled'."""
        with self._lock:
            rows = self.db.execute(
                """SELECT DISTINCT b.bundle_event_id
                FROM runtime_event_bundles b
                LEFT JOIN runtime_events m ON m.event_id = b.member_event_id
                WHERE m.state IS NULL OR m.state != 'bundled'
                ORDER BY b.bound_at"""
            ).fetchall()
            return [str(r["bundle_event_id"]) for r in rows]

    def incomplete_events(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self.db.execute(
                    """SELECT * FROM runtime_events
                    WHERE state IN (
                        'received',
                        'filtered_accepted',
                        'awaiting_market_quote',
                        'reasoning_failed',
                        'memory_committed',
                        'risk_assessed'
                    )
                    ORDER BY first_seen_at"""
                ).fetchall()
            )

    def audit_records_for_event(self, event_id: str) -> tuple[AuditRecord, ...]:
        with self._lock:
            rows = self.db.execute(
                "SELECT record_json FROM runtime_audit_log WHERE event_id=? ORDER BY seq",
                (event_id,),
            ).fetchall()
            return tuple(AuditRecord.model_validate_json(r["record_json"]) for r in rows)

    def request_stop(self, now: datetime, *, reason: str = "runner_stop_requested") -> None:
        with self._lock, self.db:
            self.db.execute(
                "UPDATE shadow_runner_state SET stop_requested=1, stop_reason=COALESCE(stop_reason, ?), heartbeat_at=? WHERE id=1",
                (reason, _utc(now).isoformat()),
            )

    def is_stop_requested(self) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT stop_requested FROM shadow_runner_state WHERE id=1"
            ).fetchone()
            return bool(row and row["stop_requested"])

    def active_stop_reason(self, now: datetime) -> str | None:
        check_now = _utc(now)
        with self._lock:
            row = self.db.execute(
                "SELECT status, started_at, duration_seconds, stop_requested, stop_reason FROM shadow_runner_state WHERE id=1"
            ).fetchone()
            if row is None:
                return None
            if bool(row["stop_requested"]):
                return str(row["stop_reason"] or "runner_stop_requested")
            if row["status"] in ("stopping", "stopped"):
                return str(row["stop_reason"] or "runner_stopped")
            if (
                row["status"] == "running"
                and row["started_at"] is not None
                and row["duration_seconds"] is not None
            ):
                started = _utc(datetime.fromisoformat(row["started_at"]))
                if check_now >= started + timedelta(seconds=float(row["duration_seconds"])):
                    return "runner_duration_expired"
            return None

    def update_runner_state(
        self,
        *,
        status: str,
        now: datetime,
        started_at: datetime | None = None,
        stopped_at: datetime | None = None,
        duration_seconds: float | None = None,
        reset_stop: bool = False,
        stop_reason: str | None = None,
        summary: dict[str, Any] | None = None,
    ) -> None:
        with self._lock, self.db:
            self.db.execute(
                """UPDATE shadow_runner_state
                SET status=CASE
                        WHEN ? = 0 AND (stop_requested = 1 OR status IN ('stopping', 'stopped')) AND ? = 'running'
                        THEN status
                        ELSE ?
                    END,
                    started_at=COALESCE(?, started_at),
                    stopped_at=CASE WHEN ? = 1 THEN NULL ELSE COALESCE(?, stopped_at) END,
                    heartbeat_at=?,
                    duration_seconds=CASE WHEN ? = 1 THEN ? ELSE COALESCE(?, duration_seconds) END,
                    stop_requested=CASE WHEN ? = 1 THEN 0 ELSE stop_requested END,
                    stop_reason=CASE WHEN ? = 1 THEN NULL ELSE COALESCE(?, stop_reason) END,
                    summary_json=COALESCE(?, summary_json)
                WHERE id=1""",
                (
                    1 if reset_stop else 0,
                    status,
                    status,
                    _utc(started_at).isoformat() if started_at else None,
                    1 if reset_stop else 0,
                    _utc(stopped_at).isoformat() if stopped_at else None,
                    _utc(now).isoformat(),
                    1 if reset_stop else 0,
                    duration_seconds,
                    duration_seconds,
                    1 if reset_stop else 0,
                    1 if reset_stop else 0,
                    stop_reason,
                    json.dumps(summary, ensure_ascii=False) if summary is not None else None,
                ),
            )

    def count_llm_calls_since(self, since_utc: datetime) -> int:
        cutoff = _utc(since_utc).isoformat()
        with self._lock:
            row = self.db.execute(
                """SELECT COUNT(*) AS cnt FROM runtime_audit_log
                WHERE component='agent'
                  AND outcome IN ('agent_decided', 'reasoning_failed')
                  AND occurred_at >= ?""",
                (cutoff,),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def runner_status(self) -> dict[str, Any]:
        with self._lock:
            row = self.db.execute("SELECT * FROM shadow_runner_state WHERE id=1").fetchone()
            if row is None:
                return {"status": "idle"}
            data = dict(row)
            if data.get("summary_json"):
                data["summary"] = json.loads(data.pop("summary_json"))
            else:
                data.pop("summary_json", None)
                data["summary"] = None
            return data

    def summary_report(self) -> dict[str, Any]:
        with self._lock:
            events = [
                dict(r)
                for r in self.db.execute(
                    "SELECT event_id, source_reference, state, reason, attempts, first_seen_at, updated_at, received_at, decision_id, memory_version, assessment_id, execution_id, input_tokens, output_tokens, receipt_to_decision_ms, receipt_to_fill_ms FROM runtime_events ORDER BY first_seen_at"
                ).fetchall()
            ]
            state_counts: dict[str, int] = {}
            reason_counts: dict[str, int] = {}
            decision_lags: list[int] = []
            fill_lags: list[int] = []
            total_input_tokens = 0
            total_output_tokens = 0
            model_calls = 0
            for ev in events:
                state_counts[ev["state"]] = state_counts.get(ev["state"], 0) + 1
                reason_counts[ev["reason"]] = reason_counts.get(ev["reason"], 0) + 1
                total_input_tokens += int(ev["input_tokens"] or 0)
                total_output_tokens += int(ev["output_tokens"] or 0)
                if ev["decision_id"] is not None:
                    model_calls += 1
                if ev["receipt_to_decision_ms"] is not None:
                    decision_lags.append(int(ev["receipt_to_decision_ms"]))
                if ev["receipt_to_fill_ms"] is not None:
                    fill_lags.append(int(ev["receipt_to_fill_ms"]))
            audits = [
                json.loads(r["record_json"])
                for r in self.db.execute(
                    "SELECT record_json FROM runtime_audit_log ORDER BY seq"
                ).fetchall()
            ]
            reviews = self.list_reviews()
            return {
                "runner": self.runner_status(),
                "event_count": len(events),
                "state_counts": state_counts,
                "reason_counts": reason_counts,
                "model_calls": model_calls,
                "total_input_tokens": total_input_tokens,
                "total_output_tokens": total_output_tokens,
                "latency_summary": {
                    "receipt_to_decision_samples": len(decision_lags),
                    "receipt_to_decision_ms": decision_lags,
                    "receipt_to_fill_samples": len(fill_lags),
                    "receipt_to_fill_ms": fill_lags,
                },
                "events": events,
                "review_count": len(reviews),
                "reviews": reviews,
                "audit_count": len(audits),
                "audit_records": audits,
            }

    def has_review_dedup_key(self, dedup_key: str) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM runtime_reviews WHERE dedup_key=? AND state NOT IN ('reasoning_failed', 'expired', 'awaiting_market_quote')",
                (dedup_key,),
            ).fetchone()
            return row is not None

    def count_reviews(
        self,
        *,
        thesis_id: str | None = None,
        since: datetime | None = None,
    ) -> int:
        with self._lock:
            if thesis_id is None and since is None:
                row = self.db.execute("SELECT COUNT(*) AS cnt FROM runtime_reviews").fetchone()
            elif thesis_id is None and since is not None:
                row = self.db.execute(
                    "SELECT COUNT(*) AS cnt FROM runtime_reviews WHERE triggered_at >= ?",
                    (_utc(since).isoformat(),),
                ).fetchone()
            elif since is None:
                row = self.db.execute(
                    "SELECT COUNT(*) AS cnt FROM runtime_reviews WHERE thesis_id=?",
                    (thesis_id,),
                ).fetchone()
            else:
                row = self.db.execute(
                    "SELECT COUNT(*) AS cnt FROM runtime_reviews WHERE thesis_id=? AND triggered_at >= ?",
                    (thesis_id, _utc(since).isoformat()),
                ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def last_review_triggered_at(self, *, thesis_id: str | None = None) -> datetime | None:
        with self._lock:
            if thesis_id is None:
                row = self.db.execute(
                    "SELECT triggered_at FROM runtime_reviews ORDER BY triggered_at DESC LIMIT 1"
                ).fetchone()
            else:
                row = self.db.execute(
                    "SELECT triggered_at FROM runtime_reviews WHERE thesis_id=? ORDER BY triggered_at DESC LIMIT 1",
                    (thesis_id,),
                ).fetchone()
            if row is None or not row["triggered_at"]:
                return None
            return _utc(datetime.fromisoformat(str(row["triggered_at"])))

    def record_review_started(
        self,
        *,
        review_id: str,
        dedup_key: str,
        review_context: ReviewContext,
        market_snapshot_id: str,
        market_mid: Decimal,
        now: datetime,
    ) -> None:
        now_utc = _utc(now)
        with self._lock, self.db:
            self.db.execute(
                """UPDATE runtime_reviews
                SET dedup_key = dedup_key || ':failed:' || review_id
                WHERE dedup_key = ?
                  AND state IN ('reasoning_failed', 'expired', 'awaiting_market_quote')
                  AND dedup_key NOT LIKE '%:failed:%'""",
                (dedup_key,),
            )
            self.db.execute(
                """INSERT INTO runtime_reviews VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, ?
                )""",
                (
                    review_id,
                    dedup_key,
                    review_context.trigger_kind,
                    review_context.trigger_detail,
                    review_context.thesis_id,
                    review_context.thesis_revision,
                    review_context.origin_event_id,
                    review_context.origin_source_timestamp.isoformat()
                    if review_context.origin_source_timestamp is not None
                    else None,
                    review_context.origin_received_timestamp.isoformat(),
                    review_context.origin_event_age_seconds,
                    review_context.triggered_at.isoformat(),
                    market_snapshot_id,
                    str(market_mid),
                    json.dumps(
                        [c.model_dump(mode="json") for c in review_context.condition_evaluations],
                        ensure_ascii=False,
                    ),
                    "started",
                    now_utc.isoformat(),
                ),
            )

    def update_review_outcome(
        self,
        *,
        review_id: str,
        state: str,
        outcome_reason: str,
        now: datetime,
        decision: AgentDecision | None = None,
    ) -> None:
        now_utc = _utc(now)
        release_dedup = state in ("reasoning_failed", "expired", "awaiting_market_quote")
        with self._lock, self.db:
            self.db.execute(
                """UPDATE runtime_reviews
                SET dedup_key=CASE
                        WHEN ? AND dedup_key NOT LIKE '%:failed:%' THEN dedup_key || ':failed:' || review_id
                        ELSE dedup_key
                    END,
                    state=?,
                    decision_id=COALESCE(?, decision_id),
                    model_version=COALESCE(?, model_version),
                    portfolio_action=COALESCE(?, portfolio_action),
                    outcome_reason=?,
                    updated_at=?
                WHERE review_id=?""",
                (
                    1 if release_dedup else 0,
                    state,
                    decision.decision_id if decision is not None else None,
                    decision.model_version if decision is not None else None,
                    decision.portfolio_action if decision is not None else None,
                    outcome_reason,
                    now_utc.isoformat(),
                    review_id,
                ),
            )

    def list_reviews(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self.db.execute(
                "SELECT * FROM runtime_reviews ORDER BY triggered_at ASC, rowid ASC"
            ).fetchall()
            out: list[dict[str, Any]] = []
            for r in rows:
                d = dict(r)
                raw_conds = d.pop("condition_evaluations_json", "[]")
                try:
                    d["condition_evaluations"] = json.loads(raw_conds)
                except (ValueError, TypeError):
                    d["condition_evaluations"] = []
                out.append(d)
            return out


def inspect_runtime_store_readonly(path: Path) -> dict[str, Any]:
    """Read-only runtime status and summary inspection: never creates files or mutates schema/rows."""
    resolved = path.resolve()
    empty_summary = {
        "runner": {"status": "missing_database"},
        "event_count": 0,
        "state_counts": {},
        "reason_counts": {},
        "model_calls": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "latency_summary": {
            "receipt_to_decision_samples": 0,
            "receipt_to_decision_ms": [],
            "receipt_to_fill_samples": 0,
            "receipt_to_fill_ms": [],
        },
        "events": [],
        "review_count": 0,
        "reviews": [],
        "audit_count": 0,
        "audit_records": [],
    }
    if not resolved.is_file():
        return {
            "readonly": True,
            "degraded": True,
            "status": "missing_database",
            "detail": f"Runtime database does not exist: {resolved}",
            "runner": {"status": "missing_database"},
            "summary_report": empty_summary,
        }
    try:
        conn = sqlite3.connect(
            resolved.as_uri() + "?mode=ro",
            uri=True,
            timeout=15,
        )
        conn.execute("PRAGMA busy_timeout=15000")
    except sqlite3.Error as exc:
        err_summary = dict(empty_summary)
        err_summary["runner"] = {"status": "readonly_open_failed"}
        return {
            "readonly": True,
            "degraded": True,
            "status": "readonly_open_failed",
            "detail": str(exc),
            "runner": {"status": "readonly_open_failed"},
            "summary_report": err_summary,
        }

    conn.row_factory = sqlite3.Row
    try:
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        tables = {
            str(r["name"])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        required_tables = {"runtime_events", "runtime_audit_log", "shadow_runner_state"}
        if app_id != APPLICATION_ID or not required_tables.issubset(tables):
            deg_runner = {"status": "unsupported_schema_readonly"}
            deg_summary = dict(empty_summary)
            deg_summary["runner"] = deg_runner
            return {
                "readonly": True,
                "degraded": True,
                "status": "unsupported_schema_readonly",
                "detail": "Runtime tables missing or incompatible; read-only query will not migrate.",
                "runner": deg_runner,
                "summary_report": deg_summary,
            }

        runner_row = conn.execute("SELECT * FROM shadow_runner_state WHERE id=1").fetchone()
        if runner_row is None:
            runner_data: dict[str, Any] = {"status": "idle"}
        else:
            runner_data = dict(runner_row)
            if runner_data.get("summary_json"):
                try:
                    runner_data["summary"] = json.loads(runner_data.pop("summary_json"))
                except (ValueError, TypeError):
                    runner_data["summary"] = None
            else:
                runner_data.pop("summary_json", None)
                runner_data["summary"] = None

        events = [
            dict(r)
            for r in conn.execute(
                "SELECT event_id, source_reference, state, reason, attempts, first_seen_at, updated_at, received_at, decision_id, memory_version, assessment_id, execution_id, input_tokens, output_tokens, receipt_to_decision_ms, receipt_to_fill_ms FROM runtime_events ORDER BY first_seen_at"
            ).fetchall()
        ]
        state_counts: dict[str, int] = {}
        reason_counts: dict[str, int] = {}
        decision_lags: list[int] = []
        fill_lags: list[int] = []
        total_input_tokens = 0
        total_output_tokens = 0
        model_calls = 0
        for ev in events:
            state_counts[ev["state"]] = state_counts.get(ev["state"], 0) + 1
            reason_counts[ev["reason"]] = reason_counts.get(ev["reason"], 0) + 1
            total_input_tokens += int(ev["input_tokens"] or 0)
            total_output_tokens += int(ev["output_tokens"] or 0)
            if ev["decision_id"] is not None:
                model_calls += 1
            if ev["receipt_to_decision_ms"] is not None:
                decision_lags.append(int(ev["receipt_to_decision_ms"]))
            if ev["receipt_to_fill_ms"] is not None:
                fill_lags.append(int(ev["receipt_to_fill_ms"]))
        audits = [
            json.loads(r["record_json"])
            for r in conn.execute(
                "SELECT record_json FROM runtime_audit_log ORDER BY seq"
            ).fetchall()
        ]
        reviews: list[dict[str, Any]] = []
        if "runtime_reviews" in tables:
            for r in conn.execute(
                "SELECT * FROM runtime_reviews ORDER BY triggered_at ASC, rowid ASC"
            ).fetchall():
                d = dict(r)
                raw_conds = d.pop("condition_evaluations_json", "[]")
                try:
                    d["condition_evaluations"] = json.loads(raw_conds)
                except (ValueError, TypeError):
                    d["condition_evaluations"] = []
                reviews.append(d)

        summary = {
            "runner": runner_data,
            "event_count": len(events),
            "state_counts": state_counts,
            "reason_counts": reason_counts,
            "model_calls": model_calls,
            "total_input_tokens": total_input_tokens,
            "total_output_tokens": total_output_tokens,
            "latency_summary": {
                "receipt_to_decision_samples": len(decision_lags),
                "receipt_to_decision_ms": decision_lags,
                "receipt_to_fill_samples": len(fill_lags),
                "receipt_to_fill_ms": fill_lags,
            },
            "events": events,
            "review_count": len(reviews),
            "reviews": reviews,
            "audit_count": len(audits),
            "audit_records": audits,
        }
        return {
            "readonly": True,
            "degraded": False,
            "status": "ok",
            "detail": None,
            "runner": runner_data,
            "summary_report": summary,
        }
    finally:
        conn.close()


class RuntimeCycleResult(Contract):
    event_id: Identifier
    status: CycleStatus
    reason: str
    reused: bool = False
    recovered: bool = False
    decision: AgentDecision | None = None
    committed_memory_version: int | None = None
    assessment: RiskAssessment | None = None
    receipt: ExecutionReceipt | None = None
    audit_records: tuple[AuditRecord, ...] = ()


class EventRuntime(Protocol):
    async def handle(self, event: Event) -> None:
        """Persist → filter → snapshot → agent → validate → commit → risk → shadow.

        Serialize portfolio decisions initially. Never resume a pre-crash decision
        blindly: reload memory, reconcile account state and recheck expiry/risk.
        Persist cycle progress and distinguish reasoning from execution status.
        """
        ...


def _effective_theses(memory: MemorySnapshot, decision: AgentDecision) -> dict[str, Thesis]:
    by_id: dict[str, Thesis] = {thesis.thesis_id: thesis for thesis in memory.theses}
    for change in decision.thesis_changes:
        by_id[change.thesis.thesis_id] = change.thesis
    return by_id


TERMINAL_EVENT_STATES = frozenset(
    {
        "filtered_out",
        "bundled",
        "no_target",
        "target_rejected",
        "risk_rejected",
        "shadow_recorded",
        "shadow_rejected",
        "completed",
        "expired",
        "recovery_expired",
        "recovery_abandoned",
    }
)


class IntradayEventRuntime:
    """Serialized intraday runtime coordinator connecting observation, memory, risk, and shadow."""

    def __init__(
        self,
        *,
        memory: ThesisMemory,
        portfolio_state: PortfolioState | None = None,
        market_provider: Callable[[datetime], MarketSnapshot],
        agent: TradingAgent,
        target_validator: DeterministicTargetValidator | None = None,
        risk_engine: DeterministicHardRiskEngine | None = None,
        shadow_executor: ShadowExecutor,
        audit_sink: AuditSink | None = None,
        state_store: SQLiteRuntimeStore | None = None,
        event_filter: EventFilter | None = None,
        max_recovery_event_age: timedelta = timedelta(seconds=60),
        max_quote_wait_age: timedelta = timedelta(seconds=60),
        max_actionable_event_lag_seconds: float | None = None,
        max_daily_llm_calls: int | None = None,
        source_health_provider: Callable[[Event, datetime], str | None] | None = None,
        strategy_reloader: Callable[[bool], Any] | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.memory = memory
        if portfolio_state is not None:
            self.portfolio_state = portfolio_state
        elif hasattr(shadow_executor, "snapshot"):
            self.portfolio_state = shadow_executor  # type: ignore[assignment]
        else:
            raise ValueError(
                "portfolio_state is required when shadow_executor does not implement snapshot()"
            )
        self.market_provider = market_provider
        self.agent = agent
        self.target_validator = target_validator or DeterministicTargetValidator()
        self.risk_engine = risk_engine or DeterministicHardRiskEngine(clock=clock)
        self.shadow_executor = shadow_executor
        self.audit_sink = audit_sink or InMemoryAuditSink()
        if state_store is not None:
            self.state_store: SQLiteRuntimeStore | None = state_store
        elif isinstance(shadow_executor, SQLiteShadowLedger):
            self.state_store = SQLiteRuntimeStore(shadow_executor.path)
        else:
            self.state_store = None
        self.event_filter = event_filter
        self.max_recovery_event_age = max_recovery_event_age
        self.max_quote_wait_age = max_quote_wait_age
        self.max_actionable_event_lag_seconds = max_actionable_event_lag_seconds
        self.max_daily_llm_calls = max_daily_llm_calls
        self._in_memory_llm_call_times: list[datetime] = []
        self.source_health_provider = source_health_provider
        self.strategy_reloader = strategy_reloader
        self.clock = clock
        self._lock = asyncio.Lock()

    async def _snapshot_portfolio(self, market: MarketSnapshot | None) -> PortfolioSnapshot:
        sig = inspect.signature(self.portfolio_state.snapshot)
        if "market" in sig.parameters:
            return await self.portfolio_state.snapshot(market=market)  # type: ignore[call-arg]
        return await self.portfolio_state.snapshot()

    async def handle(self, event: Event) -> None:
        await self.run_cycle(event)

    async def run_cycle(
        self,
        event: Event,
        *,
        review_context: ReviewContext | None = None,
    ) -> RuntimeCycleResult:
        async with self._lock:
            res = await self._run_cycle_locked(event, review_context=review_context)
            if self.state_store is not None and res.status in TERMINAL_EVENT_STATES:
                self.state_store.finalize_bundle_members(
                    event.event_id,
                    now=_utc(self.clock()),
                )
            return res

    async def _run_cycle_locked(
        self,
        event: Event,
        *,
        review_context: ReviewContext | None = None,
    ) -> RuntimeCycleResult:
        now = _utc(self.clock())
        cycle_audit: list[AuditRecord] = []
        cost_version = (
            self.shadow_executor.cost_model.name
            if isinstance(self.shadow_executor, SQLiteShadowLedger)
            else None
        )

        async def log(
            component: Literal[
                "collector", "filter", "agent", "memory", "risk", "execution", "runtime"
            ],
            outcome: str,
            detail: str,
            *,
            decision: AgentDecision | None = None,
            assessment: RiskAssessment | None = None,
            receipt: ExecutionReceipt | None = None,
        ) -> None:
            thesis_ids: tuple[str, ...] = ()
            target_id: str | None = None
            if decision is not None:
                if decision.target is not None:
                    target_id = decision.target.target_id
                    t_ids: list[str] = []
                    for p in decision.target.positions:
                        t_ids.extend(p.thesis_ids)
                    thesis_ids = tuple(dict.fromkeys(t_ids))
                elif decision.thesis_changes:
                    thesis_ids = tuple(c.thesis.thesis_id for c in decision.thesis_changes)
            rec = AuditRecord(
                audit_id=str(uuid4()),
                occurred_at=_utc(self.clock()),
                component=component,
                event_id=event.event_id,
                decision_id=decision.decision_id if decision is not None else None,
                thesis_ids=thesis_ids,
                target_id=target_id,
                assessment_id=assessment.assessment_id if assessment is not None else None,
                execution_id=receipt.execution_id if receipt is not None else None,
                model_version=decision.model_version if decision is not None else None,
                prompt_version=decision.prompt_version if decision is not None else None,
                policy_version=self.risk_engine.policy.policy_version,
                cost_model_version=cost_version,
                outcome=outcome,
                detail=detail,
            )
            cycle_audit.append(rec)
            if self.state_store is not None:
                self.state_store.append_audit(rec)
            await self.audit_sink.append(rec)

        await self.memory.record_event(event)

        existing_row = (
            self.state_store.get_event_state(event.event_id)
            if self.state_store is not None
            else None
        )
        committed_decision = await self.memory.decision_for_event(event.event_id)

        # 1. If already in a terminal state in persistent store, return idempotently without re-running LLM
        if existing_row is not None and existing_row["state"] in TERMINAL_EVENT_STATES:
            status_val: CycleStatus = (
                "shadow_recorded" if existing_row["state"] == "completed" else existing_row["state"]
            )
            dec = (
                AgentDecision.model_validate_json(existing_row["decision_json"])
                if existing_row["decision_json"]
                else committed_decision
            )
            assess = (
                RiskAssessment.model_validate_json(existing_row["assessment_json"])
                if existing_row["assessment_json"]
                else None
            )
            rcpt = (
                ExecutionReceipt.model_validate_json(existing_row["receipt_json"])
                if existing_row["receipt_json"]
                else None
            )
            audits = (
                self.state_store.audit_records_for_event(event.event_id)
                if self.state_store is not None
                else ()
            )
            return RuntimeCycleResult(
                event_id=event.event_id,
                status=status_val,
                reason=existing_row["reason"],
                reused=True,
                decision=dec,
                committed_memory_version=existing_row["memory_version"],
                assessment=assess,
                receipt=rcpt,
                audit_records=audits,
            )

        # 2. Crash recovery window: decision is already committed in SQLiteThesisMemory,
        # but runtime crashed before completing risk/shadow recording!
        if committed_decision is not None:
            return await self._recover_committed_decision_locked(
                event=event,
                decision=committed_decision,
                existing_row=existing_row,
                log=log,
                cycle_audit=cycle_audit,
            )

        # 3. Record initial receipt if not yet recorded
        effective_received_at = (
            _utc(review_context.triggered_at)
            if review_context is not None
            else event.received_timestamp
        )
        if existing_row is None or existing_row["reason"] == "bundle_bound":
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=effective_received_at,
                    now=now,
                    state="received",
                    reason="event_persisted",
                )
            await log("collector", "event_persisted", event.source_reference)

        # 4. Run filter only if not already filtered_accepted / awaiting_market_quote / reasoning_failed
        is_internal_review = review_context is not None or event.source_type == "internal_review"
        if existing_row is None or existing_row["state"] == "received":
            if self.event_filter is not None and not is_internal_review:
                if hasattr(self.event_filter, "unmark_seen"):
                    self.event_filter.unmark_seen(event.event_id)
                filter_result = await self.event_filter.evaluate(event)
                if filter_result.outcome != "accept":
                    if self.state_store is not None:
                        self.state_store.upsert_event_state(
                            event_id=event.event_id,
                            source_reference=event.source_reference,
                            received_at=event.received_timestamp,
                            now=_utc(self.clock()),
                            state="filtered_out",
                            reason=filter_result.reason,
                        )
                    await log("filter", filter_result.outcome, filter_result.reason)
                    return RuntimeCycleResult(
                        event_id=event.event_id,
                        status="filtered_out",
                        reason=filter_result.reason,
                        audit_records=tuple(cycle_audit),
                    )
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=_utc(self.clock()),
                    state="filtered_accepted",
                    reason="internal_stateful_review" if is_internal_review else "eligible_event",
                )
            await log(
                "filter",
                "accept",
                "internal_stateful_review" if is_internal_review else "eligible_event",
            )

        # 4b. If event was waiting for a valid quote and its quote-wait validity window has elapsed,
        # expire it deterministically without ever calling the model (even if quotes later recovered).
        pre_now = _utc(self.clock())
        wait_anchor = (
            _utc(review_context.triggered_at)
            if review_context is not None
            else _utc(event.received_timestamp)
        )
        if (
            existing_row is not None
            and existing_row["state"] == "awaiting_market_quote"
            and (pre_now - wait_anchor) > self.max_quote_wait_age
        ):
            exp_reason = "event_expired_awaiting_quote:validity_window_elapsed"
            if self.event_filter is not None and hasattr(self.event_filter, "unmark_seen"):
                self.event_filter.unmark_seen(event.event_id)
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=pre_now,
                    state="expired",
                    reason=exp_reason,
                    increment_attempts=False,
                )
            await log("runtime", "expired", exp_reason)
            return RuntimeCycleResult(
                event_id=event.event_id,
                status="expired",
                reason=exp_reason,
                audit_records=tuple(cycle_audit),
            )

        # 5. Assemble pre-LLM context and preserve exact snapshot seen by the model
        memory_snap = await self.memory.snapshot(as_of=max(pre_now, event.received_timestamp))
        pre_market = self.market_provider(pre_now)
        pre_portfolio = await self._snapshot_portfolio(pre_market)
        has_open_exposure = any(
            p.instrument == "EUR/USD" and p.quantity != 0 for p in pre_portfolio.positions
        ) or bool(pre_portfolio.pending_order_ids)
        if self.strategy_reloader is not None:
            self.strategy_reloader(has_open_exposure)
        risk_pol = getattr(self.risk_engine, "policy", None)
        allowed_sessions = getattr(risk_pol, "allowed_entry_sessions", None)
        if allowed_sessions is not None and not has_open_exposure:
            from .trading.risk import is_fomc_or_fed_policy_event, is_fomc_thesis_narrative

            review_fomc = False
            if review_context is not None:
                origin_id = review_context.origin_event_id
                review_fomc = is_fomc_thesis_narrative(
                    review_context.trigger_detail, (origin_id,)
                ) or any(
                    th.thesis_id == review_context.thesis_id
                    and is_fomc_thesis_narrative(th.narrative, th.supporting_event_ids)
                    for th in memory_snap.theses
                )
            if risk_pol is not None and hasattr(risk_pol, "is_entry_session_allowed"):
                sess_ok, fx_sess = risk_pol.is_entry_session_allowed(
                    pre_now,
                    event=event,
                    thesis_origin_is_fomc=review_fomc,
                )
            else:
                fx_sess = classify_fx_session(pre_now)
                sess_ok = fx_sess in allowed_sessions or (
                    getattr(risk_pol, "allow_late_ny_fomc_events", False)
                    and fx_sess == "late_ny"
                    and (review_fomc or is_fomc_or_fed_policy_event(event))
                )
            if not sess_ok:
                sess_reason = f"outside_allowed_entry_session:{fx_sess}"
                if self.state_store is not None:
                    self.state_store.upsert_event_state(
                        event_id=event.event_id,
                        source_reference=event.source_reference,
                        received_at=event.received_timestamp,
                        now=pre_now,
                        state="filtered_out",
                        reason=sess_reason,
                        increment_attempts=False,
                    )
                await log("filter", "reject", sess_reason)
                return RuntimeCycleResult(
                    event_id=event.event_id,
                    status="filtered_out",
                    reason=sess_reason,
                    audit_records=tuple(cycle_audit),
                )
        pre_as_of = max(
            pre_now,
            event.received_timestamp,
            memory_snap.as_of,
            pre_market.as_of,
            pre_portfolio.as_of,
        )
        if review_context is not None:
            pre_as_of = max(pre_as_of, _utc(review_context.triggered_at))
        context = AgentContext(
            event=event,
            memory=memory_snap,
            portfolio=pre_portfolio,
            market=pre_market,
            as_of=pre_as_of,
            review_context=review_context,
        )
        context_json = context.model_dump_json()
        pre_llm_state = (
            "awaiting_market_quote"
            if existing_row is not None and existing_row["state"] == "awaiting_market_quote"
            else "filtered_accepted"
        )
        if self.state_store is not None:
            self.state_store.upsert_event_state(
                event_id=event.event_id,
                source_reference=event.source_reference,
                received_at=event.received_timestamp,
                now=pre_now,
                state=pre_llm_state,
                reason="context_assembled",
                context_json=context_json,
            )
        await log(
            "runtime",
            "context_assembled",
            f"memory_v={memory_snap.memory_version} pre_snap={pre_portfolio.snapshot_id} pre_market={pre_market.snapshot_id}",
        )

        # 5b. Daily LLM call budget circuit breaker (protects unattended 24x5 cloud cost without affecting exits)
        if self.max_daily_llm_calls is not None and self.max_daily_llm_calls > 0:
            day_start = pre_now.replace(hour=0, minute=0, second=0, microsecond=0)
            used_calls = (
                self.state_store.count_llm_calls_since(day_start)
                if self.state_store is not None
                else sum(1 for ts in self._in_memory_llm_call_times if ts >= day_start)
            )
            if used_calls >= self.max_daily_llm_calls:
                budget_reason = (
                    f"daily_llm_budget_exhausted:{used_calls}/{self.max_daily_llm_calls}"
                )
                if self.state_store is not None:
                    self.state_store.upsert_event_state(
                        event_id=event.event_id,
                        source_reference=event.source_reference,
                        received_at=event.received_timestamp,
                        now=pre_now,
                        state="expired",
                        reason=budget_reason,
                        context_json=context_json,
                        increment_attempts=False,
                    )
                await log("runtime", "daily_llm_budget_exhausted", budget_reason)
                return RuntimeCycleResult(
                    event_id=event.event_id,
                    status="expired",
                    reason=budget_reason,
                    audit_records=tuple(cycle_audit),
                )

        # 6. Invoke LLM agent (missing/stale quotes wait without consuming retry budget;
        # model timeouts and invalid outputs count as reasoning_failed attempts separately)
        input_tokens = 0
        output_tokens = 0
        try:
            if isinstance(self.agent, SinglePassTradingAgent):
                run_res = await self.agent.decide_with_usage(context)
                decision = run_res.decision
                input_tokens = run_res.input_tokens
                output_tokens = run_res.output_tokens
            else:
                decision = await self.agent.decide(context)
            if self.state_store is None:
                self._in_memory_llm_call_times.append(_utc(self.clock()))
        except QuoteUnavailableForDecisionError as exc:
            if self.event_filter is not None and hasattr(self.event_filter, "unmark_seen"):
                self.event_filter.unmark_seen(event.event_id)
            now_q = _utc(self.clock())
            if (now_q - wait_anchor) > self.max_quote_wait_age:
                exp_reason = f"event_expired_awaiting_quote:{exc.quote_reason}"
                if self.state_store is not None:
                    self.state_store.upsert_event_state(
                        event_id=event.event_id,
                        source_reference=event.source_reference,
                        received_at=event.received_timestamp,
                        now=now_q,
                        state="expired",
                        reason=exp_reason,
                        increment_attempts=False,
                    )
                await log("runtime", "expired", exp_reason)
                return RuntimeCycleResult(
                    event_id=event.event_id,
                    status="expired",
                    reason=exp_reason,
                    audit_records=tuple(cycle_audit),
                )
            wait_reason = f"awaiting_valid_quote:{exc.quote_reason}"
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=now_q,
                    state="awaiting_market_quote",
                    reason=wait_reason,
                    increment_attempts=False,
                )
            await log("runtime", "awaiting_market_quote", wait_reason)
            return RuntimeCycleResult(
                event_id=event.event_id,
                status="awaiting_market_quote",
                reason=wait_reason,
                audit_records=tuple(cycle_audit),
            )
        except Exception as exc:
            err_reason = f"{type(exc).__name__}: {exc}"
            if self.event_filter is not None and hasattr(self.event_filter, "unmark_seen"):
                self.event_filter.unmark_seen(event.event_id)
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=_utc(self.clock()),
                    state="reasoning_failed",
                    reason=err_reason,
                    increment_attempts=True,
                )
            await log("agent", "reasoning_failed", err_reason)
            return RuntimeCycleResult(
                event_id=event.event_id,
                status="reasoning_failed",
                reason=err_reason,
                audit_records=tuple(cycle_audit),
            )

        decision_lag_ms = max(
            0, int((decision.completed_at - effective_received_at).total_seconds() * 1000)
        )
        await log(
            "agent",
            "agent_decided",
            f"action={decision.portfolio_action} changes={len(decision.thesis_changes)} has_target={decision.target is not None}",
            decision=decision,
        )

        # 7. Structural target check against pre-LLM portfolio before committing memory
        effective = _effective_theses(memory_snap, decision)
        if decision.target is not None:
            pre_portfolio_for_val = pre_portfolio
            allow_pending_reduction_pre = False
            if pre_portfolio.pending_order_ids and hasattr(
                self.shadow_executor, "has_matching_pending_target"
            ):
                pos_t_pre = next(
                    (p for p in decision.target.positions if p.instrument == "EUR/USD"), None
                )
                w_pre = pos_t_pre.weight if pos_t_pre is not None else Decimal("0")
                curr_p_pre = next(
                    (p for p in pre_portfolio.positions if p.instrument == "EUR/USD"), None
                )
                curr_q_pre = curr_p_pre.quantity if curr_p_pre is not None else Decimal("0")
                if decision.portfolio_action == "CLOSE" or w_pre == Decimal("0"):
                    allow_pending_reduction_pre = True
                elif curr_q_pre != Decimal("0") and (
                    (curr_q_pre > Decimal("0") and w_pre > Decimal("0"))
                    or (curr_q_pre < Decimal("0") and w_pre < Decimal("0"))
                ):
                    q_mkt_pre = next(
                        (q for q in context.market.quotes if q.instrument == "EUR/USD"), None
                    )
                    mid_pre = (
                        (q_mkt_pre.bid + q_mkt_pre.ask) / Decimal("2")
                        if q_mkt_pre is not None
                        else Decimal("1.0")
                    )
                    pol_pre = getattr(self.risk_engine, "policy", None)
                    ck_pre = (
                        pol_pre.classify_exposure_change(
                            curr_q_pre, pre_portfolio.equity, mid_pre, w_pre
                        )
                        if pol_pre is not None and hasattr(pol_pre, "classify_exposure_change")
                        else classify_exposure_change(
                            curr_q_pre, pre_portfolio.equity, mid_pre, w_pre
                        )
                    )
                    allow_pending_reduction_pre = ck_pre == "risk_reducing"
                if not allow_pending_reduction_pre and await asyncio.to_thread(
                    getattr(self.shadow_executor, "has_matching_pending_target"),
                    decision.target,
                ):
                    pre_portfolio_for_val = pre_portfolio.model_copy(
                        update={"pending_order_ids": ()}
                    )
            try:
                val_kwargs: dict[str, Any] = {
                    "theses": effective,
                    "as_of": decision.completed_at,
                    "portfolio_action": decision.portfolio_action,
                }
                if allow_pending_reduction_pre and isinstance(
                    self.target_validator, DeterministicTargetValidator
                ):
                    val_kwargs["allow_pending_risk_reduction"] = True
                self.target_validator.validate(
                    decision.target,
                    pre_portfolio_for_val,
                    **val_kwargs,
                )
            except ValueError as exc:
                reason = str(exc) or "target_validation_failed"
                if self.state_store is not None:
                    self.state_store.upsert_event_state(
                        event_id=event.event_id,
                        source_reference=event.source_reference,
                        received_at=event.received_timestamp,
                        now=_utc(self.clock()),
                        state="target_rejected",
                        reason=reason,
                        increment_attempts=True,
                        decision_id=decision.decision_id,
                        decision_json=decision.model_dump_json(),
                        input_tokens=input_tokens,
                        output_tokens=output_tokens,
                        receipt_to_decision_ms=decision_lag_ms,
                    )
                await log("runtime", "target_rejected", reason, decision=decision)
                return RuntimeCycleResult(
                    event_id=event.event_id,
                    status="target_rejected",
                    reason=reason,
                    decision=decision,
                    audit_records=tuple(cycle_audit),
                )

        # 8. Commit thesis & decision to SQLiteThesisMemory
        committed_version = await self.memory.commit(decision)
        if self.state_store is not None:
            self.state_store.upsert_event_state(
                event_id=event.event_id,
                source_reference=event.source_reference,
                received_at=event.received_timestamp,
                now=_utc(self.clock()),
                state="memory_committed",
                reason="memory_committed",
                increment_attempts=True,
                decision_id=decision.decision_id,
                decision_json=decision.model_dump_json(),
                memory_version=committed_version,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                receipt_to_decision_ms=decision_lag_ms,
            )
        await log(
            "memory",
            "memory_committed",
            f"memory_v={committed_version}",
            decision=decision,
        )

        # 9. Continue into post-LLM refresh, risk check, and shadow execution
        return await self._evaluate_and_record_post_commit_locked(
            event=event,
            decision=decision,
            committed_version=committed_version,
            pre_portfolio=pre_portfolio,
            prior_theses=memory_snap.theses,
            effective_theses=effective,
            log=log,
            cycle_audit=cycle_audit,
            recovered=False,
        )

    async def _recover_committed_decision_locked(
        self,
        *,
        event: Event,
        decision: AgentDecision,
        existing_row: sqlite3.Row | None,
        log: Any,
        cycle_audit: list[AuditRecord],
    ) -> RuntimeCycleResult:
        now = _utc(self.clock())
        memory_snap = await self.memory.snapshot(as_of=max(now, decision.completed_at))
        committed_version = (
            int(existing_row["memory_version"])
            if existing_row is not None and existing_row["memory_version"] is not None
            else memory_snap.memory_version
        )
        await log(
            "runtime",
            "recover_committed_decision",
            f"decision_id={decision.decision_id} memory_v={committed_version}",
            decision=decision,
        )

        # Check if shadow ledger already recorded this decision before the crash
        if isinstance(self.shadow_executor, SQLiteShadowLedger):
            with self.shadow_executor._lock:
                rcpt_row = self.shadow_executor.db.execute(
                    "SELECT * FROM shadow_receipts WHERE decision_id=?",
                    (decision.decision_id,),
                ).fetchone()
            if rcpt_row is not None:
                receipt = ExecutionReceipt.model_validate_json(rcpt_row["receipt_json"])
                assessment = RiskAssessment.model_validate_json(rcpt_row["assessment_json"])
                status_val: CycleStatus = (
                    "shadow_recorded" if receipt.status == "recorded" else "shadow_rejected"
                )
                if self.state_store is not None:
                    self.state_store.upsert_event_state(
                        event_id=event.event_id,
                        source_reference=event.source_reference,
                        received_at=event.received_timestamp,
                        now=now,
                        state=status_val,
                        reason=receipt.reason,
                        decision_id=decision.decision_id,
                        decision_json=decision.model_dump_json(),
                        memory_version=committed_version,
                        assessment_id=assessment.assessment_id,
                        assessment_json=assessment.model_dump_json(),
                        execution_id=receipt.execution_id,
                        receipt_json=receipt.model_dump_json(),
                    )
                return RuntimeCycleResult(
                    event_id=event.event_id,
                    status=status_val,
                    reason=receipt.reason,
                    reused=True,
                    recovered=True,
                    decision=decision,
                    committed_memory_version=committed_version,
                    assessment=assessment,
                    receipt=receipt,
                    audit_records=tuple(cycle_audit),
                )

        pre_portfolio: PortfolioSnapshot | None = None
        if existing_row is not None and existing_row["context_json"]:
            saved_ctx = AgentContext.model_validate_json(existing_row["context_json"])
            pre_portfolio = saved_ctx.portfolio

        effective = _effective_theses(memory_snap, decision)
        return await self._evaluate_and_record_post_commit_locked(
            event=event,
            decision=decision,
            committed_version=committed_version,
            pre_portfolio=pre_portfolio,
            prior_theses=memory_snap.theses,
            effective_theses=effective,
            log=log,
            cycle_audit=cycle_audit,
            recovered=True,
        )

    async def _evaluate_and_record_post_commit_locked(
        self,
        *,
        event: Event,
        decision: AgentDecision,
        committed_version: int,
        pre_portfolio: PortfolioSnapshot | None,
        prior_theses: tuple[Thesis, ...],
        effective_theses: dict[str, Thesis],
        log: Any,
        cycle_audit: list[AuditRecord],
        recovered: bool,
    ) -> RuntimeCycleResult:
        if decision.target is None:
            reason = (
                f"portfolio_action_{decision.portfolio_action.lower()}"
                if decision.portfolio_action
                else "decision_has_no_target"
            )
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=_utc(self.clock()),
                    state="no_target",
                    reason=reason,
                    decision_id=decision.decision_id,
                    decision_json=decision.model_dump_json(),
                    memory_version=committed_version,
                )
            return RuntimeCycleResult(
                event_id=event.event_id,
                status="no_target",
                reason=reason,
                recovered=recovered,
                decision=decision,
                committed_memory_version=committed_version,
                audit_records=tuple(cycle_audit),
            )

        stale_source_reason: str | None = None
        if event.source_type != "internal_review" and event.source != "internal_stateful_review":
            health_now = _utc(self.clock())
            if self.source_health_provider is not None:
                stale_source_reason = await asyncio.to_thread(
                    self.source_health_provider, event, health_now
                )
            if (
                stale_source_reason is None
                and self.max_actionable_event_lag_seconds is not None
                and event.source_timestamp is not None
            ):
                lag_s = (
                    _utc(event.received_timestamp) - _utc(event.source_timestamp)
                ).total_seconds()
                if lag_s > self.max_actionable_event_lag_seconds:
                    stale_source_reason = (
                        f"event_receipt_lag_{round(lag_s, 1)}s_exceeds_"
                        f"{self.max_actionable_event_lag_seconds}s"
                    )

        # Refresh market and portfolio AFTER model completion / health check so source-health queries never age quotes
        post_now = _utc(self.clock())
        post_market = self.market_provider(post_now)
        post_portfolio = await self._snapshot_portfolio(post_market)
        await log(
            "runtime",
            "post_llm_state_refreshed",
            f"post_snap={post_portfolio.snapshot_id} post_market={post_market.snapshot_id}",
            decision=decision,
        )

        # Check if stop request or runtime duration limit is active before approving/recording new risk
        active_stop = (
            self.state_store.active_stop_reason(post_now) if self.state_store is not None else None
        )
        if active_stop is None and isinstance(self.shadow_executor, SQLiteShadowLedger):
            with self.shadow_executor._lock:
                active_stop = self.shadow_executor._active_stop_reason_locked(post_now)
        if active_stop is not None:
            pos_target = next(
                (p for p in decision.target.positions if p.instrument == "EUR/USD"), None
            )
            weight = pos_target.weight if pos_target is not None else Decimal("0")
            curr_pos = next(
                (p for p in post_portfolio.positions if p.instrument == "EUR/USD"), None
            )
            curr_qty = curr_pos.quantity if curr_pos is not None else Decimal("0")
            if decision.portfolio_action == "CLOSE" or weight == Decimal("0"):
                increases_risk = False
            elif (
                curr_qty == Decimal("0")
                or (curr_qty > Decimal("0") and weight < Decimal("0"))
                or (curr_qty < Decimal("0") and weight > Decimal("0"))
            ):
                increases_risk = True
            else:
                q_eur = next((q for q in post_market.quotes if q.instrument == "EUR/USD"), None)
                mid = (
                    (q_eur.bid + q_eur.ask) / Decimal("2") if q_eur is not None else Decimal("1.0")
                )
                policy = getattr(self.risk_engine, "policy", None)
                change_kind = (
                    policy.classify_exposure_change(curr_qty, post_portfolio.equity, mid, weight)
                    if policy is not None and hasattr(policy, "classify_exposure_change")
                    else classify_exposure_change(curr_qty, post_portfolio.equity, mid, weight)
                )
                increases_risk = change_kind in ("risk_increasing", "reversal_risk_increasing")

            if increases_risk:
                stop_block_reason = f"blocked_by_{active_stop}"
                if self.state_store is not None:
                    self.state_store.upsert_event_state(
                        event_id=event.event_id,
                        source_reference=event.source_reference,
                        received_at=event.received_timestamp,
                        now=post_now,
                        state="risk_rejected",
                        reason=stop_block_reason,
                        decision_id=decision.decision_id,
                        decision_json=decision.model_dump_json(),
                        memory_version=committed_version,
                    )
                await log(
                    "risk",
                    "reject",
                    stop_block_reason,
                    decision=decision,
                )
                return RuntimeCycleResult(
                    event_id=event.event_id,
                    status="risk_rejected",
                    reason=stop_block_reason,
                    recovered=recovered,
                    decision=decision,
                    committed_memory_version=committed_version,
                    audit_records=tuple(cycle_audit),
                )

        # Check if decision expired before post-commit evaluation
        if post_now >= decision.valid_until:
            reason = (
                "committed_decision_expired_before_recovery"
                if recovered
                else "decision_expired_after_inference"
            )
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=post_now,
                    state="target_rejected",
                    reason=reason,
                    decision_id=decision.decision_id,
                    decision_json=decision.model_dump_json(),
                    memory_version=committed_version,
                )
            await log("runtime", "target_rejected", reason, decision=decision)
            return RuntimeCycleResult(
                event_id=event.event_id,
                status="target_rejected",
                reason=reason,
                recovered=recovered,
                decision=decision,
                committed_memory_version=committed_version,
                audit_records=tuple(cycle_audit),
            )

        # Determine whether the proposed target increases or reduces risk relative to current holdings
        pos_target_chk = next(
            (p for p in decision.target.positions if p.instrument == "EUR/USD"), None
        )
        weight_chk = pos_target_chk.weight if pos_target_chk is not None else Decimal("0")
        curr_pos_chk = next(
            (p for p in post_portfolio.positions if p.instrument == "EUR/USD"), None
        )
        curr_qty_chk = curr_pos_chk.quantity if curr_pos_chk is not None else Decimal("0")
        if decision.portfolio_action == "CLOSE" or weight_chk == Decimal("0"):
            increases_risk_post = False
        elif (
            curr_qty_chk == Decimal("0")
            or (curr_qty_chk > Decimal("0") and weight_chk < Decimal("0"))
            or (curr_qty_chk < Decimal("0") and weight_chk > Decimal("0"))
        ):
            increases_risk_post = True
        else:
            q_eur_chk = next((q for q in post_market.quotes if q.instrument == "EUR/USD"), None)
            mid_chk = (
                (q_eur_chk.bid + q_eur_chk.ask) / Decimal("2")
                if q_eur_chk is not None
                else Decimal("1.0")
            )
            policy_chk = getattr(self.risk_engine, "policy", None)
            ck_post = (
                policy_chk.classify_exposure_change(
                    curr_qty_chk, post_portfolio.equity, mid_chk, weight_chk
                )
                if policy_chk is not None and hasattr(policy_chk, "classify_exposure_change")
                else classify_exposure_change(
                    curr_qty_chk, post_portfolio.equity, mid_chk, weight_chk
                )
            )
            increases_risk_post = ck_post in ("risk_increasing", "reversal_risk_increasing")

        cleared_pending_for_risk_reduction = False
        if post_portfolio.pending_order_ids and hasattr(
            self.shadow_executor, "cancel_risk_increasing_pending_orders"
        ):
            if not increases_risk_post:
                cancelled_for_close = await asyncio.to_thread(
                    getattr(self.shadow_executor, "cancel_risk_increasing_pending_orders"),
                    now=post_now,
                    reason="cancelled_by_risk_reducing_decision",
                )
                if cancelled_for_close:
                    if self.state_store is not None:
                        for c_item in cancelled_for_close:
                            self.state_store.mark_order_cancelled(
                                c_item["execution_id"], c_item["reason"], post_now
                            )
                    await log(
                        "execution",
                        "pending_cancelled_for_risk_reduction",
                        f"cancelled={len(cancelled_for_close)}",
                        decision=decision,
                    )
                    post_portfolio = await self._snapshot_portfolio(post_market)
                    cleared_pending_for_risk_reduction = not bool(post_portfolio.pending_order_ids)
                    curr_pos_after = next(
                        (p for p in post_portfolio.positions if p.instrument == "EUR/USD"), None
                    )
                    curr_qty_after = (
                        curr_pos_after.quantity if curr_pos_after is not None else Decimal("0")
                    )
                    if (
                        cleared_pending_for_risk_reduction
                        and curr_qty_after == Decimal("0")
                        and weight_chk == Decimal("0")
                    ):
                        flat_reason = "pending_risk_increasing_order_cancelled_to_flat"
                        if self.state_store is not None:
                            self.state_store.upsert_event_state(
                                event_id=event.event_id,
                                source_reference=event.source_reference,
                                received_at=event.received_timestamp,
                                now=post_now,
                                state="completed",
                                reason=flat_reason,
                                decision_id=decision.decision_id,
                                decision_json=decision.model_dump_json(),
                                memory_version=committed_version,
                            )
                        return RuntimeCycleResult(
                            event_id=event.event_id,
                            status="no_target",
                            reason=flat_reason,
                            recovered=recovered,
                            decision=decision,
                            committed_memory_version=committed_version,
                            audit_records=tuple(cycle_audit),
                        )
                    if cleared_pending_for_risk_reduction and decision.target is not None:
                        realigned_target = decision.target.model_copy(
                            update={"based_on_snapshot_id": post_portfolio.snapshot_id}
                        )
                        decision = decision.model_copy(
                            update={
                                "based_on_snapshot_id": post_portfolio.snapshot_id,
                                "target": realigned_target,
                            }
                        )
            elif (
                decision.target is not None
                and hasattr(self.shadow_executor, "has_matching_pending_target")
                and await asyncio.to_thread(
                    getattr(self.shadow_executor, "has_matching_pending_target"),
                    decision.target,
                )
            ):
                dup_reason = "duplicate_pending_target_already_queued"
                if self.state_store is not None:
                    self.state_store.upsert_event_state(
                        event_id=event.event_id,
                        source_reference=event.source_reference,
                        received_at=event.received_timestamp,
                        now=post_now,
                        state="target_rejected",
                        reason=dup_reason,
                        decision_id=decision.decision_id,
                        decision_json=decision.model_dump_json(),
                        memory_version=committed_version,
                    )
                await log("runtime", "target_rejected", dup_reason, decision=decision)
                return RuntimeCycleResult(
                    event_id=event.event_id,
                    status="target_rejected",
                    reason=dup_reason,
                    recovered=recovered,
                    decision=decision,
                    committed_memory_version=committed_version,
                    audit_records=tuple(cycle_audit),
                )
        assert decision.target is not None

        # Check if portfolio snapshot, positions, or pending orders changed during inference / before recovery
        state_changed = (
            post_portfolio.snapshot_id != decision.based_on_snapshot_id
            or bool(post_portfolio.pending_order_ids)
            or (
                pre_portfolio is not None
                and (
                    post_portfolio.positions != pre_portfolio.positions
                    or (
                        post_portfolio.pending_order_ids != pre_portfolio.pending_order_ids
                        and not cleared_pending_for_risk_reduction
                    )
                )
            )
        )
        if state_changed:
            reason = (
                "portfolio_state_changed_before_recovery"
                if recovered
                else "portfolio_state_changed_during_inference"
            )
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=post_now,
                    state="target_rejected",
                    reason=reason,
                    decision_id=decision.decision_id,
                    decision_json=decision.model_dump_json(),
                    memory_version=committed_version,
                )
            await log(
                "runtime",
                "target_invalidated_state_change",
                f"{reason}: based_on={decision.based_on_snapshot_id} current={post_portfolio.snapshot_id}",
                decision=decision,
            )
            return RuntimeCycleResult(
                event_id=event.event_id,
                status="target_rejected",
                reason=reason,
                recovered=recovered,
                decision=decision,
                committed_memory_version=committed_version,
                audit_records=tuple(cycle_audit),
            )

        try:
            self.target_validator.validate(
                decision.target,
                post_portfolio,
                theses=effective_theses,
                as_of=post_now,
                portfolio_action=decision.portfolio_action,
            )
        except ValueError as exc:
            reason = str(exc) or "target_validation_failed"
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=post_now,
                    state="target_rejected",
                    reason=reason,
                    decision_id=decision.decision_id,
                    decision_json=decision.model_dump_json(),
                    memory_version=committed_version,
                )
            await log("runtime", "target_rejected", reason, decision=decision)
            return RuntimeCycleResult(
                event_id=event.event_id,
                status="target_rejected",
                reason=reason,
                recovered=recovered,
                decision=decision,
                committed_memory_version=committed_version,
                audit_records=tuple(cycle_audit),
            )
        await log("runtime", "target_validated", decision.target.target_id, decision=decision)

        # Assess hard risk using the refreshed post-LLM market and portfolio snapshots
        assess_kwargs: dict[str, Any] = {
            "prior_theses": prior_theses,
            "source_stale_reason": stale_source_reason,
        }
        try:
            sig_params = inspect.signature(self.risk_engine.assess).parameters
            if "event" in sig_params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()
            ):
                assess_kwargs["event"] = event
        except (TypeError, ValueError):
            pass
        assessment = await self.risk_engine.assess(
            decision,
            post_portfolio,
            post_market,
            **assess_kwargs,
        )
        if self.state_store is not None:
            self.state_store.upsert_event_state(
                event_id=event.event_id,
                source_reference=event.source_reference,
                received_at=event.received_timestamp,
                now=_utc(self.clock()),
                state="risk_assessed",
                reason=assessment.reasons[0],
                decision_id=decision.decision_id,
                decision_json=decision.model_dump_json(),
                memory_version=committed_version,
                assessment_id=assessment.assessment_id,
                assessment_json=assessment.model_dump_json(),
            )
        await log(
            "risk",
            assessment.outcome,
            ",".join(assessment.reasons),
            decision=decision,
            assessment=assessment,
        )
        if assessment.outcome != "approve":
            if self.state_store is not None:
                self.state_store.upsert_event_state(
                    event_id=event.event_id,
                    source_reference=event.source_reference,
                    received_at=event.received_timestamp,
                    now=_utc(self.clock()),
                    state="risk_rejected",
                    reason=assessment.reasons[0],
                    decision_id=decision.decision_id,
                    decision_json=decision.model_dump_json(),
                    memory_version=committed_version,
                    assessment_id=assessment.assessment_id,
                    assessment_json=assessment.model_dump_json(),
                )
            return RuntimeCycleResult(
                event_id=event.event_id,
                status="risk_rejected",
                reason=assessment.reasons[0],
                recovered=recovered,
                decision=decision,
                committed_memory_version=committed_version,
                assessment=assessment,
                audit_records=tuple(cycle_audit),
            )

        receipt = await self.shadow_executor.record(decision, assessment)
        final_state: CycleStatus = (
            "shadow_recorded" if receipt.status == "recorded" else "shadow_rejected"
        )
        if self.state_store is not None:
            self.state_store.upsert_event_state(
                event_id=event.event_id,
                source_reference=event.source_reference,
                received_at=event.received_timestamp,
                now=_utc(self.clock()),
                state=final_state,
                reason=receipt.reason,
                decision_id=decision.decision_id,
                decision_json=decision.model_dump_json(),
                memory_version=committed_version,
                assessment_id=assessment.assessment_id,
                assessment_json=assessment.model_dump_json(),
                execution_id=receipt.execution_id,
                receipt_json=receipt.model_dump_json(),
            )
        await log(
            "execution",
            receipt.status,
            receipt.reason,
            decision=decision,
            assessment=assessment,
            receipt=receipt,
        )
        return RuntimeCycleResult(
            event_id=event.event_id,
            status=final_state,
            reason=receipt.reason,
            recovered=recovered,
            decision=decision,
            committed_memory_version=committed_version,
            assessment=assessment,
            receipt=receipt,
            audit_records=tuple(cycle_audit),
        )

    async def recover_incomplete(
        self,
        *,
        max_event_age: timedelta | None = None,
        max_attempts: int = 3,
        llm_timeout_seconds: float | None = 20.0,
        stop_event: asyncio.Event | None = None,
    ) -> tuple[RuntimeCycleResult, ...]:
        """Reconcile any pre-crash incomplete events without blind replay, enforcing timeliness, retry cap, timeout, and cancellation."""
        if self.state_store is None:
            return ()
        eff_max_age = max_event_age if max_event_age is not None else self.max_recovery_event_age
        rows = self.state_store.incomplete_events()
        results: list[RuntimeCycleResult] = []

        async def _wait_for_stop() -> None:
            while True:
                if (stop_event is not None and stop_event.is_set()) or (
                    self.state_store is not None and self.state_store.is_stop_requested()
                ):
                    return
                if stop_event is not None:
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=0.05)
                        return
                    except TimeoutError:
                        pass
                else:
                    await asyncio.sleep(0.05)

        for row in rows:
            if (stop_event is not None and stop_event.is_set()) or (
                self.state_store is not None and self.state_store.is_stop_requested()
            ):
                break
            ev = await self.memory.get_event(row["event_id"])
            if ev is None:
                continue

            committed_decision = await self.memory.decision_for_event(ev.event_id)
            if committed_decision is None:
                now = _utc(self.clock())
                attempts = int(row["attempts"] or 0)
                if attempts >= max_attempts:
                    self.state_store.upsert_event_state(
                        event_id=ev.event_id,
                        source_reference=ev.source_reference,
                        received_at=ev.received_timestamp,
                        now=now,
                        state="recovery_abandoned",
                        reason="recovery_max_attempts_exceeded",
                    )
                    self.state_store.finalize_bundle_members(
                        ev.event_id,
                        now=now,
                        reason_prefix="bundled_recovery_abandoned",
                    )
                    rec = AuditRecord(
                        audit_id=str(uuid4()),
                        occurred_at=now,
                        component="runtime",
                        event_id=ev.event_id,
                        policy_version=self.risk_engine.policy.policy_version,
                        outcome="recovery_abandoned",
                        detail=f"recovery_max_attempts_exceeded: attempts={attempts} max={max_attempts}",
                    )
                    self.state_store.append_audit(rec)
                    await self.audit_sink.append(rec)
                    results.append(
                        RuntimeCycleResult(
                            event_id=ev.event_id,
                            status="recovery_abandoned",
                            reason="recovery_max_attempts_exceeded",
                            recovered=True,
                            audit_records=(rec,),
                        )
                    )
                    continue

                ev_received = _utc(ev.received_timestamp)
                ev_source = (
                    _utc(ev.source_timestamp) if ev.source_timestamp is not None else ev_received
                )
                if (
                    row["state"] == "awaiting_market_quote"
                    and ev_received <= now
                    and ev_source <= now
                    and (now - ev_received) > min(eff_max_age, self.max_quote_wait_age)
                ):
                    exp_reason = "event_expired_awaiting_quote:recovery_validity_window_elapsed"
                    self.state_store.upsert_event_state(
                        event_id=ev.event_id,
                        source_reference=ev.source_reference,
                        received_at=ev.received_timestamp,
                        now=now,
                        state="expired",
                        reason=exp_reason,
                    )
                    self.state_store.finalize_bundle_members(
                        ev.event_id,
                        now=now,
                        reason_prefix="bundled_expired",
                    )
                    rec = AuditRecord(
                        audit_id=str(uuid4()),
                        occurred_at=now,
                        component="runtime",
                        event_id=ev.event_id,
                        policy_version=self.risk_engine.policy.policy_version,
                        outcome="expired",
                        detail=f"{exp_reason}: received_at={ev_received.isoformat()} now={now.isoformat()}",
                    )
                    self.state_store.append_audit(rec)
                    await self.audit_sink.append(rec)
                    results.append(
                        RuntimeCycleResult(
                            event_id=ev.event_id,
                            status="expired",
                            reason=exp_reason,
                            recovered=True,
                            audit_records=(rec,),
                        )
                    )
                    continue

                stale_reason: str | None = None
                if ev_received > now or ev_source > now:
                    stale_reason = "recovery_event_future_timestamp"
                elif (now - ev_received) > eff_max_age:
                    stale_reason = "recovery_event_stale"

                if stale_reason is not None:
                    self.state_store.upsert_event_state(
                        event_id=ev.event_id,
                        source_reference=ev.source_reference,
                        received_at=ev.received_timestamp,
                        now=now,
                        state="recovery_expired",
                        reason=stale_reason,
                    )
                    self.state_store.finalize_bundle_members(
                        ev.event_id,
                        now=now,
                        reason_prefix="bundled_recovery_expired",
                    )
                    rec = AuditRecord(
                        audit_id=str(uuid4()),
                        occurred_at=now,
                        component="runtime",
                        event_id=ev.event_id,
                        policy_version=self.risk_engine.policy.policy_version,
                        outcome="recovery_expired",
                        detail=f"{stale_reason}: received_at={ev_received.isoformat()} now={now.isoformat()}",
                    )
                    self.state_store.append_audit(rec)
                    await self.audit_sink.append(rec)
                    results.append(
                        RuntimeCycleResult(
                            event_id=ev.event_id,
                            status="recovery_expired",
                            reason=stale_reason,
                            recovered=True,
                            audit_records=(rec,),
                        )
                    )
                    continue

            cycle_task = asyncio.create_task(self.run_cycle(ev))
            stop_task = asyncio.create_task(_wait_for_stop())
            try:
                done, _ = await asyncio.wait(
                    {cycle_task, stop_task},
                    timeout=llm_timeout_seconds,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if stop_task in done and not cycle_task.done():
                    cycle_task.cancel()
                    await asyncio.gather(cycle_task, return_exceptions=True)
                    break
                if not done:
                    cycle_task.cancel()
                    await asyncio.gather(cycle_task, return_exceptions=True)
                    raise TimeoutError
                res = cycle_task.result()
                results.append(res.model_copy(update={"recovered": True}))
            except TimeoutError:
                if self.event_filter is not None and hasattr(self.event_filter, "unmark_seen"):
                    self.event_filter.unmark_seen(ev.event_id)
                now_to = _utc(self.clock())
                self.state_store.upsert_event_state(
                    event_id=ev.event_id,
                    source_reference=ev.source_reference,
                    received_at=ev.received_timestamp,
                    now=now_to,
                    state="reasoning_failed",
                    reason="llm_decision_timeout",
                    increment_attempts=True,
                )
                after_to = self.state_store.get_event_state(ev.event_id)
                if after_to is not None and int(after_to["attempts"]) >= max_attempts:
                    self.state_store.finalize_bundle_members(
                        ev.event_id,
                        now=now_to,
                        reason_prefix="bundled_timeout_exhausted",
                    )
                rec = AuditRecord(
                    audit_id=str(uuid4()),
                    occurred_at=now_to,
                    component="agent",
                    event_id=ev.event_id,
                    policy_version=self.risk_engine.policy.policy_version,
                    outcome="reasoning_failed",
                    detail="llm_decision_timeout_during_recovery",
                )
                self.state_store.append_audit(rec)
                await self.audit_sink.append(rec)
                results.append(
                    RuntimeCycleResult(
                        event_id=ev.event_id,
                        status="reasoning_failed",
                        reason="llm_decision_timeout",
                        recovered=True,
                        audit_records=(rec,),
                    )
                )
            finally:
                if not stop_task.done():
                    stop_task.cancel()
                    await asyncio.gather(stop_task, return_exceptions=True)
                if not cycle_task.done():
                    cycle_task.cancel()
                    await asyncio.gather(cycle_task, return_exceptions=True)

        # Reconcile any already-terminal/exhausted bundles whose member marking crashed partway through
        for b_id in self.state_store.unfinalized_bundle_ids():
            if (
                stop_event is not None and stop_event.is_set()
            ) or self.state_store.is_stop_requested():
                break
            b_row = self.state_store.get_event_state(b_id)
            if b_row is None:
                continue
            if b_row["state"] in TERMINAL_EVENT_STATES or (
                b_row["state"] == "reasoning_failed" and int(b_row["attempts"]) >= max_attempts
            ):
                self.state_store.finalize_bundle_members(b_id, now=_utc(self.clock()))

        return tuple(results)


class ShadowRunner:
    """Single-process automated Shadow loop with independent event, quote, and protection tasks."""

    def __init__(
        self,
        *,
        runtime: IntradayEventRuntime,
        ledger: SQLiteShadowLedger,
        observer_store: ObserverStore | None = None,
        quote_store: QuoteStore | None = None,
        quote_bridge_dir: Path | None = None,
        bridge_symbols: tuple[str, ...] = ("EURUSD",),
        ctrader_cli_demo_adapter: Any = None,
        v3_orchestrator: Any = None,
        enforce_fx_weekend_pause: bool = False,
        news_source: Any = None,
        basis: Basis = "live_poll",
        poll_news: bool = False,
        allow_baseline_revisions: bool = True,
        bundle_simultaneous: bool = True,
        news_bundle_window_seconds: float = 60.0,
        news_revision_cooldown_seconds: float = 300.0,
        news_poll_interval_seconds: float = 15.0,
        event_scan_interval_seconds: float = 1.0,
        quote_interval_seconds: float = 0.5,
        protection_interval_seconds: float = 0.5,
        llm_timeout_seconds: float = 20.0,
        max_reasoning_attempts: int = 3,
        max_recovery_event_age_seconds: float = 60.0,
        max_quote_wait_seconds: float | None = None,
        exit_buffer_seconds: float = 0.0,
        exit_drain_timeout_seconds: float = 0.0,
        strict_window_coverage: bool = False,
        close_on_stop: bool = False,
        confirm_handoff: bool = False,
        open_position_quote_outage_alert_seconds: float = 60.0,
        reconcile_fills_before_events: bool | None = None,
        review_policy: ReviewPolicy = ReviewPolicy(),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.runtime = runtime
        self.ledger = ledger
        self.observer_store = observer_store
        self.quote_store = quote_store
        self.quote_bridge_dir = quote_bridge_dir
        self.bridge_symbols = tuple(
            dict.fromkeys(s.strip().upper() for s in bridge_symbols if s.strip())
        ) or ("EURUSD",)
        self.ctrader_cli_demo_adapter = ctrader_cli_demo_adapter
        self.v3_orchestrator = v3_orchestrator
        self.enforce_fx_weekend_pause = enforce_fx_weekend_pause
        self.news_source = news_source
        self.basis: Basis = basis
        self.poll_news = poll_news
        self.allow_baseline_revisions = allow_baseline_revisions
        self.bundle_simultaneous = bundle_simultaneous
        self.news_bundle_window_seconds = news_bundle_window_seconds
        self.news_revision_cooldown_seconds = float(news_revision_cooldown_seconds)
        self.news_poll_interval_seconds = news_poll_interval_seconds
        self.event_scan_interval_seconds = event_scan_interval_seconds
        self.quote_interval_seconds = quote_interval_seconds
        self.protection_interval_seconds = protection_interval_seconds
        self.llm_timeout_seconds = llm_timeout_seconds
        self.max_reasoning_attempts = max_reasoning_attempts
        self.max_recovery_event_age_seconds = max_recovery_event_age_seconds
        if max_quote_wait_seconds is not None:
            self.runtime.max_quote_wait_age = timedelta(seconds=max_quote_wait_seconds)
        self.exit_buffer_seconds = exit_buffer_seconds
        self.exit_drain_timeout_seconds = exit_drain_timeout_seconds
        self.strict_window_coverage = strict_window_coverage
        self.close_on_stop = close_on_stop
        self.confirm_handoff = confirm_handoff
        self.open_position_quote_outage_alert_seconds = open_position_quote_outage_alert_seconds
        self.reconcile_fills_before_events = (
            reconcile_fills_before_events
            if reconcile_fills_before_events is not None
            else (
                quote_store is not None
                or quote_bridge_dir is not None
                or ctrader_cli_demo_adapter is not None
            )
        )
        self.review_policy = ReviewPolicy.model_validate_json(review_policy.model_dump_json())
        self.clock = clock
        self._thesis_ref_mids: dict[tuple[str, int], Decimal] = {}
        self._in_memory_review_dedup: set[str] = set()
        self._in_memory_review_times: dict[str, list[datetime]] = {}
        if self.observer_store is not None and self.runtime.source_health_provider is None:
            self.runtime.source_health_provider = self._check_event_source_health
        self._stop_event = asyncio.Event()
        self._drain_stop_event = asyncio.Event()
        self._event_wakeup = asyncio.Event()
        self._stop_reason: str | None = None
        self._run_started_at: datetime | None = None
        self._run_duration_seconds: float | None = None
        self._idle_event_scan_marker: tuple[Any, ...] | None = None
        self._protection_lock = threading.Lock()
        self._protection_checks_total = 0
        self._protection_checks_valid_quote = 0
        self._protection_checks_unavailable_quote = 0
        self._protection_checks_unavailable_while_open = 0
        self._active_outage: dict[str, Any] | None = None
        self._outage_intervals: list[dict[str, Any]] = []
        self._outage_alerts: list[dict[str, Any]] = []
        self._quote_tail: Any = None
        self._quote_collector: Any = None
        self._quote_bridge_lock = threading.Lock()
        self._quote_bridge_counts: dict[str, int] = {
            "start": 0,
            "quote": 0,
            "stop": 0,
            "rejected": 0,
        }
        self._last_bridge_prune_at: datetime | None = None
        if self.quote_bridge_dir is not None and self.quote_store is not None:
            from .quotes import BridgeQuote, BridgeStart
            from .sources.ctrader_demo import (
                DemoQuoteCollector,
                DirectoryTail,
                prune_old_bridge_quote_files,
            )

            now_init = _utc(self.clock())
            prune_old_bridge_quote_files(self.quote_bridge_dir, now_utc=now_init)
            self._last_bridge_prune_at = now_init
            self._quote_tail = DirectoryTail(
                self.quote_bridge_dir,
                max_active_files=max(4, len(self.bridge_symbols) * 4),
            )
            self._quote_collector = DemoQuoteCollector(
                self.quote_store,
                now_init,
                allow_multiple_sessions=True,
                allow_unclean_session_rollover=True,
                max_start_handshake_age_seconds=3600.0,
                allowed_symbols=frozenset(self.bridge_symbols),
            )
            self._attach_active_bridge_session(now_init, BridgeStart, BridgeQuote)
        self.ledger.stop_reason_provider = self._active_stop_reason
        self.demo_execution_engine: Any = None
        if self.ctrader_cli_demo_adapter is not None and bool(
            getattr(self.ctrader_cli_demo_adapter, "allow_orders", False)
        ):
            from .trading.ctrader_cli_broker import CTraderCliDemoExecutionEngine

            self.demo_execution_engine = CTraderCliDemoExecutionEngine(
                adapter=self.ctrader_cli_demo_adapter,
                risk_policy=self.runtime.risk_engine.policy,
                exit_policy=self.ledger.exit_policy,
                fallback_initial_equity_usd=self.ledger.initial_cash_usd,
                market_provider=lambda _ts: self._current_market(),
                stop_reason_provider=self._active_stop_reason,
                clock=self.clock,
            )
            self.runtime.portfolio_state = self.demo_execution_engine
            self.runtime.shadow_executor = self.demo_execution_engine

    @staticmethod
    def _read_bridge_head_and_tail(
        path: Path, size: int
    ) -> tuple[bytes, bytes, int, list[bytes], bytes] | None:
        with path.open("rb") as fh:
            head = fh.read(8192)
            first_nl = head.find(b"\n")
            if first_nl < 0:
                return None
            first_line = head[:first_nl]
            tail_offset = max(0, size - 65536)
            fh.seek(tail_offset)
            tail_bytes = fh.read(65536)
        last_nl = tail_bytes.rfind(b"\n")
        complete_tail = tail_bytes[:last_nl] if last_nl >= 0 else b""
        remainder = tail_bytes[last_nl + 1 :] if last_nl >= 0 else tail_bytes
        tail_lines = complete_tail.split(b"\n") if complete_tail else []
        if tail_offset > 0 and tail_lines:
            tail_lines = tail_lines[1:]
        consumed_offset = tail_offset + last_nl + 1 if last_nl >= 0 else tail_offset
        return first_line, remainder, consumed_offset, tail_lines, complete_tail

    def _attach_active_bridge_session(
        self, now: datetime, start_cls: Any, quote_cls: Any = None
    ) -> None:
        if (
            self.quote_bridge_dir is None
            or self.quote_store is None
            or self._quote_tail is None
            or self._quote_collector is None
        ):
            return
        candidates = sorted(
            self.quote_bridge_dir.resolve().glob("quotes-*.jsonl"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        if not candidates:
            return
        allowed_syms = set(self.bridge_symbols)
        attached_syms: set[str] = set()
        for cand in candidates:
            if len(attached_syms) >= len(allowed_syms):
                break
            try:
                st = cand.stat()
                info = self._read_bridge_head_and_tail(cand, st.st_size)
                if info is None:
                    continue
                first_line, remainder, consumed_offset, tail_lines, _ = info
                first_obj = json.loads(first_line.decode("utf-8"))
                if first_obj.get("kind") != "start":
                    continue
                if any(
                    b'"stop"' in ln and json.loads(ln.decode("utf-8")).get("kind") == "stop"
                    for ln in tail_lines
                    if ln
                ):
                    continue
                start_item = start_cls.model_validate(first_obj)
                if start_item.symbol not in allowed_syms or start_item.symbol in attached_syms:
                    continue
                if now > start_item.started_at + timedelta(seconds=start_item.duration_seconds):
                    continue
                self._quote_tail.ignored.discard(cand)
                self._quote_tail.files[cand] = (st.st_ino, consumed_offset, remainder)
                already_exists = self.quote_store.has_session(str(start_item.session_id))
                if not already_exists:
                    self.quote_store.start(start_item, now, basis="live_poll")
                    self._quote_bridge_counts["start"] += 1
                self._quote_collector.session = start_item
                self._quote_collector.stopped = False
                attached_syms.add(start_item.symbol)
                if quote_cls is not None and tail_lines:
                    last_seq = self.quote_store.last_sequence(str(start_item.session_id))
                    for raw_ln_b in tail_lines:
                        if not raw_ln_b:
                            continue
                        raw_ln = raw_ln_b.decode("utf-8")
                        obj = json.loads(raw_ln)
                        if obj.get("kind") != "quote":
                            continue
                        seq_val = int(obj.get("sequence", 0))
                        if seq_val <= last_seq:
                            continue
                        q_item = quote_cls.model_validate(obj)
                        if now - q_item.source_at <= timedelta(seconds=5):
                            self.quote_store.record(q_item, now, raw_ln)
                            self._quote_bridge_counts["quote"] += 1
                            last_seq = seq_val
            except Exception as exc:
                logger.warning("attach_active_bridge_session_skipped: %s", exc)

    def _active_stop_reason(self, now: datetime | None = None) -> str | None:
        check_now = _utc(now or self.clock())
        if self._stop_reason is not None:
            return self._stop_reason
        if self._stop_event.is_set():
            return "runner_stop_requested"
        if self.ctrader_cli_demo_adapter is not None:
            halted = getattr(self.ctrader_cli_demo_adapter, "halted_reason", None)
            if halted:
                return f"demo_broker_reconcile_halted:{halted}"
            if bool(getattr(self.ctrader_cli_demo_adapter, "manual_unlock_required", False)):
                return "demo_broker_manual_unlock_required"
        if self.enforce_fx_weekend_pause and is_fx_weekend_closed(check_now):
            return "fx_weekend_market_closed"
        required_window = float(self.ledger.exit_policy.max_holding_seconds) + float(
            self.exit_buffer_seconds
        )
        enforce_window = self.strict_window_coverage or self.exit_buffer_seconds > 0.0
        if self._run_started_at is not None and self._run_duration_seconds is not None:
            run_end = self._run_started_at + timedelta(seconds=self._run_duration_seconds)
            if check_now >= run_end:
                return "runner_duration_expired"
            if enforce_window:
                remaining_run = (run_end - check_now).total_seconds()
                if remaining_run < required_window:
                    return "insufficient_remaining_run_window_for_new_risk"
        is_rotating_continuous_bridge = (
            self._run_duration_seconds is None
            and self._quote_collector is not None
            and bool(getattr(self._quote_collector, "allow_multiple_sessions", False))
        )
        if enforce_window and self.quote_store is not None and not is_rotating_continuous_bridge:
            bridge_rem = self.quote_store.active_session_remaining_seconds(
                check_now, basis=self.basis
            )
            if bridge_rem is not None and bridge_rem < required_window:
                return "insufficient_quote_bridge_window_for_new_risk"
        return None

    def stop(
        self,
        *,
        reason: str = "runner_stop_requested",
        close_on_stop: bool | None = None,
        confirm_handoff: bool | None = None,
    ) -> None:
        now = _utc(self.clock())
        if close_on_stop is not None:
            self.close_on_stop = close_on_stop
        if confirm_handoff is not None:
            self.confirm_handoff = confirm_handoff
        self._stop_reason = reason
        self._stop_event.set()
        if self.runtime.state_store is not None:
            self.runtime.state_store.request_stop(now, reason=reason)
        if self.demo_execution_engine is not None:
            cancelled = self.demo_execution_engine.cancel_risk_increasing_pending_orders(
                now=now, reason=f"cancelled_on_{reason}"
            )
            if self.close_on_stop:
                self.demo_execution_engine.request_protective_exit_on_stop(
                    now=now, reason=f"protective_exit_on_{reason}"
                )
        else:
            cancelled = self.ledger.cancel_risk_increasing_pending_orders(
                now=now, reason=f"cancelled_on_{reason}"
            )
            if self.close_on_stop:
                self.ledger.request_protective_exit_on_stop(
                    now=now, reason=f"protective_exit_on_{reason}"
                )
        if self.runtime.state_store is not None:
            for item in cancelled:
                ev_id = self.runtime.state_store.mark_order_cancelled(
                    item["execution_id"], item["reason"], now
                )
                rec = AuditRecord(
                    audit_id=str(uuid4()),
                    occurred_at=now,
                    component="execution",
                    event_id=ev_id,
                    decision_id=item["decision_id"],
                    target_id=item["target_id"],
                    execution_id=item["execution_id"],
                    policy_version=self.runtime.risk_engine.policy.policy_version,
                    cost_model_version=self.ledger.cost_model.name,
                    outcome="order_cancelled",
                    detail=item["reason"],
                )
                self.runtime.state_store.append_audit(rec)

    def _poll_quote_bridge_sync(self) -> None:
        if self._quote_tail is None or self._quote_collector is None:
            return
        with self._quote_bridge_lock:
            now_poll = _utc(self.clock())
            for raw in self._quote_tail.poll():
                outcome = self._quote_collector.accept(raw, _utc(self.clock()))
                self._quote_bridge_counts[outcome] = self._quote_bridge_counts.get(outcome, 0) + 1
            if self._quote_collector.session is None or self._quote_collector.stopped:
                from .quotes import BridgeQuote, BridgeStart

                self._attach_active_bridge_session(now_poll, BridgeStart, BridgeQuote)
            if (
                self.quote_bridge_dir is not None
                and self._last_bridge_prune_at is not None
                and (now_poll - self._last_bridge_prune_at) >= timedelta(seconds=3600)
            ):
                from .sources.ctrader_demo import prune_old_bridge_quote_files

                prune_old_bridge_quote_files(
                    self.quote_bridge_dir,
                    now_utc=now_poll,
                    ignored=self._quote_tail.ignored,
                )
                self._last_bridge_prune_at = now_poll

    def _current_market(self) -> MarketSnapshot:
        self._poll_quote_bridge_sync()
        now = _utc(self.clock())
        if self.quote_store is not None:
            return build_market_snapshot(self.quote_store, now, basis=self.basis)
        return self.runtime.market_provider(now)

    async def step_quotes_and_fills(
        self, *, stop_reason: str | None = None
    ) -> tuple[tuple[ShadowFill, ...], tuple[ShadowFill, ...]]:
        """Execute one quote-driven protective exit + pending fill + mark-to-market cycle."""
        market = await asyncio.to_thread(self._current_market)
        if self.runtime.state_store is not None:
            qc = validate_market_quote(
                market,
                as_of=_utc(self.clock()),
                policy=self.ledger.exit_policy.quote_quality_policy("EUR/USD"),
            )
            if qc.valid:
                self._event_wakeup.set()
        if self.demo_execution_engine is not None:
            exit_fills, target_fills = await asyncio.to_thread(
                self.demo_execution_engine.step_broker_events_and_protection,
                market,
                stop_reason=stop_reason,
            )
            cost_ver = "ctrader_cli_demo_confirmed"
        else:
            exit_fills = await asyncio.to_thread(self.ledger.evaluate_protective_exits, market)
            target_fills = await asyncio.to_thread(
                self.ledger.fill_pending,
                market,
                risk_policy=self.runtime.risk_engine.policy,
                stop_reason=stop_reason,
            )
            cost_ver = self.ledger.cost_model.name
        if self.runtime.state_store is not None:
            for fill in (*exit_fills, *target_fills):
                self.runtime.state_store.mark_fill_completed(fill)
                rec = AuditRecord(
                    audit_id=str(uuid4()),
                    occurred_at=fill.filled_at,
                    component="execution",
                    decision_id=fill.decision_id,
                    target_id=fill.target_id,
                    execution_id=fill.execution_id,
                    fill_id=fill.fill_id,
                    policy_version=self.runtime.risk_engine.policy.policy_version,
                    cost_model_version=cost_ver,
                    outcome=fill.kind,
                    detail=f"reason={fill.reason} delta={fill.delta_quantity} price={fill.fill_price}",
                )
                self.runtime.state_store.append_audit(rec)
                await self.runtime.audit_sink.append(rec)
        return exit_fills, target_fills

    def _record_protection_check(
        self, now: datetime, market: MarketSnapshot | None, *, position_open: bool
    ) -> None:
        quote_check = validate_market_quote(
            market,
            as_of=now,
            policy=self.ledger.exit_policy.quote_quality_policy("EUR/USD"),
        )
        alert_to_persist: tuple[str, str] | None = None
        with self._protection_lock:
            self._protection_checks_total += 1
            if quote_check.valid:
                self._protection_checks_valid_quote += 1
                if self._active_outage is not None:
                    start_dt: datetime = self._active_outage["started_dt"]
                    self._outage_intervals.append(
                        {
                            "started_at": self._active_outage["started_at"],
                            "ended_at": now.isoformat(),
                            "duration_seconds": round(
                                max(0.0, (now - start_dt).total_seconds()), 4
                            ),
                            "reason": self._active_outage["reason"],
                            "position_open": self._active_outage["position_open"],
                        }
                    )
                    self._active_outage = None
            else:
                self._protection_checks_unavailable_quote += 1
                if position_open:
                    self._protection_checks_unavailable_while_open += 1
                if self._active_outage is None:
                    self._active_outage = {
                        "started_at": now.isoformat(),
                        "started_dt": now,
                        "reason": quote_check.reason,
                        "position_open": position_open,
                        "alert_emitted": False,
                    }
                elif position_open:
                    self._active_outage["position_open"] = True
                if (
                    self._active_outage is not None
                    and self._active_outage.get("position_open")
                    and not self._active_outage.get("alert_emitted")
                ):
                    outage_dur = max(0.0, (now - self._active_outage["started_dt"]).total_seconds())
                    if outage_dur >= float(self.open_position_quote_outage_alert_seconds):
                        self._active_outage["alert_emitted"] = True
                        detail = (
                            f"outage_seconds={round(outage_dur, 3)} "
                            f"started_at={self._active_outage['started_at']} "
                            f"quote_reason={quote_check.reason}"
                        )
                        self._outage_alerts.append(
                            {
                                "emitted_at": now.isoformat(),
                                "outage_seconds": round(outage_dur, 4),
                                "quote_reason": quote_check.reason,
                            }
                        )
                        alert_to_persist = ("open_position_quote_outage_alert", detail)
        if alert_to_persist is not None:
            self.ledger.record_fault(
                stage="protection_monitor",
                reason=alert_to_persist[0],
                detail=alert_to_persist[1],
                now=now,
            )

    def _finalize_protection_coverage(self, stopped_at: datetime) -> dict[str, Any]:
        with self._protection_lock:
            if self._active_outage is not None:
                start_dt: datetime = self._active_outage["started_dt"]
                self._outage_intervals.append(
                    {
                        "started_at": self._active_outage["started_at"],
                        "ended_at": stopped_at.isoformat(),
                        "duration_seconds": round(
                            max(0.0, (stopped_at - start_dt).total_seconds()), 4
                        ),
                        "reason": self._active_outage["reason"],
                        "position_open": self._active_outage["position_open"],
                    }
                )
                self._active_outage = None
            max_outage = max(
                (float(item["duration_seconds"]) for item in self._outage_intervals),
                default=0.0,
            )
            return {
                "total_protection_checks": self._protection_checks_total,
                "valid_quote_checks": self._protection_checks_valid_quote,
                "unavailable_quote_checks": self._protection_checks_unavailable_quote,
                "unavailable_checks_while_position_open": self._protection_checks_unavailable_while_open,
                "outage_interval_count": len(self._outage_intervals),
                "max_outage_seconds": max_outage,
                "outage_intervals": list(self._outage_intervals),
            }

    async def step_protection(self) -> tuple[int, tuple[ShadowFill, ...]]:
        """Execute one timer-driven order expiry and protective exit check without acquiring the LLM lock."""
        now = _utc(self.clock())
        market = await asyncio.to_thread(self._current_market)
        if self.demo_execution_engine is not None:
            open_qty = await asyncio.to_thread(self.demo_execution_engine.open_quantity_eur)
            pos_open = open_qty != Decimal("0")
            check_now = _utc(self.clock())
            self._record_protection_check(check_now, market, position_open=pos_open)
            exit_fills, target_fills = await asyncio.to_thread(
                self.demo_execution_engine.step_broker_events_and_protection,
                market,
                stop_reason=self._stop_reason,
            )
            if self.runtime.state_store is not None:
                for fill in (*exit_fills, *target_fills):
                    self.runtime.state_store.mark_fill_completed(fill)
                    rec = AuditRecord(
                        audit_id=str(uuid4()),
                        occurred_at=fill.filled_at,
                        component="execution",
                        decision_id=fill.decision_id,
                        target_id=fill.target_id,
                        execution_id=fill.execution_id,
                        fill_id=fill.fill_id,
                        policy_version=self.runtime.risk_engine.policy.policy_version,
                        cost_model_version="ctrader_cli_demo_confirmed",
                        outcome=fill.kind,
                        detail=f"reason={fill.reason} delta={fill.delta_quantity} price={fill.fill_price}",
                    )
                    self.runtime.state_store.append_audit(rec)
                    await self.runtime.audit_sink.append(rec)
            await self._step_v3_orchestrator(now=check_now)
            return 0, exit_fills

        expired = await asyncio.to_thread(self.ledger.expire_pending_orders, now=now)
        acct = await asyncio.to_thread(
            lambda: self.ledger.db.execute(
                "SELECT quantity_eur FROM shadow_account WHERE id=1"
            ).fetchone()
        )
        pos_open = acct is not None and Decimal(acct["quantity_eur"]) != Decimal("0")
        check_now = _utc(self.clock())
        self._record_protection_check(check_now, market, position_open=pos_open)
        exit_fills = await asyncio.to_thread(self.ledger.evaluate_protective_exits, market)
        if self.runtime.state_store is not None:
            for fill in exit_fills:
                self.runtime.state_store.mark_fill_completed(fill)
                rec = AuditRecord(
                    audit_id=str(uuid4()),
                    occurred_at=fill.filled_at,
                    component="execution",
                    fill_id=fill.fill_id,
                    policy_version=self.runtime.risk_engine.policy.policy_version,
                    cost_model_version=self.ledger.cost_model.name,
                    outcome="protective_exit",
                    detail=f"reason={fill.reason} delta={fill.delta_quantity} price={fill.fill_price}",
                )
                self.runtime.state_store.append_audit(rec)
                await self.runtime.audit_sink.append(rec)
        if self.ctrader_cli_demo_adapter is not None:
            await asyncio.to_thread(self.ctrader_cli_demo_adapter.reconcile)
        await self._step_v3_orchestrator(now=check_now)
        return expired, exit_fills

    async def _step_v3_orchestrator(self, *, now: datetime) -> None:
        """Advance multi-asset Track A watchlines, Track B XAU/USD ORB, and Qullamaggie exits."""
        if self.v3_orchestrator is None:
            return
        try:
            market = await asyncio.to_thread(self._current_market)
            port = await self.runtime._snapshot_portfolio(market)
            free_margin = port.equity
            is_live = False
            if self.ctrader_cli_demo_adapter is not None:
                snap_rec = await asyncio.to_thread(self.ctrader_cli_demo_adapter.reconcile)
                if snap_rec.broker_equity_usd is not None and snap_rec.broker_equity_usd > Decimal(
                    "0"
                ):
                    used = snap_rec.broker_margin_used_usd or Decimal("0")
                    free_margin = max(Decimal("0"), snap_rec.broker_equity_usd - used)
                halted = getattr(self.ctrader_cli_demo_adapter, "halted_reason", None)
                if halted and "live_account" in str(halted):
                    is_live = True
            await asyncio.to_thread(
                self.v3_orchestrator.step_qullamaggie_exits,
                portfolio=port,
                free_margin_usd=free_margin,
                is_live_account=is_live,
                now=now,
            )
            if self._active_stop_reason(now) is None:
                await asyncio.to_thread(
                    self.v3_orchestrator.step_watchlines_and_orb,
                    portfolio=port,
                    free_margin_usd=free_margin,
                    is_live_account=is_live,
                    now=now,
                )
        except Exception as exc:
            logger.warning("v3_orchestrator_step_warning: %s", exc)

    async def step_events(self) -> tuple[RuntimeCycleResult, ...]:
        """Scan ObserverStore for unprocessed revisions, reconcile bound/in-progress cycles, bundle simultaneous releases durably, and run cycles."""
        if self.observer_store is None:
            return ()
        ostore = self.observer_store
        from .observer import revision_event_id
        from .sources.english_tier1 import (
            EURUSDEventFilter,
            EventBundle,
            bundle_simultaneous_events,
            format_revision_marginal_delta,
        )

        now = _utc(self.clock())
        obs_change: tuple[int, int, str | None, bool] | None = None
        state_store = self.runtime.state_store
        if state_store is not None:
            obs_change = await asyncio.to_thread(ostore.change_marker, as_of=now)
            st_marker = state_store.event_state_marker()
            cur_marker = (
                obs_change[0],
                obs_change[1],
                obs_change[2],
                st_marker,
                self.allow_baseline_revisions,
            )
            if not obs_change[3] and self._idle_event_scan_marker == cur_marker:
                return ()

        async def _find_revision_baseline_and_delta(
            rev_item: Any,
        ) -> tuple[Any | None, str | None]:
            if rev_item.revision < 2 or rev_item.record.kind != "news":
                return None, None
            hist = await asyncio.to_thread(
                ostore.history,
                rev_item.record.kind,
                rev_item.record.source_id,
                provider=rev_item.provider,
                basis=rev_item.basis,
                as_of=now,
            )
            prior_revs = [h for h in hist if h.revision < rev_item.revision]
            if not prior_revs:
                return None, None
            baseline_rev = prior_revs[-1]
            if state_store is not None:
                for cand in reversed(prior_revs):
                    cand_row = state_store.get_event_state(revision_event_id(cand))
                    if cand_row is None or (
                        str(cand_row["state"]) != "filtered_out"
                        or str(cand_row["reason"])
                        not in {
                            "rapid_revision_cooldown",
                            "revision_no_substantive_text_delta",
                        }
                    ):
                        baseline_rev = cand
                        break
            delta_block = format_revision_marginal_delta(rev_item, baseline_rev)
            return baseline_rev, delta_block

        def _apply_revision_delta(ev_item: Event, delta_block: str | None) -> Event:
            if not delta_block or "[REVISION r" in ev_item.raw_text:
                return ev_item
            return ev_item.model_copy(
                update={
                    "raw_text": f"{delta_block}\n\n[FULL UPDATED ARTICLE TEXT]\n{ev_item.raw_text}"
                }
            )

        async def _enrich_revision_delta(rev_item: Any, ev_item: Event) -> Event:
            if rev_item.revision < 2 or rev_item.record.kind != "news":
                return ev_item
            if "[REVISION r" in ev_item.raw_text:
                return ev_item
            _, delta_block = await _find_revision_baseline_and_delta(rev_item)
            return _apply_revision_delta(ev_item, delta_block)

        revisions = await asyncio.to_thread(
            ostore.revisions,
            basis=self.basis,
            as_of=now,
            limit=200,
        )
        active_filter = (
            self.runtime.event_filter
            if isinstance(self.runtime.event_filter, EURUSDEventFilter)
            else EURUSDEventFilter(clock=self.clock)
        )
        eligible_pairs: list[tuple[Any, Event]] = []
        pending_in_progress_ids: list[str] = []
        pending_seen: set[str] = set()
        revisions_by_ev_id: dict[str, Any] = {}

        def _is_exhausted_or_terminal(row: sqlite3.Row | None) -> bool:
            if row is None:
                return False
            return bool(
                row["state"] in TERMINAL_EVENT_STATES
                or (
                    row["state"] == "reasoning_failed"
                    and int(row["attempts"]) >= self.max_reasoning_attempts
                )
            )

        broke_on_stop = False
        for rev in revisions:
            if self._stop_event.is_set() or (
                self.runtime.state_store is not None
                and self.runtime.state_store.is_stop_requested()
            ):
                broke_on_stop = True
                break
            ev_id = revision_event_id(rev)
            revisions_by_ev_id[ev_id] = rev
            if self.runtime.state_store is not None:
                bound_bundle_id = self.runtime.state_store.get_bound_bundle_id(ev_id)
                if bound_bundle_id is not None:
                    member_row = self.runtime.state_store.get_event_state(ev_id)
                    bundle_row = self.runtime.state_store.get_event_state(bound_bundle_id)
                    if (
                        member_row is None
                        or member_row["state"] != "bundled"
                        or (bundle_row is not None and not _is_exhausted_or_terminal(bundle_row))
                    ) and bound_bundle_id not in pending_seen:
                        pending_seen.add(bound_bundle_id)
                        pending_in_progress_ids.append(bound_bundle_id)
                    continue

                existing = self.runtime.state_store.get_event_state(ev_id)
                if existing is not None:
                    if _is_exhausted_or_terminal(existing):
                        continue
                    if ev_id not in pending_seen:
                        pending_seen.add(ev_id)
                        pending_in_progress_ids.append(ev_id)
                    continue

            active_filter.unmark_seen(ev_id)
            f_res, ev = active_filter.evaluate_revision(rev, checked_at=_utc(self.clock()))
            if not self.allow_baseline_revisions:
                sighting = await asyncio.to_thread(
                    self.observer_store.first_sighting_state,
                    provider=rev.provider,
                    basis=rev.basis,
                    kind=rev.record.kind,
                    source_id=rev.record.source_id,
                    revision=rev.revision,
                )
                is_pre_run = (
                    self._run_started_at is not None and rev.received_at < self._run_started_at
                )
                if sighting == "baseline" or is_pre_run:
                    if self.runtime.state_store is not None:
                        b_reason = (
                            "baseline_snapshot_not_live_arrival"
                            if ev is not None
                            else f"baseline_{f_res.reason}"
                        )
                        self.runtime.state_store.upsert_event_state(
                            event_id=ev_id,
                            source_reference=rev.record.source_url,
                            received_at=rev.received_at,
                            now=_utc(self.clock()),
                            state="filtered_out",
                            reason=b_reason,
                        )
                    continue
            if ev is None:
                if self.runtime.state_store is not None:
                    self.runtime.state_store.upsert_event_state(
                        event_id=ev_id,
                        source_reference=rev.record.source_url,
                        received_at=rev.received_at,
                        now=_utc(self.clock()),
                        state="filtered_out",
                        reason=f_res.reason,
                    )
                continue
            if rev.revision >= 2 and rev.record.kind == "news":
                baseline_rev, delta_block = await _find_revision_baseline_and_delta(rev)
                if rev.provider not in {"ecb", "fed", "us_bea"} and baseline_rev is not None:
                    if delta_block is None:
                        if self.runtime.state_store is not None:
                            self.runtime.state_store.upsert_event_state(
                                event_id=ev_id,
                                source_reference=rev.record.source_url,
                                received_at=rev.received_at,
                                now=_utc(self.clock()),
                                state="filtered_out",
                                reason="revision_no_substantive_text_delta",
                            )
                        continue
                    gap_s = (rev.available_at - baseline_rev.available_at).total_seconds()
                    if (
                        self.news_revision_cooldown_seconds > 0
                        and 0 <= gap_s < self.news_revision_cooldown_seconds
                    ):
                        if self.runtime.state_store is not None:
                            self.runtime.state_store.upsert_event_state(
                                event_id=ev_id,
                                source_reference=rev.record.source_url,
                                received_at=rev.received_at,
                                now=_utc(self.clock()),
                                state="filtered_out",
                                reason="rapid_revision_cooldown",
                            )
                        continue
                ev = _apply_revision_delta(ev, delta_block)
            eligible_pairs.append((rev, ev))

        results: list[RuntimeCycleResult] = []

        async def _execute_event_cycle(ev_obj: Event, *, is_bundled: bool) -> None:
            active_filter.unmark_seen(ev_obj.event_id)
            if self.reconcile_fills_before_events:
                # Reconcile pending fills and protective exits BEFORE assembling AgentContext so newly
                # fillable orders do not look stale/pending to the next event cycle.
                try:
                    await self.step_quotes_and_fills(stop_reason=self._stop_reason)
                except Exception as exc:
                    logger.warning("pre_event_quote_fill_reconcile_warning: %s", exc)
            try:
                cycle_res = await asyncio.wait_for(
                    self.runtime.run_cycle(ev_obj),
                    timeout=self.llm_timeout_seconds,
                )
                results.append(cycle_res)
                if (
                    self.v3_orchestrator is not None
                    and cycle_res.decision is not None
                    and not cycle_res.reused
                ):
                    try:
                        v3_port = await self.runtime._snapshot_portfolio(self._current_market())
                        await asyncio.to_thread(
                            self.v3_orchestrator.on_macro_catalyst_decision,
                            event=ev_obj,
                            decision=cycle_res.decision,
                            equity_usd=v3_port.equity,
                            now=_utc(self.clock()),
                        )
                    except Exception as exc:
                        logger.warning("v3_macro_route_warning: %s", exc)
                if is_bundled and self.runtime.state_store is not None:
                    b_state = self.runtime.state_store.get_event_state(ev_obj.event_id)
                    if _is_exhausted_or_terminal(b_state):
                        self.runtime.state_store.finalize_bundle_members(
                            ev_obj.event_id,
                            now=_utc(self.clock()),
                        )
            except TimeoutError:
                active_filter.unmark_seen(ev_obj.event_id)
                if self.runtime.state_store is not None:
                    for m_row in self.runtime.state_store.bundle_members(ev_obj.event_id):
                        active_filter.unmark_seen(str(m_row["member_event_id"]))
                    self.runtime.state_store.upsert_event_state(
                        event_id=ev_obj.event_id,
                        source_reference=ev_obj.source_reference,
                        received_at=ev_obj.received_timestamp,
                        now=_utc(self.clock()),
                        state="reasoning_failed",
                        reason="llm_decision_timeout",
                        increment_attempts=True,
                    )
                    if is_bundled:
                        b_after = self.runtime.state_store.get_event_state(ev_obj.event_id)
                        if (
                            b_after is not None
                            and int(b_after["attempts"]) >= self.max_reasoning_attempts
                        ):
                            self.runtime.state_store.finalize_bundle_members(
                                ev_obj.event_id,
                                now=_utc(self.clock()),
                                reason_prefix="bundled_timeout_exhausted",
                            )
                    rec = AuditRecord(
                        audit_id=str(uuid4()),
                        occurred_at=_utc(self.clock()),
                        component="agent",
                        event_id=ev_obj.event_id,
                        outcome="reasoning_failed",
                        detail="llm_decision_timeout",
                    )
                    self.runtime.state_store.append_audit(rec)
                    await self.runtime.audit_sink.append(rec)

        # Phase A: Reconcile already-bound bundles and in-progress singletons without regrouping
        if pending_in_progress_ids or eligible_pairs or broke_on_stop:
            self._idle_event_scan_marker = None
        elif state_store is not None and obs_change is not None and not obs_change[3]:
            self._idle_event_scan_marker = (
                obs_change[0],
                obs_change[1],
                obs_change[2],
                state_store.event_state_marker(),
                self.allow_baseline_revisions,
            )
        else:
            self._idle_event_scan_marker = None

        if self.runtime.state_store is not None:
            for p_id in pending_in_progress_ids:
                if self._stop_event.is_set() or self.runtime.state_store.is_stop_requested():
                    break
                p_row = self.runtime.state_store.get_event_state(p_id)
                p_committed = await self.runtime.memory.decision_for_event(p_id)
                has_members = bool(self.runtime.state_store.bundle_members(p_id))
                if p_row is not None and p_row["state"] in TERMINAL_EVENT_STATES:
                    if has_members:
                        self.runtime.state_store.finalize_bundle_members(
                            p_id, now=_utc(self.clock())
                        )
                    continue
                if (
                    p_row is not None
                    and p_row["state"] == "reasoning_failed"
                    and p_committed is None
                    and int(p_row["attempts"]) >= self.max_reasoning_attempts
                ):
                    if has_members:
                        self.runtime.state_store.finalize_bundle_members(
                            p_id,
                            now=_utc(self.clock()),
                            reason_prefix="bundled_attempts_exhausted",
                        )
                    continue

                p_ev = await self.runtime.memory.get_event(p_id)
                if p_ev is None and p_id in revisions_by_ev_id:
                    active_filter.unmark_seen(p_id)
                    _, p_ev = active_filter.evaluate_revision(
                        revisions_by_ev_id[p_id], checked_at=_utc(self.clock())
                    )
                    if p_ev is not None:
                        p_ev = await _enrich_revision_delta(revisions_by_ev_id[p_id], p_ev)
                if p_ev is None:
                    continue
                await _execute_event_cycle(p_ev, is_bundled=has_members)

        if not eligible_pairs:
            return tuple(results)

        # Phase B: Group brand-new eligible events and persist bundle membership BEFORE model/execution
        if self.bundle_simultaneous:
            bundles = bundle_simultaneous_events(
                eligible_pairs,
                news_bundle_window_seconds=self.news_bundle_window_seconds,
            )
        else:
            bundles = tuple(
                EventBundle(event=ev_item, constituents=((rev_item, ev_item),))
                for rev_item, ev_item in eligible_pairs
            )

        for bundle in bundles:
            if self._stop_event.is_set() or (
                self.runtime.state_store is not None
                and self.runtime.state_store.is_stop_requested()
            ):
                break
            ev = bundle.event
            if bundle.is_bundled:
                await self.runtime.memory.record_event(ev)
                if self.runtime.state_store is not None:
                    self.runtime.state_store.bind_bundle_members(
                        bundle_event=ev,
                        members=tuple(
                            (revision_event_id(rev_c), ev_c) for rev_c, ev_c in bundle.constituents
                        ),
                        now=_utc(self.clock()),
                    )
                    existing_bundle = self.runtime.state_store.get_event_state(ev.event_id)
                    if _is_exhausted_or_terminal(existing_bundle):
                        self.runtime.state_store.finalize_bundle_members(
                            ev.event_id,
                            now=_utc(self.clock()),
                        )
                        continue
            await _execute_event_cycle(ev, is_bundled=bundle.is_bundled)
        return tuple(results)

    def _check_event_source_health(self, event: Event, as_of: datetime) -> str | None:
        if self.observer_store is None:
            return None
        provider_prefix = event.event_id.split(":", 1)[0] if ":" in event.event_id else ""
        if not provider_prefix:
            provider_prefix = event.source.split("_", 1)[0]
        reports = evaluate_observer_stream_health(
            self.observer_store,
            as_of=as_of,
            basis=self.basis,
            provider=provider_prefix or None,
        )
        matching = [r for r in reports if r["provider"] == provider_prefix]
        for rep in matching:
            if not rep.get("allows_new_risk", True):
                return f"{rep['provider']}:{rep['stream']}:{rep['health_status']}"
        return None

    async def step_reviews(self) -> tuple[RuntimeCycleResult, ...]:
        """Evaluate stateful thesis triggers (structured price levels, review_at, excursion, periodic) without faking news."""
        if not self.review_policy.enabled:
            return ()

        def _is_stopped(ts: datetime) -> bool:
            if self._stop_event.is_set() or self._active_stop_reason(ts) is not None:
                return True
            if (
                self.runtime.state_store is not None
                and self.runtime.state_store.active_stop_reason(ts) is not None
            ):
                return True
            return False

        now = _utc(self.clock())
        if _is_stopped(now):
            return ()

        market = await asyncio.to_thread(self._current_market)
        # Fetching a snapshot advances the real clock. Validate at observation
        # completion, while retaining the strict future/stale quote checks.
        now = _utc(self.clock())
        if _is_stopped(now):
            return ()
        qc = validate_market_quote(
            market,
            as_of=now,
            policy=self.runtime.risk_engine.policy.quote_quality_policy("EUR/USD"),
        )
        if not qc.valid:
            return ()
        quote = next((q for q in market.quotes if q.instrument == "EUR/USD"), None)
        if quote is None:
            return ()
        bid = quote.bid
        ask = quote.ask
        mid = (bid + ask) / Decimal("2")

        store = self.runtime.state_store
        risk_pol = getattr(self.runtime.risk_engine, "policy", None)
        allowed_sessions = getattr(risk_pol, "allowed_entry_sessions", None)

        review_window_start: datetime | None = (
            trading_day_window(
                now,
                tz_name=getattr(risk_pol, "trading_timezone", "America/New_York"),
                close_hour=getattr(risk_pol, "daily_close_hour", 16),
                close_minute=getattr(risk_pol, "daily_close_minute", 55),
                rollover_hour=getattr(risk_pol, "rollover_hour", 17),
                rollover_minute=getattr(risk_pol, "rollover_minute", 0),
            )[1]
            if self._run_duration_seconds is None
            else None
        )

        def _total_reviews() -> int:
            if store is not None:
                return store.count_reviews(since=review_window_start)
            if review_window_start is not None:
                return sum(
                    sum(1 for ts in v if ts >= review_window_start)
                    for v in self._in_memory_review_times.values()
                )
            return sum(len(v) for v in self._in_memory_review_times.values())

        def _thesis_reviews(tid: str) -> int:
            if store is not None:
                return store.count_reviews(thesis_id=tid, since=review_window_start)
            ts_list = self._in_memory_review_times.get(tid, ())
            if review_window_start is not None:
                return sum(1 for ts in ts_list if ts >= review_window_start)
            return len(ts_list)

        def _last_thesis_trigger(tid: str) -> datetime | None:
            if store is not None:
                return store.last_review_triggered_at(thesis_id=tid)
            ts_list = self._in_memory_review_times.get(tid)
            return ts_list[-1] if ts_list else None

        def _has_dedup(dkey: str) -> bool:
            if store is not None:
                return store.has_review_dedup_key(dkey)
            return dkey in self._in_memory_review_dedup

        if _total_reviews() >= self.review_policy.max_total_review_calls:
            return ()

        mem_snap = await self.runtime.memory.snapshot(as_of=now)
        rev_portfolio = await self.runtime._snapshot_portfolio(market)
        has_open_pos = any(
            p.instrument == "EUR/USD" and p.quantity != 0 for p in rev_portfolio.positions
        ) or bool(rev_portfolio.pending_order_ids)
        results: list[RuntimeCycleResult] = []

        for thesis in mem_snap.theses:
            now_iter = _utc(self.clock())
            if _is_stopped(now_iter):
                break
            if _total_reviews() >= self.review_policy.max_total_review_calls:
                break
            if thesis.status != "active" or "EUR/USD" not in thesis.instruments:
                continue
            if _thesis_reviews(thesis.thesis_id) >= self.review_policy.max_reviews_per_thesis:
                continue

            ref_mid = self._thesis_ref_mids.setdefault((thesis.thesis_id, thesis.revision), mid)

            last_trig = _last_thesis_trigger(thesis.thesis_id)
            if (
                last_trig is not None
                and (now_iter - last_trig).total_seconds() < self.review_policy.cooldown_seconds
            ):
                continue

            combined_rules = list(
                dict.fromkeys(
                    (*thesis.invalidation_conditions, *self.review_policy.structured_price_rules)
                )
            )
            cond_evals: list[ReviewConditionEvaluation] = []
            for raw_cond in combined_rules:
                parsed = parse_invalidation_condition(raw_cond)
                if parsed.executable and parsed.condition is not None:
                    matched, obs_px = parsed.condition.matches(bid=bid, ask=ask, mid=mid)
                    cond_evals.append(
                        ReviewConditionEvaluation(
                            raw_condition=raw_cond,
                            executable=True,
                            status="executable_price_rule",
                            triggered=matched,
                            detail=f"{parsed.detail} (observed={obs_px})",
                        )
                    )
                else:
                    cond_evals.append(
                        ReviewConditionEvaluation(
                            raw_condition=raw_cond,
                            executable=False,
                            status="unexecutable_natural_language",
                            triggered=False,
                            detail=parsed.detail,
                        )
                    )

            chosen_kind: (
                Literal[
                    "scheduled_review_at",
                    "structured_price_condition",
                    "price_breakout_excursion",
                    "periodic_review",
                ]
                | None
            ) = None
            chosen_detail: str = ""
            chosen_dedup: str = ""

            from .trading.risk import is_fomc_thesis_narrative

            cur_sess = classify_fx_session(now_iter)
            can_trigger_watch = (
                has_open_pos
                or allowed_sessions is None
                or cur_sess in allowed_sessions
                or (
                    getattr(risk_pol, "allow_late_ny_fomc_events", False)
                    and cur_sess == "late_ny"
                    and is_fomc_thesis_narrative(thesis.narrative, thesis.supporting_event_ids)
                )
            )
            if self.review_policy.enable_price_conditions and can_trigger_watch:
                for ce in cond_evals:
                    if ce.executable and ce.triggered:
                        dkey = f"{thesis.thesis_id}:r{thesis.revision}:price:{ce.raw_condition.strip()}"
                        if not _has_dedup(dkey):
                            chosen_kind = "structured_price_condition"
                            chosen_detail = f"{ce.raw_condition} ({ce.detail})"
                            chosen_dedup = dkey
                            break

            if (
                chosen_kind is None
                and self.review_policy.enable_review_at
                and now_iter >= _utc(thesis.review_at)
            ):
                dkey = f"{thesis.thesis_id}:r{thesis.revision}:review_at:{_utc(thesis.review_at).isoformat()}"
                if not _has_dedup(dkey):
                    chosen_kind = "scheduled_review_at"
                    chosen_detail = (
                        f"scheduled review_at {_utc(thesis.review_at).isoformat()} reached"
                    )
                    chosen_dedup = dkey

            allow_breakout = has_open_pos or not self.review_policy.breakout_only_when_positioned
            if (
                chosen_kind is None
                and allow_breakout
                and self.review_policy.breakout_excursion_pips is not None
            ):
                excursion_pips = abs(mid - ref_mid) / Decimal("0.0001")
                if excursion_pips >= self.review_policy.breakout_excursion_pips:
                    dkey = (
                        f"{thesis.thesis_id}:r{thesis.revision}:excursion:"
                        f"{self.review_policy.breakout_excursion_pips}"
                    )
                    if not _has_dedup(dkey):
                        chosen_kind = "price_breakout_excursion"
                        chosen_detail = (
                            f"EUR/USD excursion {excursion_pips:.1f} pips >= "
                            f"{self.review_policy.breakout_excursion_pips} pips"
                        )
                        chosen_dedup = dkey

            if chosen_kind is None and self.review_policy.periodic_review_seconds is not None:
                elapsed_s = (now_iter - _utc(thesis.updated_at)).total_seconds()
                if elapsed_s >= self.review_policy.periodic_review_seconds:
                    slot = int(elapsed_s // self.review_policy.periodic_review_seconds)
                    dkey = f"{thesis.thesis_id}:r{thesis.revision}:periodic:{slot}"
                    if not _has_dedup(dkey):
                        chosen_kind = "periodic_review"
                        chosen_detail = f"periodic review slot {slot} after {round(elapsed_s, 1)}s"
                        chosen_dedup = dkey

            if chosen_kind is None:
                continue

            origin_ev: Event | None = None
            fallback_ev: Event | None = None
            for ev_id in (*thesis.supporting_event_ids, *thesis.contradicting_event_ids):
                loaded_ev = await self.runtime.memory.get_event(ev_id)
                if loaded_ev is None:
                    continue
                if fallback_ev is None:
                    fallback_ev = loaded_ev
                if loaded_ev.source_type != "internal_review":
                    origin_ev = loaded_ev
            if origin_ev is None:
                origin_ev = fallback_ev
            if origin_ev is None:
                continue

            origin_age_s = round(
                max(0.0, (now_iter - _utc(origin_ev.received_timestamp)).total_seconds()),
                3,
            )
            review_id = str(uuid4())
            review_ctx = ReviewContext(
                review_id=review_id,
                trigger_kind=chosen_kind,
                trigger_detail=chosen_detail,
                triggered_at=now_iter,
                thesis_id=thesis.thesis_id,
                thesis_revision=thesis.revision,
                origin_event_id=origin_ev.event_id,
                origin_source=origin_ev.source,
                origin_source_timestamp=origin_ev.source_timestamp,
                origin_received_timestamp=origin_ev.received_timestamp,
                origin_event_age_seconds=origin_age_s,
                condition_evaluations=tuple(cond_evals),
            )
            review_raw_text = (
                f"[INTERNAL STATEFUL REVIEW] trigger={chosen_kind} ({chosen_detail}); "
                f"origin_event_id={origin_ev.event_id}; origin_event_age_seconds={origin_age_s}\n\n"
                f"{origin_ev.raw_text}"
            )
            review_event = Event(
                event_id=f"internal_review:{review_id}",
                source="internal_stateful_review",
                source_type="internal_review",
                source_reference=f"review://{thesis.thesis_id}/r{thesis.revision}/{chosen_kind}",
                source_timestamp=origin_ev.source_timestamp,
                received_timestamp=origin_ev.received_timestamp,
                raw_text=review_raw_text,
            )

            if store is not None:
                store.record_review_started(
                    review_id=review_id,
                    dedup_key=chosen_dedup,
                    review_context=review_ctx,
                    market_snapshot_id=market.snapshot_id,
                    market_mid=mid,
                    now=now_iter,
                )
            else:
                self._in_memory_review_dedup.add(chosen_dedup)
                self._in_memory_review_times.setdefault(thesis.thesis_id, []).append(now_iter)

            try:
                cycle_res = await asyncio.wait_for(
                    self.runtime.run_cycle(review_event, review_context=review_ctx),
                    timeout=self.llm_timeout_seconds,
                )
                if store is not None:
                    store.update_review_outcome(
                        review_id=review_id,
                        state=cycle_res.status,
                        outcome_reason=cycle_res.reason,
                        now=_utc(self.clock()),
                        decision=cycle_res.decision,
                    )
                elif cycle_res.status in (
                    "reasoning_failed",
                    "expired",
                    "awaiting_market_quote",
                ):
                    self._in_memory_review_dedup.discard(chosen_dedup)
                results.append(cycle_res)
            except TimeoutError:
                now_to = _utc(self.clock())
                if store is not None:
                    store.update_review_outcome(
                        review_id=review_id,
                        state="reasoning_failed",
                        outcome_reason="llm_decision_timeout",
                        now=now_to,
                    )
                    store.upsert_event_state(
                        event_id=review_event.event_id,
                        source_reference=review_event.source_reference,
                        received_at=now_iter,
                        now=now_to,
                        state="reasoning_failed",
                        reason="llm_decision_timeout",
                        increment_attempts=True,
                    )
                    rec = AuditRecord(
                        audit_id=str(uuid4()),
                        occurred_at=now_to,
                        component="agent",
                        event_id=review_event.event_id,
                        policy_version=self.runtime.risk_engine.policy.policy_version,
                        outcome="reasoning_failed",
                        detail="llm_review_decision_timeout",
                    )
                    store.append_audit(rec)
                    await self.runtime.audit_sink.append(rec)
                else:
                    self._in_memory_review_dedup.discard(chosen_dedup)

        return tuple(results)

    async def run(self, *, duration_seconds: float | None = None) -> dict[str, Any]:
        """Run independent news-poll, event, quote, and protection loops with two-phase protective drain shutdown."""
        if duration_seconds is not None and duration_seconds <= 0:
            raise ValueError("duration_seconds must be positive when specified")
        self._stop_event = asyncio.Event()
        self._drain_stop_event = asyncio.Event()
        self._event_wakeup = asyncio.Event()
        self._stop_reason = None
        self._idle_event_scan_marker = None
        started_at = _utc(self.clock())
        self._run_started_at = started_at
        self._run_duration_seconds = duration_seconds
        with self._protection_lock:
            self._protection_checks_total = 0
            self._protection_checks_valid_quote = 0
            self._protection_checks_unavailable_quote = 0
            self._protection_checks_unavailable_while_open = 0
            self._active_outage = None
            self._outage_intervals = []
        if self.runtime.state_store is not None:
            self.runtime.state_store.update_runner_state(
                status="running",
                now=started_at,
                started_at=started_at,
                duration_seconds=duration_seconds,
                reset_stop=True,
            )

        async def _quote_worker() -> None:
            while not self._drain_stop_event.is_set():
                if (
                    not self._stop_event.is_set()
                    and self.runtime.state_store is not None
                    and self.runtime.state_store.is_stop_requested()
                ):
                    self._stop_event.set()
                try:
                    await self.step_quotes_and_fills(stop_reason=self._stop_reason)
                except Exception as exc:
                    logger.warning("quote_worker_error: %s", exc)
                try:
                    await asyncio.wait_for(
                        self._drain_stop_event.wait(), timeout=self.quote_interval_seconds
                    )
                except TimeoutError:
                    pass

        async def _protection_worker() -> None:
            while not self._drain_stop_event.is_set():
                if (
                    not self._stop_event.is_set()
                    and self.runtime.state_store is not None
                    and self.runtime.state_store.is_stop_requested()
                ):
                    self._stop_event.set()
                try:
                    await self.step_protection()
                    if self.runtime.state_store is not None and not self._stop_event.is_set():
                        self.runtime.state_store.update_runner_state(
                            status="running", now=_utc(self.clock())
                        )
                except Exception as exc:
                    logger.warning("protection_worker_error: %s", exc)
                try:
                    await asyncio.wait_for(
                        self._drain_stop_event.wait(), timeout=self.protection_interval_seconds
                    )
                except TimeoutError:
                    pass

        async def _news_poll_worker() -> None:
            if not self.poll_news or self.observer_store is None or self.news_source is None:
                await self._stop_event.wait()
                return

            obs_store = self.observer_store
            active_poll_tasks: set[asyncio.Task[Any]] = set()

            async def _poll_primary() -> None:
                if hasattr(self.news_source, "poll_due_streams"):
                    try:
                        await self.news_source.poll_due_streams(
                            obs_store,
                            limit=35,
                            on_stream_recorded=lambda _res: self._event_wakeup.set(),
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        await asyncio.to_thread(
                            obs_store.failure,
                            getattr(self.news_source, "provider", "tier1_english"),
                            "multi_stream",
                            str(exc),
                        )
                else:
                    for kind in ("news", "calendar"):
                        if self._stop_event.is_set():
                            break
                        try:
                            batch = await self.news_source.fetch(kind, channel="global", limit=25)
                            await asyncio.to_thread(obs_store.record, batch)
                            self._event_wakeup.set()
                        except asyncio.CancelledError:
                            raise
                        except (CaptureError, Exception) as exc:
                            await asyncio.to_thread(
                                obs_store.failure,
                                self.news_source.provider,
                                f"{kind}/global",
                                str(exc),
                            )

            try:
                while not self._stop_event.is_set():
                    if (
                        self.runtime.state_store is not None
                        and self.runtime.state_store.is_stop_requested()
                    ):
                        self._stop_event.set()
                        break
                    t_primary = asyncio.create_task(_poll_primary())
                    active_poll_tasks.add(t_primary)
                    t_primary.add_done_callback(active_poll_tasks.discard)
                    try:
                        await asyncio.wait_for(
                            self._stop_event.wait(), timeout=self.news_poll_interval_seconds
                        )
                    except TimeoutError:
                        pass
            finally:
                for pending_t in list(active_poll_tasks):
                    if not pending_t.done():
                        pending_t.cancel()
                if active_poll_tasks:
                    await asyncio.gather(*active_poll_tasks, return_exceptions=True)

        async def _event_worker() -> None:
            try:
                await self.runtime.recover_incomplete(
                    max_event_age=timedelta(seconds=self.max_recovery_event_age_seconds),
                    max_attempts=self.max_reasoning_attempts,
                    llm_timeout_seconds=self.llm_timeout_seconds,
                    stop_event=self._stop_event,
                )
            except Exception as exc:
                logger.warning("recovery_worker_error: %s", exc)

            while not self._stop_event.is_set():
                if (
                    self.runtime.state_store is not None
                    and self.runtime.state_store.is_stop_requested()
                ):
                    self._stop_event.set()
                    break
                self._event_wakeup.clear()
                try:
                    await self.step_events()
                    if self.review_policy.enabled and not self._stop_event.is_set():
                        await self.step_reviews()
                except Exception as exc:
                    logger.warning("event_worker_error: %s", exc)
                if self._stop_event.is_set() or self._event_wakeup.is_set():
                    continue
                stop_w = asyncio.create_task(self._stop_event.wait())
                wake_w = asyncio.create_task(self._event_wakeup.wait())
                try:
                    await asyncio.wait(
                        {stop_w, wake_w},
                        timeout=self.event_scan_interval_seconds,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                finally:
                    for w_task in (stop_w, wake_w):
                        if not w_task.done():
                            w_task.cancel()
                    await asyncio.gather(stop_w, wake_w, return_exceptions=True)

        def _open_position_state() -> tuple[Decimal, str | None]:
            if self.demo_execution_engine is not None:
                return (
                    self.demo_execution_engine.open_quantity_eur(),
                    self.demo_execution_engine._stop_exit_reason,
                )
            row = self.ledger.db.execute(
                "SELECT quantity_eur, pending_exit_reason FROM shadow_account WHERE id=1"
            ).fetchone()
            if row is None:
                return Decimal("0"), None
            return Decimal(row["quantity_eur"]), row["pending_exit_reason"]

        protection_task = asyncio.create_task(_protection_worker(), name="shadow-protection")
        quote_task = asyncio.create_task(_quote_worker(), name="shadow-quotes")
        poll_task = asyncio.create_task(_news_poll_worker(), name="shadow-news-polls")
        event_task = asyncio.create_task(_event_worker(), name="shadow-events")
        timed_out = False
        shutdown_reason = "runner_stop_requested"
        event_worker_stopped_before_drain = False
        quote_worker_alive_during_drain = False
        protection_worker_alive_during_drain = False
        drain_elapsed_seconds = 0.0
        try:
            if duration_seconds is None:
                await self._stop_event.wait()
            else:
                wall_deadline = started_at + timedelta(seconds=duration_seconds)
                mono_deadline = time.monotonic() + duration_seconds
                while not self._stop_event.is_set():
                    rem_wall = (wall_deadline - _utc(self.clock())).total_seconds()
                    rem_mono = mono_deadline - time.monotonic()
                    rem = min(rem_wall, rem_mono)
                    if rem <= 0.0:
                        timed_out = True
                        if self._stop_reason is None:
                            self._stop_reason = "runner_duration_expired"
                        self._stop_event.set()
                        break
                    sleep_chunk = min(1.0, max(0.01, rem))
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_chunk)
                    except TimeoutError:
                        pass
        except TimeoutError:
            timed_out = True
            if self._stop_reason is None:
                self._stop_reason = "runner_duration_expired"
            self._stop_event.set()
        finally:
            shutdown_now = _utc(self.clock())
            if self._stop_reason is not None:
                shutdown_reason = self._stop_reason
            elif (
                self.runtime.state_store is not None
                and self.runtime.state_store.is_stop_requested()
            ):
                shutdown_reason = "runner_stop_requested"
            elif timed_out or (
                duration_seconds is not None
                and shutdown_now >= started_at + timedelta(seconds=duration_seconds)
            ):
                shutdown_reason = "runner_duration_expired"
            else:
                shutdown_reason = "runner_stop_requested"

            self._stop_reason = shutdown_reason
            self._stop_event.set()
            if self.runtime.state_store is not None:
                self.runtime.state_store.update_runner_state(
                    status="stopping",
                    now=shutdown_now,
                    stop_reason=shutdown_reason,
                )

            # Phase 1: Stop news polling and event/LLM workers first while keeping quote & protection workers running
            poll_task.cancel()
            event_task.cancel()
            await asyncio.gather(poll_task, event_task, return_exceptions=True)
            event_worker_stopped_before_drain = event_task.done() and poll_task.done()
            quote_worker_alive_during_drain = not quote_task.done()
            protection_worker_alive_during_drain = not protection_task.done()

            if self.demo_execution_engine is not None:
                cancelled_orders = await asyncio.to_thread(
                    self.demo_execution_engine.cancel_risk_increasing_pending_orders,
                    now=_utc(self.clock()),
                    reason=f"cancelled_on_{shutdown_reason}",
                )
                if self.close_on_stop:
                    await asyncio.to_thread(
                        self.demo_execution_engine.request_protective_exit_on_stop,
                        now=_utc(self.clock()),
                        reason=f"protective_exit_on_{shutdown_reason}",
                    )
            else:
                cancelled_orders = await asyncio.to_thread(
                    self.ledger.cancel_risk_increasing_pending_orders,
                    now=_utc(self.clock()),
                    reason=f"cancelled_on_{shutdown_reason}",
                )
                if self.close_on_stop:
                    await asyncio.to_thread(
                        self.ledger.request_protective_exit_on_stop,
                        now=_utc(self.clock()),
                        reason=f"protective_exit_on_{shutdown_reason}",
                    )
            if self.runtime.state_store is not None:
                for item in cancelled_orders:
                    ev_id = self.runtime.state_store.mark_order_cancelled(
                        item["execution_id"], item["reason"], item["cancelled_at"]
                    )
                    rec = AuditRecord(
                        audit_id=str(uuid4()),
                        occurred_at=item["cancelled_at"],
                        component="execution",
                        event_id=ev_id,
                        decision_id=item["decision_id"],
                        target_id=item["target_id"],
                        execution_id=item["execution_id"],
                        policy_version=self.runtime.risk_engine.policy.policy_version,
                        cost_model_version=self.ledger.cost_model.name,
                        outcome="order_cancelled",
                        detail=item["reason"],
                    )
                    self.runtime.state_store.append_audit(rec)
                    await self.runtime.audit_sink.append(rec)

            # Immediate quote & protection evaluation pass
            await self.step_quotes_and_fills(stop_reason=shutdown_reason)
            await self.step_protection()

            # Phase 2: If an open position remains and handoff is not confirmed, drain with protection/quotes active
            open_qty, _ = await asyncio.to_thread(_open_position_state)
            if (
                open_qty != Decimal("0")
                and not self.confirm_handoff
                and self.exit_drain_timeout_seconds > 0.0
            ):
                if self.runtime.state_store is not None:
                    self.runtime.state_store.update_runner_state(
                        status="draining",
                        now=_utc(self.clock()),
                        stop_reason=shutdown_reason,
                    )
                loop = asyncio.get_running_loop()
                drain_start_mono = loop.time()
                drain_deadline_mono = drain_start_mono + float(self.exit_drain_timeout_seconds)
                poll_step = min(
                    self.quote_interval_seconds,
                    self.protection_interval_seconds,
                    0.05,
                )
                while open_qty != Decimal("0") and loop.time() < drain_deadline_mono:
                    await asyncio.sleep(max(0.01, poll_step))
                    await self.step_quotes_and_fills(stop_reason=shutdown_reason)
                    await self.step_protection()
                    open_qty, _ = await asyncio.to_thread(_open_position_state)
                drain_elapsed_seconds = round(max(0.0, loop.time() - drain_start_mono), 4)

            # Phase 3: Stop quote & protection workers after flat exit, handoff confirmation, or drain timeout
            self._drain_stop_event.set()
            for t in (protection_task, quote_task):
                t.cancel()
            await asyncio.gather(protection_task, quote_task, return_exceptions=True)

        open_qty, pending_exit = await asyncio.to_thread(_open_position_state)
        if open_qty == Decimal("0"):
            shutdown_status = "flat_completed"
            unclosed_risk = False
        elif self.confirm_handoff:
            shutdown_status = "handoff_confirmed_open_position"
            unclosed_risk = True
        else:
            shutdown_status = "unclosed_risk_requires_recovery"
            unclosed_risk = True
            if self.demo_execution_engine is not None:
                await asyncio.to_thread(
                    self.ledger.record_fault,
                    stage="demo_shutdown",
                    reason="demo_unclosed_risk_on_shutdown",
                    detail=(
                        f"exit_timeout_on_{shutdown_reason}_open_demo_qty_{open_qty}"
                        f"_pending_{pending_exit or 'none'}"
                    ),
                    now=_utc(self.clock()),
                )
            else:
                await asyncio.to_thread(
                    self.ledger.mark_shutdown_unclosed_risk,
                    now=_utc(self.clock()),
                    reason=(
                        f"exit_timeout_on_{shutdown_reason}_open_qty_{open_qty}"
                        f"_pending_{pending_exit or 'none'}"
                    ),
                )

        stopped_at = _utc(self.clock())
        protection_coverage = self._finalize_protection_coverage(stopped_at)
        if self.runtime.state_store is not None:
            self.runtime.state_store.update_runner_state(
                status="stopped",
                now=stopped_at,
                stopped_at=stopped_at,
                stop_reason=shutdown_reason,
            )
        market = await asyncio.to_thread(self._current_market)
        ledger_rep = await asyncio.to_thread(self.ledger.report, market=market)
        ledger_rep["audit_metrics"] = build_shadow_audit_metrics(
            fills=ledger_rep["fills"],
            faults=ledger_rep["faults"],
            receipts=ledger_rep["receipts"],
            realized_pnl_usd=Decimal(str(ledger_rep["realized_pnl_usd"])),
            total_fees_usd=Decimal(str(ledger_rep["total_fees_usd"])),
            unclosed_risk=unclosed_risk,
            max_holding_seconds=self.ledger.exit_policy.max_holding_seconds,
            protection_coverage=protection_coverage,
            started_at=started_at.isoformat(),
            stopped_at=stopped_at.isoformat(),
            configured_duration_seconds=duration_seconds,
            exit_drain_timeout_seconds=self.exit_drain_timeout_seconds,
        )
        demo_rep: dict[str, Any] | None = None
        if self.demo_execution_engine is not None:
            demo_rep = await asyncio.to_thread(self.demo_execution_engine.report, market=market)
        runtime_rep = (
            self.runtime.state_store.summary_report()
            if self.runtime.state_store is not None
            else {}
        )
        active_rep = demo_rep if demo_rep is not None else ledger_rep
        summary = {
            "scope": (
                "ctrader_cli_demo_execution"
                if demo_rep is not None
                else "automated_shadow_loop_only"
            ),
            "execution_authorized": demo_rep is not None,
            "continuous": duration_seconds is None,
            "started_at": started_at.isoformat(),
            "stopped_at": stopped_at.isoformat(),
            "duration_seconds": duration_seconds,
            "stop_reason": shutdown_reason,
            "shutdown_status": shutdown_status,
            "unclosed_risk": unclosed_risk,
            "open_quantity_eur": active_rep["quantity_eur"],
            "open_quantity_lots": active_rep["quantity_lots"],
            "pending_exit_reason": active_rep["pending_exit_reason"],
            "pending_order_ids": active_rep["snapshot"]["pending_order_ids"],
            "alerts": active_rep["alerts"],
            "recovery_instructions": active_rep["recovery_instructions"],
            "protection_coverage": protection_coverage,
            "worker_shutdown_verification": {
                "event_worker_stopped_before_drain": event_worker_stopped_before_drain,
                "quote_worker_alive_during_drain": quote_worker_alive_during_drain,
                "protection_worker_alive_during_drain": protection_worker_alive_during_drain,
                "drain_elapsed_seconds": drain_elapsed_seconds,
                "close_on_stop": self.close_on_stop,
                "confirm_handoff": self.confirm_handoff,
            },
            "observer": (
                await asyncio.to_thread(self.observer_store.report)
                if self.observer_store is not None
                else None
            ),
            "quotes": (
                await asyncio.to_thread(self.quote_store.report)
                if self.quote_store is not None
                else None
            ),
            "quote_bridge_counts": (
                dict(self._quote_bridge_counts) if self.quote_bridge_dir is not None else None
            ),
            "demo_broker": demo_rep,
            "ledger": ledger_rep,
            "runtime": runtime_rep,
        }
        if self.runtime.state_store is not None:
            self.runtime.state_store.update_runner_state(
                status="stopped",
                now=stopped_at,
                stopped_at=stopped_at,
                summary=summary,
            )
        return summary
