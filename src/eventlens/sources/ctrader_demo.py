"""Read only new JSONL files emitted by the local, no-order cTrader Demo bridge."""

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..quotes import BridgeQuote, BridgeStart, BridgeStop, QuoteStore, utc

MAX_LINE_BYTES = 16384


def _safe_lstat_mtime_ns(path: Path) -> int:
    try:
        return path.lstat().st_mtime_ns
    except OSError:
        return 0


class DirectoryTail:
    """Ignore preexisting files; reject truncation/replacement rather than replaying them."""

    def __init__(self, directory: Path, *, max_active_files: int = 4) -> None:
        if max_active_files < 1:
            raise ValueError("max_active_files must be >= 1")
        self.directory = directory.resolve()
        self.max_active_files = max_active_files
        self.ignored = set(self.directory.glob("quotes-*.jsonl"))
        self.files: dict[Path, tuple[int, int, bytes]] = {}

    def poll(self) -> Iterator[str]:
        raw_candidates = list(self.directory.glob("quotes-*.jsonl"))
        # Always drain already-open session files (including their final quotes + stop frame)
        # before opening newly rotated files, and order new files chronologically rather than by UUID.
        candidates = sorted(
            raw_candidates,
            key=lambda p: (0 if p in self.files else 1, _safe_lstat_mtime_ns(p), p.name),
        )
        newest_candidate = (
            max(raw_candidates, key=lambda p: (_safe_lstat_mtime_ns(p), p.name))
            if raw_candidates
            else None
        )
        for path in candidates:
            if path in self.ignored:
                continue
            stat = path.stat()
            identity, offset, buffer = self.files.get(path, (stat.st_ino, 0, b""))
            if path.is_symlink() or stat.st_ino != identity or stat.st_size < offset:
                raise ValueError(
                    "Quote file replaced, linked or truncated; restart with a new bridge run"
                )
            # Evict older drained session files superseded by newer rotated files before enforcing cap.
            if len(self.files) >= self.max_active_files and path not in self.files:
                for old_path in sorted(
                    list(self.files.keys()),
                    key=lambda p: (_safe_lstat_mtime_ns(p), p.name),
                ):
                    if old_path == path or old_path == newest_candidate:
                        continue
                    try:
                        old_stat = old_path.stat()
                    except FileNotFoundError:
                        self.files.pop(old_path, None)
                        self.ignored.add(old_path)
                        continue
                    old_ino, old_off, old_buf = self.files[old_path]
                    if (
                        old_stat.st_ino == old_ino
                        and old_stat.st_size == old_off
                        and not old_buf
                        and old_stat.st_mtime <= stat.st_mtime
                    ):
                        self.files.pop(old_path, None)
                        self.ignored.add(old_path)
                        if len(self.files) < self.max_active_files:
                            break
            # Bound each read and the total number of active files; no directory-wide bulk import.
            if len(self.files) >= self.max_active_files and path not in self.files:
                raise ValueError("Too many new bridge files")
            with path.open("rb") as file:
                file.seek(offset)
                data = file.read(65536)
            offset += len(data)
            buffer += data
            lines = buffer.split(b"\n")
            buffer = lines.pop()
            if len(buffer) > MAX_LINE_BYTES or any(len(line) > MAX_LINE_BYTES for line in lines):
                raise ValueError("Bridge line exceeds size limit")
            self.files[path] = (identity, offset, buffer)
            saw_stop = False
            for line in lines:
                decoded = line.decode("utf-8")
                if '"stop"' in decoded:
                    try:
                        parsed = json.loads(decoded)
                        if isinstance(parsed, dict) and parsed.get("kind") == "stop":
                            saw_stop = True
                    except ValueError:
                        pass
                yield decoded
            if saw_stop and not buffer:
                self.files.pop(path, None)
                self.ignored.add(path)


