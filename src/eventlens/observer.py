"""Source observations and durable capture storage, without model or trading calls."""

import fcntl
import gzip
import hashlib
import json
import re
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable, Literal, Protocol, Self
from uuid import uuid4

from pydantic import Field, model_validator

from .contracts import Contract, Event, Identifier, MacroSemantics, Timestamp

Kind = Literal["news", "calendar"]
Basis = Literal["live_poll", "synthetic_fixture"]
APPLICATION_ID = 0x45564F42


class MacroValues(Contract):
    """Source-reported values, not normalized surprises or verified consensus."""

    actual: str | None = None
    reported_forecast: str | None = None
    consensus: str | None = None
    preliminary: str | None = None
    previous: str | None = None
    revised_previous: str | None = None
    unit: str | None = None
    country: str | None = None
    period: str | None = None


_FINAL_RELEASE_RE = re.compile(r"(?:终值|\bfinal\b|\brevised\b)", re.IGNORECASE)
_WIRE_VS_PRELIM_RE = re.compile(
    r"(?P<actual>-?\d+(?:\.\d+)?%?)\s+vs\.?\s+(?P<prelim>-?\d+(?:\.\d+)?%?)\s+prelim(?:inary)?\b",
    re.IGNORECASE,
)
_WIRE_PRELIM_WAS_RE = re.compile(
    r"(?:prelim(?:inary)?\s+was|初值[为:：]?)\s*(?P<prelim>-?\d+(?:\.\d+)?%?)",
    re.IGNORECASE,
)
_WIRE_PRIOR_WAS_RE = re.compile(
    r"(?:prior\s+was|previous\s+was|前值[为:：]?)\s*(?P<prior>-?\d+(?:\.\d+)?%?)",
    re.IGNORECASE,
)
_WIRE_VS_CONSENSUS_RE = re.compile(
    r"(?P<actual>-?\d+(?:\.\d+)?%?)\s+vs\.?\s+(?P<consensus>-?\d+(?:\.\d+)?%?)\s+(?:expected|exp|consensus|forecast|est)\b",
    re.IGNORECASE,
)


def _parse_macro_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    cleaned = raw.strip().rstrip("%kKmMbB").replace(",", "").strip()
    if not cleaned:
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return None
    return val if val == val and abs(val) != float("inf") else None


def analyze_macro_semantics(
    title: str,
    macro: MacroValues | None = None,
    *,
    raw_text: str = "",
    companion_texts: Sequence[str] = (),
) -> MacroSemantics | None:
    """Separate actual/consensus/preliminary/previous/revised and detect preliminary/prior conflicts."""
    combined_text = "\n".join(x for x in (title, raw_text, *companion_texts) if x)
    vs_prelim_m = _WIRE_VS_PRELIM_RE.search(combined_text)
    prelim_was_m = _WIRE_PRELIM_WAS_RE.search(combined_text)
    prior_was_m = _WIRE_PRIOR_WAS_RE.search(combined_text)
    vs_cons_m = _WIRE_VS_CONSENSUS_RE.search(combined_text)

    wire_actual = (
        vs_prelim_m.group("actual")
        if vs_prelim_m is not None
        else (vs_cons_m.group("actual") if vs_cons_m is not None else None)
    )
    wire_prelim = (
        vs_prelim_m.group("prelim")
        if vs_prelim_m is not None
        else (prelim_was_m.group("prelim") if prelim_was_m is not None else None)
    )
    wire_prior = prior_was_m.group("prior") if prior_was_m is not None else None
    wire_consensus = vs_cons_m.group("consensus") if vs_cons_m is not None else None

    if macro is None:
        if wire_prelim is None and wire_consensus is None and wire_prior is None:
            return None
        if wire_prelim is not None and wire_consensus is None:
            return MacroSemantics(
                actual=wire_actual,
                consensus=None,
                preliminary=wire_prelim,
                previous=wire_prior,
                semantics_status="preliminary_as_forecast_or_previous",
                surprise_status="ambiguous",
                surprise_direction="unknown",
                detail="wire compares final print against preliminary reading without independent consensus",
            )
        act_f = _parse_macro_float(wire_actual)
        con_f = _parse_macro_float(wire_consensus)
        if act_f is not None and con_f is not None:
            s_dir: Literal["above_consensus", "below_consensus", "inline", "unknown"] = (
                "above_consensus"
                if act_f > con_f
                else ("below_consensus" if act_f < con_f else "inline")
            )
            return MacroSemantics(
                actual=wire_actual,
                consensus=wire_consensus,
                preliminary=wire_prelim,
                previous=wire_prior,
                semantics_status="clean",
                surprise_status="confirmed",
                surprise_direction=s_dir,
            )
        return MacroSemantics(
            actual=wire_actual,
            consensus=wire_consensus,
            preliminary=wire_prelim,
            previous=wire_prior,
            semantics_status="missing_consensus",
            surprise_status="unknown",
            surprise_direction="unknown",
        )

    actual = macro.actual or wire_actual
    reported_fcst = macro.reported_forecast
    previous = macro.previous
    revised_prev = macro.revised_previous
    prelim = macro.preliminary or wire_prelim
    consensus = macro.consensus or wire_consensus
    is_final = bool(_FINAL_RELEASE_RE.search(f"{title}\n{raw_text}"))

    # Check cross-source conflict between calendar previous/forecast and wire prelim/prior
    if (
        wire_prior is not None
        and previous is not None
        and _parse_macro_float(wire_prior) != _parse_macro_float(previous)
    ):
        return MacroSemantics(
            actual=actual,
            consensus=consensus,
            preliminary=prelim or reported_fcst,
            previous=previous,
            revised_previous=revised_prev or wire_prior,
            reported_forecast=reported_fcst,
            semantics_status="cross_source_conflict",
            surprise_status="ambiguous",
            surprise_direction="unknown",
            detail=(
                f"calendar previous={previous}/forecast={reported_fcst} conflicts with "
                f"wire prelim={wire_prelim}/prior={wire_prior}"
            ),
        )

    # Check if a final release conflates preliminary into both reported_forecast and previous
    if (
        is_final
        and reported_fcst is not None
        and previous is not None
        and _parse_macro_float(reported_fcst) is not None
        and _parse_macro_float(reported_fcst) == _parse_macro_float(previous)
        and macro.consensus is None
    ):
        return MacroSemantics(
            actual=actual,
            consensus=None,
            preliminary=prelim or reported_fcst,
            previous=previous,
            revised_previous=revised_prev,
            reported_forecast=reported_fcst,
            semantics_status="preliminary_as_forecast_or_previous",
            surprise_status="ambiguous",
            surprise_direction="unknown",
            detail=(
                f"final release has identical reported_forecast={reported_fcst} and "
                f"previous={previous} (preliminary conflation)"
            ),
        )

    if (
        wire_prelim is not None
        and reported_fcst is not None
        and _parse_macro_float(wire_prelim) == _parse_macro_float(reported_fcst)
        and macro.consensus is None
    ):
        return MacroSemantics(
            actual=actual,
            consensus=None,
            preliminary=wire_prelim,
            previous=wire_prior or previous,
            revised_previous=revised_prev,
            reported_forecast=reported_fcst,
            semantics_status="preliminary_as_forecast_or_previous",
            surprise_status="ambiguous",
            surprise_direction="unknown",
            detail=f"reported_forecast={reported_fcst} matches preliminary={wire_prelim} without verified consensus",
        )

    if (
        not is_final
        and reported_fcst is not None
        and previous is not None
        and _parse_macro_float(reported_fcst) is not None
        and _parse_macro_float(reported_fcst) == _parse_macro_float(previous)
        and macro.consensus is None
        and re.search(r"\b(?:prelim(?:inary)?|flash|revised)\b", combined_text, re.IGNORECASE)
    ):
        return MacroSemantics(
            actual=actual,
            consensus=None,
            preliminary=prelim or reported_fcst,
            previous=previous,
            revised_previous=revised_prev,
            reported_forecast=reported_fcst,
            semantics_status="preliminary_equality_needs_verification",
            surprise_status="ambiguous",
            surprise_direction="unknown",
            detail=(
                f"release mentions prelim/flash/revised while reported_forecast={reported_fcst} "
                f"equals previous={previous} without explicit consensus"
            ),
        )

    eff_consensus = consensus if consensus is not None else reported_fcst
    if eff_consensus is None:
        return MacroSemantics(
            actual=actual,
            consensus=None,
            preliminary=prelim,
            previous=previous,
            revised_previous=revised_prev,
            reported_forecast=reported_fcst,
            semantics_status="missing_consensus",
            surprise_status="unknown",
            surprise_direction="unknown",
        )

    act_val = _parse_macro_float(actual)
    con_val = _parse_macro_float(eff_consensus)
    if act_val is None or con_val is None:
        return MacroSemantics(
            actual=actual,
            consensus=eff_consensus,
            preliminary=prelim,
            previous=previous,
            revised_previous=revised_prev,
            reported_forecast=reported_fcst,
            semantics_status="clean",
            surprise_status="unknown",
            surprise_direction="unknown",
        )

    direction: Literal["above_consensus", "below_consensus", "inline", "unknown"] = (
        "above_consensus"
        if act_val > con_val
        else ("below_consensus" if act_val < con_val else "inline")
    )
    return MacroSemantics(
        actual=actual,
        consensus=eff_consensus,
        preliminary=prelim,
        previous=previous,
        revised_previous=revised_prev,
        reported_forecast=reported_fcst,
        semantics_status="clean",
        surprise_status="confirmed",
        surprise_direction=direction,
    )