class DemoQuoteCollector:
    """Validate fresh Demo handshakes; old/backtest/live/unlisted-symbol sessions never emit quotes."""

    def __init__(
        self,
        store: QuoteStore,
        watch_started_at: datetime,
        *,
        allow_multiple_sessions: bool = False,
        allow_unclean_session_rollover: bool = False,
        max_start_handshake_age_seconds: float = 10.0,
        allowed_symbols: frozenset[str] = frozenset({"EURUSD"}),
    ) -> None:
        if not allowed_symbols:
            raise ValueError("allowed_symbols must be non-empty")
        self.store, self.started = store, utc(watch_started_at)
        self.allow_multiple_sessions = allow_multiple_sessions
        self.allow_unclean_session_rollover = allow_unclean_session_rollover
        self.max_start_handshake_age_seconds = max_start_handshake_age_seconds
        self.allowed_symbols = frozenset(sym.strip().upper() for sym in allowed_symbols)
        self._session: BridgeStart | None = None
        self._stopped = False
        self._sessions_by_id: dict[str, BridgeStart] = {}
        self._active_by_symbol: dict[str, BridgeStart] = {}
        self._stopped_ids: set[str] = set()

    @property
    def session(self) -> BridgeStart | None:
        return self._session

    @session.setter
    def session(self, value: BridgeStart | None) -> None:
        self._session = value
        if value is not None:
            sid = str(value.session_id)
            self._sessions_by_id[sid] = value
            self._active_by_symbol[value.symbol] = value
            self._stopped_ids.discard(sid)

    @property
    def stopped(self) -> bool:
        return self._stopped

    @stopped.setter
    def stopped(self, value: bool) -> None:
        self._stopped = bool(value)
        if self._session is not None:
            sid = str(self._session.session_id)
            if self._stopped:
                self._stopped_ids.add(sid)
            else:
                self._stopped_ids.discard(sid)

    def accept(self, raw: str, received: datetime) -> str:
        received = utc(received)
        try:
            if len(raw.encode()) > MAX_LINE_BYTES:
                raise ValueError("Bridge line exceeds size limit")
            obj: dict[str, Any] = json.loads(raw)
            if (
                not isinstance(obj, dict)
                or type(obj.get("version")) is not int
                or obj["version"] != 1
            ):
                raise ValueError("Invalid bridge envelope/version")
            kind = obj.get("kind")
            if kind == "start":
                for field in ("pip_size", "commission"):
                    if obj.get(field) is not None and not isinstance(obj.get(field), str):
                        raise ValueError("Bridge symbol metadata decimals must be strings")
                start = BridgeStart.model_validate(obj)
                if start.symbol not in self.allowed_symbols:
                    raise ValueError(f"Bridge symbol {start.symbol} is not in allowed_symbols")
                sid = str(start.session_id)
                prior = self._active_by_symbol.get(start.symbol)
                prior_stopped = prior is None or str(prior.session_id) in self._stopped_ids
                if (
                    prior is not None
                    and self.allow_multiple_sessions
                    and self.allow_unclean_session_rollover
                    and not prior_stopped
                    and sid != str(prior.session_id)
                    and start.started_at >= prior.started_at
                ):
                    self.store.mark_session_superseded(
                        str(prior.session_id),
                        received,
                        reason="superseded_by_new_bridge_start",
                    )
                    self._stopped_ids.add(str(prior.session_id))
                    prior_stopped = True
                if prior is not None and (not self.allow_multiple_sessions or not prior_stopped):
                    raise ValueError("Only one fresh bridge session per watch is allowed")
                if (
                    not self.started <= start.started_at <= received
                    or received - start.started_at
                    > timedelta(seconds=self.max_start_handshake_age_seconds)
                    or received > start.started_at + timedelta(seconds=start.duration_seconds)
                ):
                    raise ValueError("Bridge must start after the watcher, with a fresh handshake")
                if not self.store.has_session(sid):
                    self.store.start(start, received, basis="live_poll")
                self._sessions_by_id[sid] = start
                self._active_by_symbol[start.symbol] = start
                self._stopped_ids.discard(sid)
                self.session = start
                self.stopped = False
                return "start"
            raw_sid = obj.get("session_id")
            if (
                not isinstance(raw_sid, str)
                or raw_sid not in self._sessions_by_id
                or raw_sid in self._stopped_ids
            ):
                raise ValueError("Unknown or closed bridge session")
            sess = self._sessions_by_id[raw_sid]
            if kind == "quote":
                if not isinstance(obj.get("bid"), str) or not isinstance(obj.get("ask"), str):
                    raise ValueError("Bridge prices must be decimal strings")
                quote = BridgeQuote.model_validate(obj)
                if quote.symbol not in self.allowed_symbols or quote.symbol != sess.symbol:
                    raise ValueError("Quote symbol does not match active bridge session")
                if received - quote.source_at > timedelta(seconds=5):
                    raise ValueError("Quote was already stale at Python receipt")
                self.store.record(quote, received, raw)
                return "quote"
            if kind == "stop":
                self.store.stop(BridgeStop.model_validate(obj), received)
                self._stopped_ids.add(raw_sid)
                if self.session is not None and str(self.session.session_id) == raw_sid:
                    self.stopped = True
                return "stop"
            raise ValueError("Unknown bridge message kind")
        except (ValueError, TypeError) as exc:
            self.store.failure(received, str(exc), raw)
            return "rejected"


def now_utc() -> datetime:
    return datetime.now(UTC)


def prune_old_bridge_quote_files(
    directory: Path,
    *,
    now_utc: datetime,
    retention_hours: float = 48.0,
    ignored: set[Path] | None = None,
) -> int:
    """Delete historical quotes-*.jsonl files older than retention_hours while preserving newest."""
    resolved = directory.resolve()
    if not resolved.is_dir():
        return 0
    candidates = [p for p in resolved.glob("quotes-*.jsonl") if p.is_file() and not p.is_symlink()]
    if len(candidates) <= 1:
        return 0
    newest = max(candidates, key=lambda p: (_safe_lstat_mtime_ns(p), p.name))
    cutoff_ts = (utc(now_utc) - timedelta(hours=retention_hours)).timestamp()
    removed = 0
    for path in candidates:
        if path == newest:
            continue
        try:
            st = path.stat()
        except OSError:
            continue
        if st.st_mtime < cutoff_ts:
            try:
                path.unlink(missing_ok=True)
                removed += 1
                if ignored is not None:
                    ignored.discard(path)
            except OSError:
                continue
    return removed