class SourceRecord(Contract):
    source_id: Identifier
    kind: Kind
    source_url: Identifier
    title: str
    text: str = Field(min_length=1)
    publisher_display_at: Timestamp | None = None
    scheduled_at: Timestamp | None = None
    original_published_at: Timestamp | None = None
    modified_at: Timestamp | None = None
    importance: int | None = Field(default=None, ge=0)
    macro: MacroValues | None = None

    @model_validator(mode="after")
    def time_semantics(self) -> Self:
        if self.kind == "calendar" and (
            self.scheduled_at is None
            or self.macro is None
            or self.publisher_display_at is not None
            or self.modified_at is not None
        ):
            raise ValueError(
                "Calendar records require a schedule and values, not a publication time"
            )
        if self.kind == "news" and (self.scheduled_at is not None or self.macro is not None):
            raise ValueError("News records cannot manufacture a macro release")
        return self


class RejectedRecord(Contract):
    index: int = Field(ge=0)
    reason: str


class ArticleEnrichment(Contract):
    """Fetched full-text body and raw HTTP evidence for an official release."""

    provider: Identifier
    basis: Basis = "live_poll"
    source_id: Identifier
    source_url: Identifier
    rss_fingerprint: str | None = None
    request_started_at: Timestamp
    fetched_at: Timestamp
    elapsed_ms: float = Field(ge=0)
    attempts: int = Field(ge=1)
    response_headers: dict[str, str] = Field(default_factory=dict)
    raw_payload: bytes = Field(max_length=1_000_000)
    extracted_text: str = Field(min_length=1)

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.fetched_at < self.request_started_at:
            raise ValueError("Enrichment clock moved backwards")
        return self


class StoredEnrichment(Contract):
    enrichment_id: Identifier
    poll_id: Identifier | None = None
    provider: Identifier
    basis: Basis
    source_id: Identifier
    source_url: Identifier
    rss_fingerprint: str | None = None
    payload_hash: Identifier
    extracted_text: str
    request_started_at: Timestamp
    fetched_at: Timestamp
    recorded_at: Timestamp
    available_at: Timestamp


class CaptureBatch(Contract):
    provider: Identifier
    stream: Identifier
    kind: Kind
    basis: Basis = "live_poll"
    request_url: Identifier
    request_started_at: Timestamp
    received_at: Timestamp
    elapsed_ms: float = Field(ge=0)
    attempts: int = Field(ge=1)
    payload: bytes = Field(max_length=1_000_000)
    response_headers: dict[str, str] = Field(default_factory=dict)
    records: tuple[SourceRecord, ...] = ()
    rejected: tuple[RejectedRecord, ...] = ()
    enrichments: tuple[ArticleEnrichment, ...] = ()
    parse_error: str | None = None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.received_at < self.request_started_at:
            raise ValueError("Capture clock moved backwards")
        if any(record.kind != self.kind for record in self.records):
            raise ValueError("Record and capture kinds disagree")
        if any(
            record.publisher_display_at is not None
            and record.publisher_display_at > self.received_at
            for record in self.records
        ):
            raise ValueError("News display time is after receipt")
        if any(
            record.modified_at is not None and record.modified_at > self.received_at
            for record in self.records
        ):
            raise ValueError("News modified time is after receipt")
        if any(
            enr.provider != self.provider or enr.basis != self.basis for enr in self.enrichments
        ):
            raise ValueError("Enrichment provider or basis disagrees with capture batch")
        if any(enr.fetched_at > self.received_at for enr in self.enrichments):
            raise ValueError("Enrichment fetched after capture batch receipt")
        if self.parse_error and self.records:
            raise ValueError("Invalid envelopes must not emit normalized records")
        return self


class StoredRevision(Contract):
    provider: Identifier
    basis: Basis
    revision: int = Field(ge=1)
    received_at: Timestamp
    recorded_at: Timestamp
    available_at: Timestamp
    poll_gap_seconds: float | None = Field(default=None, ge=0)
    record: SourceRecord


class CaptureSource(Protocol):
    provider: str

    async def fetch(
        self, kind: Kind, *, channel: str = "global", limit: int = 30, day: date | None = None
    ) -> CaptureBatch:
        """Return observed source data, not a trade or an assumed original publication time."""
        ...


class ObserverStore:
    """Dedicated SQLite database; existing memory/research databases are rejected."""

    def __init__(
        self,
        path: Path,
        *,
        readonly: bool = False,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.path, self.clock, self.readonly = path.resolve(), clock, readonly
        self._lock = threading.RLock()
        self._failure_writes = 0
        self._write_seq = 0
        if readonly and not self.path.exists():
            raise FileNotFoundError(self.path)
        if not readonly:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        uri = self.path.as_uri() + ("?mode=ro" if readonly else "?mode=rwc")
        self.db = sqlite3.connect(uri, uri=True, timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        try:
            self.db.execute("PRAGMA busy_timeout=15000")
            app_id = self.db.execute("PRAGMA application_id").fetchone()[0]
            tables = self.db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            if app_id not in {0, APPLICATION_ID} or (app_id == 0 and (tables or readonly)):
                raise ValueError("Not an EventLens observer database")
            if (
                app_id == APPLICATION_ID
                and self.db.execute("PRAGMA user_version").fetchone()[0] != 1
            ):
                raise ValueError("Unsupported observer database version")
            self.db.execute("PRAGMA foreign_keys=ON")
            if not readonly:
                self.db.execute("PRAGMA journal_mode=WAL")
                self.db.execute("PRAGMA synchronous=NORMAL")
                self.db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS observer_payloads (
                        sha256 TEXT PRIMARY KEY, body_gzip BLOB NOT NULL);
                    CREATE TABLE IF NOT EXISTS observer_polls (
                        poll_id TEXT PRIMARY KEY, provider TEXT NOT NULL, stream TEXT NOT NULL,
                        kind TEXT NOT NULL, basis TEXT NOT NULL, started_at TEXT NOT NULL,
                        received_at TEXT NOT NULL, recorded_at TEXT NOT NULL,
                        available_at TEXT,
                        payload_hash TEXT NOT NULL REFERENCES observer_payloads(sha256),
                        metadata TEXT NOT NULL, result TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS observer_revisions (
                        provider TEXT NOT NULL, basis TEXT NOT NULL, kind TEXT NOT NULL,
                        source_id TEXT NOT NULL, revision INTEGER NOT NULL, content_hash TEXT NOT NULL,
                        received_at TEXT NOT NULL, recorded_at TEXT NOT NULL, record TEXT NOT NULL,
                        PRIMARY KEY (provider, basis, kind, source_id, revision));
                    CREATE TABLE IF NOT EXISTS observer_sightings (
                        poll_id TEXT NOT NULL REFERENCES observer_polls(poll_id),
                        source_id TEXT NOT NULL, revision INTEGER NOT NULL, state TEXT NOT NULL,
                        PRIMARY KEY (poll_id, source_id));
                    CREATE TABLE IF NOT EXISTS observer_streams (
                        provider TEXT NOT NULL, basis TEXT NOT NULL, stream TEXT NOT NULL,
                        anchors TEXT NOT NULL, PRIMARY KEY (provider, basis, stream));
                    CREATE TABLE IF NOT EXISTS observer_failures (
                        failure_id TEXT PRIMARY KEY, provider TEXT NOT NULL,
                        stream TEXT NOT NULL, recorded_at TEXT NOT NULL, error TEXT NOT NULL);
                    CREATE TABLE IF NOT EXISTS observer_enrichments (
                        enrichment_id TEXT PRIMARY KEY,
                        poll_id TEXT REFERENCES observer_polls(poll_id),
                        provider TEXT NOT NULL,
                        basis TEXT NOT NULL,
                        source_id TEXT NOT NULL,
                        source_url TEXT NOT NULL,
                        rss_fingerprint TEXT,
                        payload_hash TEXT NOT NULL REFERENCES observer_payloads(sha256),
                        extracted_text TEXT NOT NULL,
                        request_started_at TEXT NOT NULL,
                        fetched_at TEXT NOT NULL,
                        recorded_at TEXT NOT NULL,
                        available_at TEXT,
                        metadata TEXT NOT NULL);
                    CREATE INDEX IF NOT EXISTS idx_observer_enrichments_lookup
                        ON observer_enrichments(provider, basis, source_id, available_at);
                    CREATE INDEX IF NOT EXISTS idx_observer_polls_stream
                        ON observer_polls(provider, basis, stream);
                    CREATE INDEX IF NOT EXISTS idx_observer_polls_health
                        ON observer_polls(basis, provider, stream, received_at);
                    """
                )
                self.db.execute(f"PRAGMA application_id={APPLICATION_ID}")
                self.db.execute("PRAGMA user_version=1")
                self.db.commit()
                self._prune_startup_clutter()
        except BaseException:
            self.db.close()
            raise

    def _prune_startup_clutter(self) -> None:
        with self._lock:
            with self.db:
                self.db.execute("DROP INDEX IF EXISTS idx_observer_sightings_source_rev")
                self.db.execute("DROP INDEX IF EXISTS idx_observer_polls_lookup")
            has_repeat = (
                self.db.execute(
                    "SELECT 1 FROM observer_sightings WHERE state='repeat' LIMIT 1"
                ).fetchone()
                is not None
            )
            if has_repeat:
                try:
                    self.db.execute("DROP TABLE IF EXISTS temp._keep_sightings")
                    self.db.execute("DROP TABLE IF EXISTS temp._unpub_revs")
                    self.db.execute(
                        """CREATE TEMP TABLE _keep_sightings AS
                        SELECT poll_id, source_id, revision, state
                        FROM observer_sightings
                        WHERE state != 'repeat'"""
                    )
                    self.db.execute(
                        "CREATE INDEX temp.idx_keep_sr ON _keep_sightings(source_id, revision)"
                    )
                    self.db.execute(
                        """CREATE TEMP TABLE _unpub_revs AS
                        SELECT DISTINCT r.source_id, r.revision
                        FROM observer_revisions r
                        WHERE NOT EXISTS (
                            SELECT 1 FROM _keep_sightings k
                            JOIN observer_polls p ON p.poll_id = k.poll_id
                            WHERE k.source_id = r.source_id
                              AND k.revision = r.revision
                              AND p.provider = r.provider
                              AND p.basis = r.basis
                              AND p.kind = r.kind
                              AND p.available_at IS NOT NULL
                        )"""
                    )
                    if self.db.execute("SELECT 1 FROM _unpub_revs LIMIT 1").fetchone() is not None:
                        self.db.execute(
                            "CREATE UNIQUE INDEX temp.idx_keep_pk ON _keep_sightings(poll_id, source_id)"
                        )
                        self.db.execute(
                            """INSERT OR IGNORE INTO _keep_sightings
                            SELECT s.poll_id, s.source_id, s.revision, s.state
                            FROM observer_sightings s
                            JOIN _unpub_revs u
                              ON u.source_id = s.source_id AND u.revision = s.revision
                            WHERE s.state = 'repeat'"""
                        )
                        self.db.commit()
                    total_cnt = int(
                        self.db.execute("SELECT COUNT(*) FROM observer_sightings").fetchone()[0]
                    )
                    keep_cnt = int(
                        self.db.execute("SELECT COUNT(*) FROM _keep_sightings").fetchone()[0]
                    )
                    if keep_cnt < total_cnt:
                        with self.db:
                            self.db.execute("DROP INDEX IF EXISTS idx_observer_sightings_lookup")
                            self.db.execute("DELETE FROM observer_sightings")
                            self.db.execute(
                                """INSERT INTO observer_sightings (poll_id, source_id, revision, state)
                                SELECT poll_id, source_id, revision, state FROM _keep_sightings"""
                            )
                finally:
                    self.db.execute("DROP TABLE IF EXISTS temp._unpub_revs")
                    self.db.execute("DROP TABLE IF EXISTS temp._keep_sightings")
                    self.db.commit()
            with self.db:
                self.db.execute(
                    """CREATE INDEX IF NOT EXISTS idx_observer_sightings_lookup
                    ON observer_sightings(source_id, revision, state, poll_id)"""
                )
            if self.db.execute("SELECT 1 FROM observer_failures LIMIT 1").fetchone() is not None:
                now = self.clock()
                if now.tzinfo is None or now.utcoffset() is None:
                    raise ValueError("Observer storage requires timezone-aware clocks")
                cutoff_iso = (now.astimezone(UTC) - timedelta(hours=48)).isoformat()
                with self.db:
                    self.db.execute(
                        "DELETE FROM observer_failures WHERE recorded_at < ?",
                        (cutoff_iso,),
                    )

    def _has_enrichments_table(self) -> bool:
        row = self.db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='observer_enrichments'"
        ).fetchone()
        return row is not None

    def close(self) -> None:
        with self._lock:
            self.db.close()

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        with self.path.with_suffix(self.path.suffix + ".observer.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another observer owns this database") from exc
            try:
                yield
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def record(self, batch: CaptureBatch) -> dict[str, Any]:
        with self._lock:
            batch = CaptureBatch.model_validate(batch.model_dump())
            now = self.clock()
            if now.tzinfo is None or now.utcoffset() is None:
                raise ValueError("Observer storage requires timezone-aware clocks")
            now = now.astimezone(UTC)
            if now < batch.received_at:
                raise ValueError("Cannot persist a future receipt")
            poll_id = str(uuid4())
            payload_hash = hashlib.sha256(batch.payload).hexdigest()
            key = (batch.provider, batch.basis, batch.stream)
            with self.db:
                self.db.execute("BEGIN IMMEDIATE")
                previous = self.db.execute(
                    "SELECT anchors FROM observer_streams WHERE provider=? AND basis=? AND stream=?",
                    key,
                ).fetchone()
                prev_poll = self.db.execute(
                    """SELECT received_at FROM observer_polls
                    WHERE provider=? AND basis=? AND stream=?
                    ORDER BY rowid DESC LIMIT 1""",
                    key,
                ).fetchone()
                poll_gap_seconds: float | None = None
                if prev_poll is not None and prev_poll["received_at"] is not None:
                    prev_rx = _parse_iso_utc(prev_poll["received_at"])
                    if prev_rx is not None:
                        poll_gap_seconds = max(0.0, (batch.received_at - prev_rx).total_seconds())
                ids = [item.source_id for item in batch.records]
                if len(ids) != len(set(ids)):
                    raise ValueError("Duplicate source IDs within a capture")
                coverage = "not_evaluated"
                if batch.kind == "news" and not batch.parse_error:
                    coverage = (
                        "baseline"
                        if previous is None
                        else "empty"
                        if not ids
                        else "overlap"
                        if set(ids).intersection(json.loads(previous["anchors"]))
                        else "gap_possible"
                    )
                counts = {"baseline": 0, "new": 0, "revised": 0, "repeat": 0}
                sightings = []
                for item in batch.records:
                    encoded = item.model_dump_json()
                    digest = hashlib.sha256(encoded.encode()).hexdigest()
                    item_key = (batch.provider, batch.basis, item.kind, item.source_id)
                    latest = self.db.execute(
                        """SELECT revision, content_hash FROM observer_revisions
                        WHERE provider=? AND basis=? AND kind=? AND source_id=?
                        ORDER BY revision DESC LIMIT 1""",
                        item_key,
                    ).fetchone()
                    if latest and latest["content_hash"] == digest:
                        revision, state = latest["revision"], "repeat"
                        already_published = (
                            self.db.execute(
                                """SELECT 1 FROM observer_sightings s
                                CROSS JOIN observer_polls p ON p.poll_id = s.poll_id
                                WHERE s.source_id=? AND s.revision=?
                                  AND p.provider=? AND p.basis=? AND p.kind=?
                                  AND p.available_at IS NOT NULL
                                LIMIT 1""",
                                (item.source_id, revision, batch.provider, batch.basis, item.kind),
                            ).fetchone()
                            is not None
                        )
                    else:
                        revision = latest["revision"] + 1 if latest else 1
                        state = "revised" if latest else "baseline" if previous is None else "new"
                        already_published = False
                        self.db.execute(
                            "INSERT INTO observer_revisions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                *item_key,
                                revision,
                                digest,
                                batch.received_at.isoformat(),
                                now.isoformat(),
                                encoded,
                            ),
                        )
                    counts[state] += 1
                    if not already_published:
                        sightings.append((poll_id, item.source_id, revision, state))
                result = {
                    "poll_id": poll_id,
                    "provider": batch.provider,
                    "stream": batch.stream,
                    "kind": batch.kind,
                    "basis": batch.basis,
                    "status": "invalid_payload"
                    if batch.parse_error
                    else "partial"
                    if batch.rejected
                    else "ok",
                    "received_at": batch.received_at.isoformat(),
                    "recorded_at": now.isoformat(),
                    "available_at": None,
                    "counts": counts,
                    "rejected": len(batch.rejected),
                    "parse_error": batch.parse_error,
                    "coverage": coverage,
                    "poll_gap_seconds": poll_gap_seconds,
                    "sample_source_ids": ids[:3],
                    "execution_authorized": False,
                }
                self.db.execute(
                    "INSERT OR IGNORE INTO observer_payloads VALUES (?, ?)",
                    (payload_hash, gzip.compress(batch.payload, mtime=0)),
                )
                metadata = batch.model_dump(
                    mode="json", exclude={"payload", "records", "enrichments"}
                )
                self.db.execute(
                    "INSERT INTO observer_polls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        poll_id,
                        batch.provider,
                        batch.stream,
                        batch.kind,
                        batch.basis,
                        batch.request_started_at.isoformat(),
                        batch.received_at.isoformat(),
                        now.isoformat(),
                        None,
                        payload_hash,
                        json.dumps(metadata),
                        json.dumps(result),
                    ),
                )
                self.db.executemany("INSERT INTO observer_sightings VALUES (?, ?, ?, ?)", sightings)
                for enr in batch.enrichments:
                    enr_hash = hashlib.sha256(enr.raw_payload).hexdigest()
                    self.db.execute(
                        "INSERT OR IGNORE INTO observer_payloads VALUES (?, ?)",
                        (enr_hash, gzip.compress(enr.raw_payload, mtime=0)),
                    )
                    enr_meta = enr.model_dump(
                        mode="json", exclude={"raw_payload", "extracted_text"}
                    )
                    self.db.execute(
                        """INSERT INTO observer_enrichments VALUES (
                            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                        )""",
                        (
                            str(uuid4()),
                            poll_id,
                            enr.provider,
                            enr.basis,
                            enr.source_id,
                            enr.source_url,
                            enr.rss_fingerprint,
                            enr_hash,
                            enr.extracted_text,
                            enr.request_started_at.isoformat(),
                            enr.fetched_at.isoformat(),
                            now.isoformat(),
                            None,
                            json.dumps(enr_meta),
                        ),
                    )
                if not batch.parse_error:
                    self.db.execute(
                        """INSERT INTO observer_streams VALUES (?, ?, ?, ?)
                        ON CONFLICT(provider, basis, stream) DO UPDATE SET anchors=excluded.anchors""",
                        (*key, json.dumps(ids)),
                    )
            # The normalized records are durably committed before this clock is sampled.
            # A second, small transaction publishes their conservative availability marker.
            # A crash in this gap leaves auditable but ineligible observations, not backdated inputs.
            available = self.clock()
            if available.tzinfo is None or available.utcoffset() is None or available < now:
                raise ValueError("Storage completion clock is invalid; capture remains unpublished")
            result["available_at"] = available.astimezone(UTC).isoformat()
            with self.db:
                self.db.execute(
                    "UPDATE observer_polls SET available_at=?, result=? WHERE poll_id=?",
                    (result["available_at"], json.dumps(result), poll_id),
                )
                if batch.enrichments:
                    self.db.execute(
                        "UPDATE observer_enrichments SET available_at=? WHERE poll_id=?",
                        (result["available_at"], poll_id),
                    )
                self._write_seq += 1
            return result

    def change_marker(self, *, as_of: datetime | None = None) -> tuple[int, int, str | None, bool]:
        """Return an O(1) cache validation token for whether published observer state changed."""
        with self._lock:
            dv = int(self.db.execute("PRAGMA data_version").fetchone()[0])
            row = self.db.execute(
                "SELECT available_at FROM observer_polls ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
            latest_avail = (
                str(row["available_at"]) if row is not None and row["available_at"] else None
            )
            has_future = (
                latest_avail is not None
                and as_of is not None
                and latest_avail > as_of.astimezone(UTC).isoformat()
            )
            return (self._write_seq, dv, latest_avail, has_future)

    def failure(self, provider: str, stream: str, error: str) -> None:
        with self._lock:
            now = self.clock()
            if now.tzinfo is None or now.utcoffset() is None:
                raise ValueError("Observer storage requires timezone-aware clocks")
            now_utc = now.astimezone(UTC)
            with self.db:
                self.db.execute(
                    "INSERT INTO observer_failures VALUES (?, ?, ?, ?, ?)",
                    (str(uuid4()), provider, stream, now_utc.isoformat(), error),
                )
                self._failure_writes += 1
                if self._failure_writes % 500 == 0:
                    self.db.execute(
                        "DELETE FROM observer_failures WHERE recorded_at < ?",
                        ((now_utc - timedelta(hours=48)).isoformat(),),
                    )

    def payload(self, poll_id: str) -> bytes:
        with self._lock:
            row = self.db.execute(
                """SELECT body_gzip FROM observer_payloads JOIN observer_polls
                ON observer_payloads.sha256=observer_polls.payload_hash WHERE poll_id=?""",
                (poll_id,),
            ).fetchone()
            if row is None:
                raise KeyError(poll_id)
            return gzip.decompress(row["body_gzip"])

    def enrichment_payload(self, enrichment_id: str) -> bytes:
        with self._lock:
            if not self._has_enrichments_table():
                raise KeyError(enrichment_id)
            row = self.db.execute(
                """SELECT p.body_gzip
                FROM observer_payloads p
                JOIN observer_enrichments e ON p.sha256 = e.payload_hash
                WHERE e.enrichment_id=?""",
                (enrichment_id,),
            ).fetchone()
            if row is None:
                raise KeyError(enrichment_id)
            return gzip.decompress(row["body_gzip"])

    def enrichments(
        self,
        *,
        provider: str | None = None,
        source_id: str | None = None,
        basis: Basis = "live_poll",
        as_of: datetime | None = None,
    ) -> tuple[StoredEnrichment, ...]:
        with self._lock:
            if as_of is not None and (as_of.tzinfo is None or as_of.utcoffset() is None):
                raise ValueError("Enrichment cutoff requires a timezone")
            if not self._has_enrichments_table():
                return ()
            query = """SELECT * FROM observer_enrichments
                WHERE basis=? AND available_at IS NOT NULL"""
            params: list[Any] = [basis]
            if provider is not None:
                query += " AND provider=?"
                params.append(provider)
            if source_id is not None:
                query += " AND source_id=?"
                params.append(source_id)
            query += " ORDER BY rowid ASC"
            rows = self.db.execute(query, params).fetchall()
            items = tuple(
                StoredEnrichment(
                    enrichment_id=str(r["enrichment_id"]),
                    poll_id=str(r["poll_id"]) if r["poll_id"] is not None else None,
                    provider=str(r["provider"]),
                    basis=basis,
                    source_id=str(r["source_id"]),
                    source_url=str(r["source_url"]),
                    rss_fingerprint=(
                        str(r["rss_fingerprint"]) if r["rss_fingerprint"] is not None else None
                    ),
                    payload_hash=str(r["payload_hash"]),
                    extracted_text=str(r["extracted_text"]),
                    request_started_at=r["request_started_at"],
                    fetched_at=r["fetched_at"],
                    recorded_at=r["recorded_at"],
                    available_at=r["available_at"],
                )
                for r in rows
            )
            if as_of is None:
                return items
            cutoff = as_of.astimezone(UTC)
            return tuple(
                item for item in items if item.available_at <= cutoff and item.fetched_at <= cutoff
            )

    def latest_enrichments(
        self,
        *,
        provider: str,
        basis: Basis = "live_poll",
        as_of: datetime | None = None,
    ) -> dict[str, StoredEnrichment]:
        latest: dict[str, StoredEnrichment] = {}
        for item in self.enrichments(provider=provider, basis=basis, as_of=as_of):
            latest[item.source_id] = item
        return latest

    def first_sighting_state(
        self,
        *,
        provider: str,
        basis: Basis,
        kind: Kind,
        source_id: str,
        revision: int,
    ) -> str | None:
        with self._lock:
            row = self.db.execute(
                """SELECT s.state
                FROM observer_sightings s
                CROSS JOIN observer_polls p ON p.poll_id = s.poll_id
                WHERE p.provider=? AND p.basis=? AND p.kind=?
                  AND s.source_id=? AND s.revision=?
                ORDER BY p.rowid ASC LIMIT 1""",
                (provider, basis, kind, source_id, revision),
            ).fetchone()
            return str(row["state"]) if row is not None else None

    def non_baseline_source_ids(
        self, *, provider: str, kind: Kind = "news", basis: Basis = "live_poll"
    ) -> set[str]:
        """Return source_ids whose initial sighting in this stream was live ('new'), not 'baseline'."""
        with self._lock:
            rows = self.db.execute(
                """SELECT s.source_id, s.state
                FROM observer_sightings s
                CROSS JOIN observer_polls p ON p.poll_id = s.poll_id
                WHERE p.provider=? AND p.basis=? AND p.kind=?
                ORDER BY p.rowid ASC""",
                (provider, basis, kind),
            ).fetchall()
            first_state_by_id: dict[str, str] = {}
            for row in rows:
                sid = str(row["source_id"])
                if sid not in first_state_by_id:
                    first_state_by_id[sid] = str(row["state"])
            return {sid for sid, st in first_state_by_id.items() if st != "baseline"}

    def has_stream_baseline(
        self, *, provider: str, stream: str, basis: Basis = "live_poll"
    ) -> bool:
        with self._lock:
            row = self.db.execute(
                "SELECT 1 FROM observer_streams WHERE provider=? AND basis=? AND stream=?",
                (provider, basis, stream),
            ).fetchone()
            return row is not None

    def known_source_ids(
        self, *, provider: str, kind: Kind = "news", basis: Basis = "live_poll"
    ) -> set[str]:
        with self._lock:
            rows = self.db.execute(
                "SELECT DISTINCT source_id FROM observer_revisions WHERE provider=? AND basis=? AND kind=?",
                (provider, basis, kind),
            ).fetchall()
            return {str(row["source_id"]) for row in rows}

    def history(
        self,
        kind: Kind,
        source_id: str,
        *,
        provider: str | None = None,
        basis: Basis = "live_poll",
        as_of: datetime | None = None,
    ) -> tuple[StoredRevision, ...]:
        with self._lock:
            if as_of is not None and (as_of.tzinfo is None or as_of.utcoffset() is None):
                raise ValueError("History cutoff requires a timezone")
            query = """SELECT r.*, MIN(p.available_at) AS available_at,
                    (SELECT p2.result FROM observer_sightings s2
                     CROSS JOIN observer_polls p2 ON p2.poll_id = s2.poll_id
                     WHERE p2.provider=r.provider AND p2.basis=r.basis AND p2.kind=r.kind
                       AND s2.source_id=r.source_id AND s2.revision=r.revision
                       AND p2.available_at IS NOT NULL
                     ORDER BY p2.rowid ASC LIMIT 1) AS first_poll_result
                FROM observer_revisions r
                CROSS JOIN observer_sightings s
                    ON s.source_id=r.source_id AND s.revision=r.revision
                CROSS JOIN observer_polls p ON p.poll_id=s.poll_id AND p.provider=r.provider
                    AND p.basis=r.basis AND p.kind=r.kind
                WHERE r.basis=? AND r.kind=? AND r.source_id=?
                    AND p.available_at IS NOT NULL"""
            params: list[Any] = [basis, kind, source_id]
            if provider is not None:
                query += " AND r.provider=?"
                params.append(provider)
            query += """
                GROUP BY r.provider, r.basis, r.kind, r.source_id, r.revision
                ORDER BY r.revision"""
            rows = self.db.execute(query, params).fetchall()

            def _extract_hist_poll_gap(raw_res: str | None) -> float | None:
                if not raw_res:
                    return None
                try:
                    val = json.loads(raw_res).get("poll_gap_seconds")
                    return float(val) if isinstance(val, (int, float)) and val >= 0 else None
                except (ValueError, TypeError):
                    return None

            records = tuple(
                StoredRevision(
                    provider=str(row["provider"]),
                    basis=basis,
                    revision=row["revision"],
                    received_at=row["received_at"],
                    recorded_at=row["recorded_at"],
                    available_at=row["available_at"],
                    poll_gap_seconds=_extract_hist_poll_gap(row["first_poll_result"]),
                    record=SourceRecord.model_validate_json(row["record"]),
                )
                for row in rows
            )
            return tuple(item for item in records if as_of is None or item.available_at <= as_of)

    def revisions(
        self,
        *,
        kind: Kind | None = None,
        provider: str | None = None,
        basis: Basis = "live_poll",
        as_of: datetime | None = None,
        limit: int = 100,
    ) -> tuple[StoredRevision, ...]:
        with self._lock:
            if as_of is not None and (as_of.tzinfo is None or as_of.utcoffset() is None):
                raise ValueError("Revision cutoff requires a timezone")
            if not 1 <= limit <= 1000:
                raise ValueError("Revision limit must be between 1 and 1000")
            where_clauses = ["r.basis=?", "p.available_at IS NOT NULL"]
            params: list[Any] = [basis]
            if provider is not None:
                where_clauses.append("r.provider=?")
                params.append(provider)
            if kind is not None:
                where_clauses.append("r.kind=?")
                params.append(kind)
            having_clause = ""
            if as_of is not None:
                having_clause = "HAVING MIN(p.available_at) <= ?"
                params.append(as_of.astimezone(UTC).isoformat())
            params.append(limit)
            where_sql = " AND ".join(where_clauses)
            query = f"""
                WITH bounded AS (
                    SELECT r.*, MIN(p.available_at) AS available_at
                    FROM observer_revisions r
                    CROSS JOIN observer_sightings s
                        ON s.source_id=r.source_id AND s.revision=r.revision
                    CROSS JOIN observer_polls p
                        ON p.poll_id=s.poll_id AND p.provider=r.provider
                        AND p.basis=r.basis AND p.kind=r.kind
                    WHERE {where_sql}
                    GROUP BY r.provider, r.basis, r.kind, r.source_id, r.revision
                    {having_clause}
                    ORDER BY available_at DESC, r.provider DESC, r.kind DESC, r.source_id DESC, r.revision DESC
                    LIMIT ?
                )
                SELECT b.*,
                    (SELECT p2.result FROM observer_sightings s2
                     CROSS JOIN observer_polls p2 ON p2.poll_id = s2.poll_id
                     WHERE p2.provider=b.provider AND p2.basis=b.basis AND p2.kind=b.kind
                       AND s2.source_id=b.source_id AND s2.revision=b.revision
                       AND p2.available_at IS NOT NULL
                     ORDER BY p2.rowid ASC LIMIT 1) AS first_poll_result
                FROM bounded b
                ORDER BY b.available_at ASC, b.provider ASC, b.kind ASC, b.source_id ASC, b.revision ASC
            """
            rows = self.db.execute(query, params).fetchall()

            def _extract_poll_gap(raw_res: str | None) -> float | None:
                if not raw_res:
                    return None
                try:
                    val = json.loads(raw_res).get("poll_gap_seconds")
                    return float(val) if isinstance(val, (int, float)) and val >= 0 else None
                except (ValueError, TypeError):
                    return None

            items = tuple(
                StoredRevision(
                    provider=str(row["provider"]),
                    basis=basis,
                    revision=row["revision"],
                    received_at=row["received_at"],
                    recorded_at=row["recorded_at"],
                    available_at=row["available_at"],
                    poll_gap_seconds=_extract_poll_gap(row["first_poll_result"]),
                    record=SourceRecord.model_validate_json(row["record"]),
                )
                for row in rows
            )
            return tuple(item for item in items if as_of is None or item.available_at <= as_of)

    def report(self) -> dict[str, Any]:
        with self._lock:
            counts = {
                name: self.db.execute(f"SELECT COUNT(*) FROM observer_{name}").fetchone()[0]
                for name in ("polls", "revisions", "sightings", "failures", "payloads")
            }
            if self._has_enrichments_table():
                counts["enrichments"] = self.db.execute(
                    "SELECT COUNT(*) FROM observer_enrichments"
                ).fetchone()[0]
            recent = self.db.execute(
                "SELECT result FROM observer_polls ORDER BY rowid DESC LIMIT 10"
            ).fetchall()
            return {
                "scope": "source_observation_only",
                "execution_authorized": False,
                "counts": counts,
                "unpublished_polls": self.db.execute(
                    "SELECT COUNT(*) FROM observer_polls WHERE available_at IS NULL"
                ).fetchone()[0],
                "recent_polls": [json.loads(row["result"]) for row in recent],
                "stream_health": evaluate_observer_stream_health(self.db, basis="live_poll"),
            }

    def prune_old_payloads(
        self,
        *,
        payload_retention_hours: float = 48.0,
        empty_poll_retention_days: float = 14.0,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Reclaim space from aged raw HTTP payloads and empty polls while keeping 100% FK & sighting integrity.

        - Preserves every sighting, revision, stream anchor, enrichment, and failure verbatim.
        - Preserves real raw gzip payloads referenced by polls within `payload_retention_hours`.
        - Replaces older still-referenced payloads with a minimal empty gzip stub so foreign keys stay valid.
        - Deletes unreferenced orphan payloads and empty polls older than `empty_poll_retention_days`.
        """
        if self.readonly:
            raise RuntimeError("Cannot prune readonly ObserverStore")
        if payload_retention_hours <= 0 or empty_poll_retention_days <= 0:
            raise ValueError("Retention windows must be positive")
        now_raw = now if now is not None else self.clock()
        now_utc = (
            now_raw.astimezone(UTC) if now_raw.tzinfo is not None else now_raw.replace(tzinfo=UTC)
        )
        payload_cutoff = (now_utc - timedelta(hours=payload_retention_hours)).isoformat()
        poll_cutoff = (now_utc - timedelta(days=empty_poll_retention_days)).isoformat()
        stub_gz = gzip.compress(b"")
        stub_len = len(stub_gz)

        with self._lock:
            has_enr = self._has_enrichments_table()
            with self.db:
                if has_enr:
                    cur_polls = self.db.execute(
                        """DELETE FROM observer_polls
                        WHERE received_at < ?
                          AND poll_id NOT IN (SELECT DISTINCT poll_id FROM observer_sightings)
                          AND poll_id NOT IN (
                              SELECT DISTINCT poll_id FROM observer_enrichments WHERE poll_id IS NOT NULL
                          )""",
                        (poll_cutoff,),
                    )
                else:
                    cur_polls = self.db.execute(
                        """DELETE FROM observer_polls
                        WHERE received_at < ?
                          AND poll_id NOT IN (SELECT DISTINCT poll_id FROM observer_sightings)""",
                        (poll_cutoff,),
                    )
                deleted_empty_polls = int(cur_polls.rowcount or 0)

                if has_enr:
                    cur_orphans = self.db.execute(
                        """DELETE FROM observer_payloads
                        WHERE sha256 NOT IN (SELECT DISTINCT payload_hash FROM observer_polls)
                          AND sha256 NOT IN (SELECT DISTINCT payload_hash FROM observer_enrichments)"""
                    )
                else:
                    cur_orphans = self.db.execute(
                        """DELETE FROM observer_payloads
                        WHERE sha256 NOT IN (SELECT DISTINCT payload_hash FROM observer_polls)"""
                    )
                deleted_orphan_payloads = int(cur_orphans.rowcount or 0)

                cur_stub = self.db.execute(
                    """UPDATE observer_payloads
                    SET body_gzip = ?
                    WHERE length(body_gzip) > ?
                      AND sha256 NOT IN (
                          SELECT DISTINCT payload_hash FROM observer_polls WHERE received_at >= ?
                      )""",
                    (stub_gz, stub_len, payload_cutoff),
                )
                stubbed_payloads = int(cur_stub.rowcount or 0)
            self.db.execute("PRAGMA wal_checkpoint(PASSIVE)")
        return {
            "deleted_empty_polls": deleted_empty_polls,
            "deleted_orphan_payloads": deleted_orphan_payloads,
            "stubbed_payloads": stubbed_payloads,
        }


def _parse_iso_utc(raw: str | datetime | None) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    s = str(raw).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        return None
    return dt.astimezone(UTC)


def _parse_http_date_utc(raw: str | None) -> datetime | None:
    if not raw or not str(raw).strip():
        return None
    try:
        dt = parsedate_to_datetime(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def classify_timestamp_taxonomy(
    *,
    kind: str,
    revision: int = 1,
    original_published_at: datetime | str | None = None,
    publisher_display_at: datetime | str | None = None,
    scheduled_at: datetime | str | None = None,
    modified_at: datetime | str | None = None,
    received_at: datetime | str | None = None,
    available_at: datetime | str | None = None,
) -> dict[str, Any]:
    """Explicitly separate publication, display, schedule, modification, receipt, and availability clocks.

    Rules enforced:
    1. Unknown ``original_published_at`` remains ``None`` (never backfilled from display/schedule).
    2. Calendar ``scheduled_at -> received_at`` is ``schedule_to_receipt_seconds``, NOT publication lag.
    3. Revisions (``revision >= 2``) never compute lag from original ``publisher_display_at``;
       they use ``modified_at`` when verified/present, or mark lag ``None`` (unverifiable).
    """
    orig_dt = _parse_iso_utc(original_published_at)
    disp_dt = _parse_iso_utc(publisher_display_at)
    sched_dt = _parse_iso_utc(scheduled_at)
    mod_dt = _parse_iso_utc(modified_at)
    rx_dt = _parse_iso_utc(received_at)
    avail_dt = _parse_iso_utc(available_at)

    def _iso(val: datetime | None) -> str | None:
        return val.isoformat() if val is not None else None

    def _delta(end: datetime | None, start: datetime | None) -> float | None:
        if end is None or start is None:
            return None
        return round((end - start).total_seconds(), 3)

    pub_lag = _delta(rx_dt, orig_dt) if orig_dt is not None else None
    disp_lag: float | None = None
    mod_lag: float | None = None
    sched_lag: float | None = None
    verifiable_lag: float | None = None
    timestamp_kind: str = "unknown"
    latency_basis: str = "unknown_source_time"
    verifiability: str = "unknown"

    if kind == "calendar" or (sched_dt is not None and disp_dt is None and mod_dt is None):
        sched_lag = _delta(rx_dt, sched_dt)
        if orig_dt is not None:
            timestamp_kind = "original_published_at"
            latency_basis = "original_publication_to_receipt"
            verifiable_lag = pub_lag
            verifiability = "verified_original_publication_time"
        elif sched_dt is not None:
            timestamp_kind = "scheduled_at"
            latency_basis = "schedule_to_receipt"
            verifiable_lag = None
            verifiability = "scheduled_time_not_actual_release_time"
    elif revision >= 2:
        if mod_dt is not None:
            timestamp_kind = "modified_at"
            latency_basis = "modified_to_receipt"
            mod_lag = _delta(rx_dt, mod_dt)
            verifiable_lag = mod_lag
            verifiability = "publisher_modified_timestamp"
        else:
            timestamp_kind = "untimestamped_revision"
            latency_basis = "revision_without_modified_timestamp"
            verifiable_lag = None
            verifiability = "unverifiable_revision_origin_time"
    else:
        if orig_dt is not None:
            timestamp_kind = "original_published_at"
            latency_basis = "original_publication_to_receipt"
            verifiable_lag = pub_lag
            verifiability = "verified_original_publication_time"
        elif mod_dt is not None and (disp_dt is None or mod_dt > disp_dt):
            timestamp_kind = "modified_at"
            latency_basis = "modified_to_receipt"
            mod_lag = _delta(rx_dt, mod_dt)
            verifiable_lag = mod_lag
            verifiability = "publisher_modified_timestamp"
        elif disp_dt is not None:
            timestamp_kind = "publisher_display_at"
            latency_basis = "display_to_receipt"
            disp_lag = _delta(rx_dt, disp_dt)
            verifiable_lag = disp_lag
            verifiability = "unverified_publisher_display_time"

    return {
        "original_published_at": _iso(orig_dt),
        "publisher_display_at": _iso(disp_dt),
        "scheduled_at": _iso(sched_dt),
        "modified_at": _iso(mod_dt),
        "received_at": _iso(rx_dt),
        "available_at": _iso(avail_dt),
        "timestamp_kind": timestamp_kind,
        "latency_basis": latency_basis,
        "verifiability": verifiability,
        "publication_lag_seconds": pub_lag,
        "display_to_receipt_seconds": disp_lag,
        "modified_to_receipt_seconds": mod_lag,
        "schedule_to_receipt_seconds": sched_lag,
        "verifiable_lag_seconds": verifiable_lag,
    }


def evaluate_observer_stream_health(
    store_or_conn: ObserverStore | sqlite3.Connection,
    *,
    as_of: datetime | None = None,
    basis: Basis = "live_poll",
    provider: str | None = None,
    max_cache_age_seconds: float = 60.0,
    max_date_skew_seconds: float = 120.0,
    max_verifiable_lag_seconds: float = 180.0,
) -> list[dict[str, Any]]:
    """Evaluate 4 orthogonal source-health dimensions per stream without conflating quiet markets and faults."""
    if as_of is not None and (as_of.tzinfo is None or as_of.utcoffset() is None):
        raise ValueError("Health evaluation cutoff requires a timezone")
    cutoff = as_of.astimezone(UTC) if as_of is not None else None

    if isinstance(store_or_conn, ObserverStore):
        conn = store_or_conn.db
        lock_ctx: Any = store_or_conn._lock
    else:
        conn = store_or_conn
        lock_ctx = threading.RLock()

    stream_poll_summary: dict[tuple[str, str], dict[str, Any]] = {}
    with lock_ctx:
        # Discover distinct (provider, stream) keys via index skip-scan on idx_observer_polls_stream
        # (fast O(streams) even on multi-GB readonly databases).
        if provider is not None:
            discovered_streams = conn.execute(
                """WITH RECURSIVE streams(stream) AS (
                    SELECT (SELECT MIN(stream) FROM observer_polls WHERE provider=? AND basis=?)
                    UNION ALL
                    SELECT (
                        SELECT MIN(stream) FROM observer_polls
                        WHERE provider=? AND basis=? AND stream > streams.stream
                    )
                    FROM streams WHERE stream IS NOT NULL
                )
                SELECT ? AS provider, stream FROM streams WHERE stream IS NOT NULL""",
                (provider, basis, provider, basis, provider),
            ).fetchall()
        else:
            discovered_streams = conn.execute(
                """WITH RECURSIVE
                providers(p) AS (
                    SELECT (SELECT MIN(provider) FROM observer_polls)
                    UNION ALL
                    SELECT (SELECT MIN(provider) FROM observer_polls WHERE provider > providers.p)
                    FROM providers WHERE providers.p IS NOT NULL
                ),
                streams(provider, stream) AS (
                    SELECT p, (SELECT MIN(stream) FROM observer_polls WHERE provider=p AND basis=?)
                    FROM providers WHERE p IS NOT NULL
                    UNION ALL
                    SELECT provider, (
                        SELECT MIN(stream) FROM observer_polls
                        WHERE provider=streams.provider AND basis=? AND stream > streams.stream
                    )
                    FROM streams WHERE stream IS NOT NULL
                )
                SELECT provider, stream FROM streams WHERE stream IS NOT NULL""",
                (basis, basis),
            ).fetchall()

        if provider is not None:
            fail_rows = conn.execute(
                """SELECT provider, stream, recorded_at, error
                FROM observer_failures
                WHERE provider=?
                ORDER BY rowid ASC""",
                (provider,),
            ).fetchall()
            update_rows = conn.execute(
                """SELECT p.provider, p.stream, p.rowid AS poll_rowid, p.received_at
                FROM observer_sightings s
                CROSS JOIN observer_polls p ON p.poll_id = s.poll_id
                WHERE p.basis=? AND p.provider=? AND s.state IN ('baseline', 'new', 'revised')""",
                (basis, provider),
            ).fetchall()
            rev_rows = conn.execute(
                """SELECT r.provider, p.stream, r.kind, r.source_id, r.revision, r.received_at,
                          p.available_at, r.record
                FROM observer_revisions r
                CROSS JOIN observer_sightings s
                  ON s.source_id = r.source_id AND s.revision = r.revision
                CROSS JOIN observer_polls p
                  ON p.poll_id = s.poll_id
                 AND p.provider = r.provider
                 AND p.basis = r.basis
                 AND p.kind = r.kind
                WHERE r.basis=? AND r.provider=? AND s.state IN ('baseline', 'new', 'revised')
                ORDER BY p.rowid ASC""",
                (basis, provider),
            ).fetchall()
        else:
            fail_rows = conn.execute(
                """SELECT provider, stream, recorded_at, error
                FROM observer_failures
                ORDER BY rowid ASC"""
            ).fetchall()
            update_rows = conn.execute(
                """SELECT p.provider, p.stream, p.rowid AS poll_rowid, p.received_at
                FROM observer_sightings s
                CROSS JOIN observer_polls p ON p.poll_id = s.poll_id
                WHERE p.basis=? AND s.state IN ('baseline', 'new', 'revised')""",
                (basis,),
            ).fetchall()
            rev_rows = conn.execute(
                """SELECT r.provider, p.stream, r.kind, r.source_id, r.revision, r.received_at,
                          p.available_at, r.record
                FROM observer_revisions r
                CROSS JOIN observer_sightings s
                  ON s.source_id = r.source_id AND s.revision = r.revision
                CROSS JOIN observer_polls p
                  ON p.poll_id = s.poll_id
                 AND p.provider = r.provider
                 AND p.basis = r.basis
                 AND p.kind = r.kind
                WHERE r.basis=? AND s.state IN ('baseline', 'new', 'revised')
                ORDER BY p.rowid ASC""",
                (basis,),
            ).fetchall()

        last_update_by_key: dict[tuple[str, str], tuple[int, datetime]] = {}
        for u_row in update_rows:
            rx_dt = _parse_iso_utc(u_row["received_at"])
            if rx_dt is None or (cutoff is not None and rx_dt > cutoff):
                continue
            u_key = (str(u_row["provider"]), str(u_row["stream"]))
            u_rowid = int(u_row["poll_rowid"])
            prev_u = last_update_by_key.get(u_key)
            if prev_u is None or u_rowid > prev_u[0]:
                last_update_by_key[u_key] = (u_rowid, rx_dt)

        for d_row in discovered_streams:
            key = (str(d_row["provider"]), str(d_row["stream"]))
            p_name, s_name = key
            last_poll_dt: datetime | None = None
            cutoff_rowid: int | None = None
            request_url: str | None = None
            elapsed_ms: float | None = None
            attempts: int | None = None
            parse_error: str | None = None
            headers: dict[str, str] = {}

            cur = conn.execute(
                """SELECT rowid, received_at, metadata, result
                FROM observer_polls
                WHERE provider=? AND basis=? AND stream=?
                ORDER BY rowid DESC""",
                (p_name, basis, s_name),
            )
            backfill_rows = 0
            try:
                for p_row in cur:
                    p_rx = _parse_iso_utc(p_row["received_at"])
                    if p_rx is None or (cutoff is not None and p_rx > cutoff):
                        continue
                    try:
                        meta = json.loads(p_row["metadata"])
                    except (TypeError, ValueError):
                        meta = {}
                    if cutoff_rowid is None:
                        cutoff_rowid = int(p_row["rowid"])
                        last_poll_dt = p_rx
                        try:
                            res = json.loads(p_row["result"])
                        except (TypeError, ValueError):
                            res = {}
                        request_url = meta.get("request_url")
                        elapsed_ms = float(meta["elapsed_ms"]) if "elapsed_ms" in meta else None
                        attempts = int(meta["attempts"]) if "attempts" in meta else None
                        parse_error = meta.get("parse_error") or res.get("parse_error")
                        raw_hdrs = meta.get("response_headers") or {}
                        headers = {str(k).lower(): str(v) for k, v in raw_hdrs.items()}
                        counts = res.get("counts") or {}
                        if (
                            int(counts.get("new", 0)) > 0
                            or int(counts.get("revised", 0)) > 0
                            or int(counts.get("baseline", 0)) > 0
                        ):
                            prev_u = last_update_by_key.get(key)
                            if prev_u is None or cutoff_rowid > prev_u[0]:
                                last_update_by_key[key] = (cutoff_rowid, p_rx)
                    else:
                        if request_url is None and meta.get("request_url"):
                            request_url = meta.get("request_url")
                        if elapsed_ms is None and "elapsed_ms" in meta:
                            elapsed_ms = float(meta["elapsed_ms"])
                        if attempts is None and "attempts" in meta:
                            attempts = int(meta["attempts"])
                        backfill_rows += 1
                    if (
                        request_url is not None and elapsed_ms is not None and attempts is not None
                    ) or backfill_rows >= 5:
                        break
            finally:
                cur.close()

            if cutoff_rowid is None or last_poll_dt is None:
                continue

            total_polls = int(
                conn.execute(
                    """SELECT COUNT(*) FROM observer_polls
                    WHERE provider=? AND basis=? AND stream=? AND rowid <= ?""",
                    (p_name, basis, s_name, cutoff_rowid),
                ).fetchone()[0]
            )
            update_entry = last_update_by_key.get(key)
            if update_entry is not None and update_entry[0] <= cutoff_rowid:
                last_update_rowid, last_update_dt = update_entry
                unchanged_polls = int(
                    conn.execute(
                        """SELECT COUNT(*) FROM observer_polls
                        WHERE provider=? AND basis=? AND stream=?
                          AND rowid > ? AND rowid <= ?""",
                        (p_name, basis, s_name, last_update_rowid, cutoff_rowid),
                    ).fetchone()[0]
                )
            else:
                last_update_dt = None
                unchanged_polls = total_polls

            stream_poll_summary[key] = {
                "last_poll_dt": last_poll_dt,
                "request_url": request_url,
                "elapsed_ms": elapsed_ms,
                "attempts": attempts,
                "parse_error": parse_error,
                "headers": headers,
                "total_polls": total_polls,
                "unchanged_polls": unchanged_polls,
                "last_update_dt": last_update_dt,
            }

    fails_by_key: dict[tuple[str, str], list[tuple[datetime, str]]] = {}
    for row in fail_rows:
        f_dt = _parse_iso_utc(row["recorded_at"])
        if f_dt is None or (cutoff is not None and f_dt > cutoff):
            continue
        if basis != "live_poll" and str(row["stream"]).endswith("/synthetic"):
            pass
        elif basis != "live_poll":
            continue
        fails_by_key.setdefault((str(row["provider"]), str(row["stream"])), []).append(
            (f_dt, str(row["error"]))
        )

    lags_by_key: dict[tuple[str, str], list[tuple[datetime, float, str, str]]] = {}
    for row in rev_rows:
        rx_dt = _parse_iso_utc(row["received_at"])
        if rx_dt is None or (cutoff is not None and rx_dt > cutoff):
            continue
        try:
            rec_dict = json.loads(row["record"])
        except (TypeError, ValueError):
            continue
        tax = classify_timestamp_taxonomy(
            kind=str(row["kind"]),
            revision=int(row["revision"]),
            original_published_at=rec_dict.get("original_published_at"),
            publisher_display_at=rec_dict.get("publisher_display_at"),
            scheduled_at=rec_dict.get("scheduled_at"),
            modified_at=rec_dict.get("modified_at"),
            received_at=rx_dt,
            available_at=_parse_iso_utc(row["available_at"]),
        )
        v_lag = tax["verifiable_lag_seconds"]
        if v_lag is not None:
            lags_by_key.setdefault((str(row["provider"]), str(row["stream"])), []).append(
                (
                    rx_dt,
                    float(v_lag),
                    str(tax["latency_basis"]),
                    str(tax["verifiability"]),
                )
            )

    all_keys = sorted(set(stream_poll_summary) | set(fails_by_key))
    reports: list[dict[str, Any]] = []
    for key in all_keys:
        p_name, stream = key
        summary = stream_poll_summary.get(key)
        s_fails = fails_by_key.get(key, [])
        s_lags = lags_by_key.get(key, [])

        if summary is not None:
            last_poll_dt = summary["last_poll_dt"]
            request_url = summary["request_url"]
            elapsed_ms = summary["elapsed_ms"]
            attempts = summary["attempts"]
            parse_error = summary["parse_error"]
            headers = summary["headers"]
            total_polls = int(summary["total_polls"])
            unchanged_polls = int(summary["unchanged_polls"])
            last_update_dt = summary["last_update_dt"]
        else:
            last_poll_dt = None
            request_url = None
            elapsed_ms = None
            attempts = None
            parse_error = None
            headers = {}
            total_polls = 0
            unchanged_polls = 0
            last_update_dt = None

        consecutive_failures = 0
        last_fail_dt: datetime | None = None
        last_error: str | None = None
        for f_dt, f_err in reversed(s_fails):
            if last_poll_dt is None or f_dt >= last_poll_dt:
                consecutive_failures += 1
                if last_fail_dt is None:
                    last_fail_dt = f_dt
                    last_error = f_err
            else:
                break

        age_val: float | None = None
        if "age" in headers:
            try:
                age_val = float(headers["age"])
            except ValueError:
                age_val = None
        hdr_date_dt = _parse_http_date_utc(headers.get("date"))
        date_skew_sec: float | None = None
        if hdr_date_dt is not None and last_poll_dt is not None:
            date_skew_sec = round((last_poll_dt - hdr_date_dt).total_seconds(), 2)

        last_v_lag = s_lags[-1][1] if s_lags else None
        last_v_basis = s_lags[-1][2] if s_lags else None
        last_v_verifiability = s_lags[-1][3] if s_lags else None
        max_v_lag = max((item[1] for item in s_lags), default=None)

        ref_clock = cutoff or last_poll_dt or last_fail_dt
        quiet_sec: float | None = None
        if ref_clock is not None and last_update_dt is not None:
            quiet_sec = round(max(0.0, (ref_clock - last_update_dt).total_seconds()), 2)

        alerts: list[str] = []
        health_status: Literal["healthy", "quiet_market", "degraded_cache_or_lag", "fault"] = (
            "healthy"
        )
        allows_new_risk = True

        if consecutive_failures > 0 or last_poll_dt is None:
            health_status = "fault"
            allows_new_risk = False
            alerts.append(f"transport_failure:{last_error or 'no_successful_polls'}")
        elif parse_error:
            health_status = "fault"
            allows_new_risk = False
            alerts.append(f"parse_or_dom_fault:{parse_error}")
        else:
            cache_hit_header = (
                headers.get("x-cache") or headers.get("cf-cache-status") or ""
            ).lower()
            if age_val is not None and age_val > max_cache_age_seconds:
                health_status = "degraded_cache_or_lag"
                allows_new_risk = False
                alerts.append(f"cdn_cache_age_exceeded:{age_val}s")
            if date_skew_sec is not None and date_skew_sec > max_date_skew_seconds:
                health_status = "degraded_cache_or_lag"
                allows_new_risk = False
                alerts.append(f"http_date_header_stale:{date_skew_sec}s")
            if "hit" in cache_hit_header and age_val is None and health_status == "healthy":
                health_status = "degraded_cache_or_lag"
                allows_new_risk = False
                alerts.append(f"cdn_cache_hit_without_age:{cache_hit_header}")
            if (
                last_v_lag is not None
                and last_v_verifiability
                in {"verified_original_publication_time", "publisher_modified_timestamp"}
                and last_v_lag > max_verifiable_lag_seconds
                and unchanged_polls == 0
            ):
                health_status = "degraded_cache_or_lag"
                allows_new_risk = False
                alerts.append(f"verifiable_event_lag_exceeded:{last_v_lag}s")
            elif (
                last_v_lag is not None
                and last_v_lag > max_verifiable_lag_seconds
                and unchanged_polls == 0
            ):
                alerts.append(f"unverified_display_lag_observed:{last_v_lag}s")
            if health_status == "healthy" and unchanged_polls > 0:
                health_status = "quiet_market"

        live_acceptance_status = (
            "pending"
            if p_name == "investinglive" and stream in {"news/live_feed", "news/central_banks_live"}
            else "observed_or_established"
        )

        reports.append(
            {
                "provider": p_name,
                "stream": stream,
                "request_url": request_url,
                "health_status": health_status,
                "allows_new_risk": allows_new_risk,
                "alerts": alerts,
                "live_forward_acceptance_status": live_acceptance_status,
                "http_transport": {
                    "last_poll_at": last_poll_dt.isoformat() if last_poll_dt else None,
                    "elapsed_ms": elapsed_ms,
                    "attempts": attempts,
                    "consecutive_failures": consecutive_failures,
                    "last_failure_at": last_fail_dt.isoformat() if last_fail_dt else None,
                    "last_error": last_error,
                    "last_parse_error": parse_error,
                },
                "cache_observation": {
                    "x_cache": headers.get("x-cache"),
                    "cf_cache_status": headers.get("cf-cache-status"),
                    "age_seconds": age_val,
                    "cache_control": headers.get("cache-control"),
                    "header_date": headers.get("date"),
                    "header_date_skew_seconds": date_skew_sec,
                    "cache_miss_proves_zero_lag": False,
                },
                "content_activity": {
                    "total_polls": total_polls,
                    "unchanged_polls_since_update": unchanged_polls,
                    "last_content_update_at": (
                        last_update_dt.isoformat() if last_update_dt else None
                    ),
                    "quiet_duration_seconds": quiet_sec,
                },
                "verifiable_lag": {
                    "last_verifiable_lag_seconds": last_v_lag,
                    "max_verifiable_lag_seconds": max_v_lag,
                    "lag_basis": last_v_basis,
                    "verifiability": last_v_verifiability,
                },
            }
        )
    return reports


class CaptureError(RuntimeError):
    """Transport/status/size failure; never synthesize an event or retry forever."""


def revision_event_id(revision: StoredRevision) -> str:
    return f"{revision.provider}:{revision.record.kind}:{revision.record.source_id}:r{revision.revision}"


def revision_to_event(revision: StoredRevision) -> Event:
    """Convert a published observer revision into an immutable Event contract."""
    record = revision.record
    scheduled_at = record.scheduled_at
    publication_at: datetime | None = None
    timestamp_source: str = "unknown"
    publication_time_status: str = "unknown"

    if record.kind == "calendar":
        source_time = record.original_published_at or record.scheduled_at or revision.received_at
        source_type: Literal["news", "macro"] = "macro"
        if record.original_published_at is not None:
            publication_at = record.original_published_at
            timestamp_source = "official_publication"
            publication_time_status = "verified"
        elif record.scheduled_at is not None:
            # Never disguise unknown release publication time as scheduled_at.
            publication_at = None
            timestamp_source = "scheduled"
            publication_time_status = "unknown"
        else:
            publication_at = None
            timestamp_source = "receipt_only"
            publication_time_status = "unknown"
    elif revision.revision >= 2:
        # Never attribute a revised item's modification time to r1's original publisher_display_at.
        source_time = record.modified_at or revision.received_at
        source_type = "news"
        if record.modified_at is not None:
            publication_at = record.modified_at
            timestamp_source = "modified"
            publication_time_status = "estimated"
        elif record.original_published_at is not None:
            publication_at = record.original_published_at
            timestamp_source = "official_publication"
            publication_time_status = "verified"
        else:
            publication_at = None
            timestamp_source = "receipt_only"
            publication_time_status = "unknown"
    else:
        source_time = (
            record.original_published_at
            or record.modified_at
            or record.publisher_display_at
            or revision.received_at
        )
        source_type = "news"
        if record.original_published_at is not None:
            publication_at = record.original_published_at
            timestamp_source = "official_publication"
            publication_time_status = "verified"
        elif record.publisher_display_at is not None:
            publication_at = record.publisher_display_at
            timestamp_source = "publisher_display"
            publication_time_status = "estimated"
        elif record.modified_at is not None:
            publication_at = record.modified_at
            timestamp_source = "modified"
            publication_time_status = "estimated"
        else:
            publication_at = None
            timestamp_source = "receipt_only"
            publication_time_status = "unknown"
    title = record.title.strip()
    body = record.text.strip()
    raw_text = f"{title}\n{body}" if title and title not in body else body
    macro_sem = analyze_macro_semantics(record.title, record.macro, raw_text=raw_text)
    sched_lag = (
        (revision.received_at - scheduled_at).total_seconds() if scheduled_at is not None else None
    )
    pub_lag = (
        (revision.received_at - publication_at).total_seconds()
        if publication_at is not None and publication_time_status != "unknown"
        else None
    )
    delayed_catchup = bool(
        (
            sched_lag is not None
            and sched_lag > 600.0
            and (revision.poll_gap_seconds is None or revision.poll_gap_seconds > 300.0)
        )
        or (
            pub_lag is not None
            and pub_lag > 600.0
            and revision.poll_gap_seconds is not None
            and revision.poll_gap_seconds > 300.0
        )
    )
    return Event(
        event_id=revision_event_id(revision),
        source=f"{revision.provider}_{record.kind}",
        source_type=source_type,
        source_reference=record.source_url,
        source_timestamp=source_time,
        received_timestamp=revision.available_at,
        raw_text=raw_text,
        scheduled_at=scheduled_at,
        publication_at=publication_at,
        receipt_at=revision.received_at,
        available_at=revision.available_at,
        timestamp_source=timestamp_source,
        publication_time_status=publication_time_status,
        poll_gap_seconds=revision.poll_gap_seconds,
        is_delayed_catchup=delayed_catchup,
        macro_semantics=macro_sem,
    )
