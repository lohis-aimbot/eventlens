"""Blueprint v3 Milestone M3 Multi-Asset Execution Orchestrator.

Coordinates Track A (Gemini 4 macro catalyst routing -> `-35%` pullback & 5m-ORB watchlines on
EUR/USD, USD/JPY, NAS100), Track B (zero-LLM `XAU/USD` NY `09:30-09:45` 15m-ORB unlocked at
`Equity >= $220`), `PortfolioHardRiskEngine` (`CapitalLadderPolicy` + `70%` Margin-Clamp +
`12%` simultaneous open risk cap), and deterministic Qullamaggie exit / Break-Even / Free-Roll
Pyramid lifecycle management over SQLite (`v3-multi-asset.sqlite`).
"""

from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from ..contracts import (
    AgentDecision,
    Event,
    MarketSnapshot,
    PortfolioSnapshot,
    Position,
    canonicalize_instrument,
    get_instrument_spec,
    to_broker_symbol,
)
from ..observer import Basis
from ..quotes import (
    QuoteStore,
    build_causal_bars,
    build_multi_symbol_market_snapshot,
    compute_ema,
    compute_wilder_atr,
    utc,
)
from .macro_router import MacroAssetTape, route_macro_catalyst
from .portfolio import instrument_unit_economics_usd
from .qullamaggie import (
    QullamaggieExitMode,
    QullamaggieExitPolicy,
    QullamaggiePositionState,
    evaluate_qullamaggie_step,
)
from .risk import (
    CapitalLadderPolicy,
    PortfolioHardRiskEngine,
    PortfolioRiskAssessment,
)
from .structural_orb import NY15mOrbEngine, OrbPolicy

logger = logging.getLogger(__name__)

V3_APPLICATION_ID = 0x45565633  # 'EVV3'


def _norm_vol_num(val: Decimal) -> int | float:
    rounded = val.quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    if abs(val - rounded) <= Decimal("1e-9"):
        return int(rounded)
    return float(val.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP))


def _policy_for_leg(instrument: str, exit_mode: str) -> QullamaggieExitPolicy:
    if exit_mode == "QM_Split10E":
        if canonicalize_instrument(instrument) == "EUR/USD":
            return QullamaggieExitPolicy.eurusd_split_10e()
        return QullamaggieExitPolicy(mode="QM_Split10E", ema_period=10, pyramid_enabled=False)
    if exit_mode == "QM_Full20E_Pyr":
        return QullamaggieExitPolicy.phase2_full_20e_pyr()
    return QullamaggieExitPolicy.phase1_full_10e()


def _extract_eurusd_macro_direction(decision: AgentDecision) -> Literal["buy", "sell"] | None:
    """Resolve EUR/USD macro directional intent from a Gemini 4 decision.

    Recognizes BOTH:
      1. Explicit `SET_TARGET` with non-zero EUR/USD target weight; and
      2. Macro-shock anti-chase `HOLD` carrying a directional `market_state_card.market_bias`
         (`bullish_eur` -> `buy`, `bearish_eur` -> `sell`) alongside a `watch_condition`.
    """
    if decision.portfolio_action == "SET_TARGET" and decision.target is not None:
        eur = next(
            (
                p
                for p in decision.target.positions
                if canonicalize_instrument(p.instrument) == "EUR/USD"
            ),
            None,
        )
        if eur is not None and eur.weight != Decimal("0"):
            return "buy" if eur.weight > Decimal("0") else "sell"
    if (
        decision.portfolio_action == "HOLD"
        and decision.market_state_card is not None
        and decision.market_state_card.watch_condition
    ):
        bias = decision.market_state_card.market_bias
        if bias == "bullish_eur":
            return "buy"
        if bias == "bearish_eur":
            return "sell"
    return None


class MultiAssetV3Orchestrator:
    """Durable SQLite multi-asset Track A + Track B + Qullamaggie execution orchestrator."""

    def __init__(
        self,
        *,
        state_db_path: Path,
        quote_store: QuoteStore,
        ladder_policy: CapitalLadderPolicy = CapitalLadderPolicy(),
        orb_policy: OrbPolicy = OrbPolicy(),
        demo_adapter: Any = None,
        instruments: tuple[str, ...] = ("EUR/USD", "NAS100", "USD/JPY", "XAU/USD"),
        route_eurusd_in_v3: bool = False,
        watchline_ttl_minutes: int = 45,
        basis: Basis = "live_poll",
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.state_db_path = state_db_path.resolve()
        self.state_db_path.parent.mkdir(parents=True, exist_ok=True)
        self.quote_store = quote_store
        self.ladder_policy = CapitalLadderPolicy.model_validate_json(
            ladder_policy.model_dump_json()
        )
        self.risk_engine = PortfolioHardRiskEngine(policy=self.ladder_policy, clock=clock)
        self.orb_engine = NY15mOrbEngine(policy=orb_policy)
        self.demo_adapter = demo_adapter
        self.instruments = tuple(dict.fromkeys(canonicalize_instrument(sym) for sym in instruments))
        # Keep EUR/USD under the primary single-pass runtime unless explicitly delegated to v3
        self.route_eurusd_in_v3 = route_eurusd_in_v3
        self.watchline_ttl_minutes = max(5, int(watchline_ttl_minutes))
        self.basis: Basis = basis
        self.clock = clock
        self._lock = threading.RLock()

        self.db = sqlite3.connect(self.state_db_path, timeout=15, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self._init_db()
        self._load_fired_orb_days()

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def _init_db(self) -> None:
        with self._lock, self.db:
            self.db.execute("PRAGMA busy_timeout=15000")
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.executescript(
                """
                CREATE TABLE IF NOT EXISTS v3_watchlines (
                    watch_id TEXT PRIMARY KEY,
                    source_event_id TEXT NOT NULL,
                    instrument TEXT NOT NULL,
                    broker_symbol TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    side TEXT NOT NULL,
                    trigger_kind TEXT NOT NULL,
                    trigger_price TEXT NOT NULL,
                    stop_loss_price TEXT NOT NULL,
                    initial_risk_distance TEXT NOT NULL,
                    rationale TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    triggered_at TEXT,
                    client_intent_id TEXT,
                    reject_reason TEXT,
                    UNIQUE(source_event_id, instrument, engine, trigger_kind)
                );
                CREATE TABLE IF NOT EXISTS v3_open_legs (
                    leg_id TEXT PRIMARY KEY,
                    instrument TEXT NOT NULL,
                    broker_symbol TEXT NOT NULL,
                    engine TEXT NOT NULL,
                    side TEXT NOT NULL,
                    entry_price TEXT NOT NULL,
                    initial_stop_price TEXT NOT NULL,
                    active_stop_price TEXT NOT NULL,
                    initial_risk_distance TEXT NOT NULL,
                    open_quantity TEXT NOT NULL,
                    volume_step TEXT NOT NULL,
                    exit_mode TEXT NOT NULL,
                    status TEXT NOT NULL,
                    client_intent_id TEXT,
                    broker_position_id INTEGER,
                    be_armed INTEGER NOT NULL DEFAULT 0,
                    partial_taken INTEGER NOT NULL DEFAULT 0,
                    pyramid_added INTEGER NOT NULL DEFAULT 0,
                    last_m15_bar_end TEXT,
                    opened_at TEXT NOT NULL,
                    closed_at TEXT,
                    close_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS v3_orb_fired_days (
                    instrument TEXT NOT NULL,
                    ny_date TEXT NOT NULL,
                    fired_at TEXT NOT NULL,
                    client_intent_id TEXT,
                    PRIMARY KEY(instrument, ny_date)
                );
                CREATE TABLE IF NOT EXISTS v3_audit_events (
                    audit_id TEXT PRIMARY KEY,
                    occurred_at TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    instrument TEXT,
                    outcome TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS v3_audit_time ON v3_audit_events(occurred_at);
                """
            )
            self.db.execute(f"PRAGMA application_id={V3_APPLICATION_ID}")
            self.db.execute("PRAGMA user_version=1")

    def _load_fired_orb_days(self) -> None:
        with self._lock:
            rows = self.db.execute(
                "SELECT ny_date FROM v3_orb_fired_days WHERE instrument=?",
                (self.orb_engine.spec.canonical_symbol,),
            ).fetchall()
            for r in rows:
                self.orb_engine._fired_ny_dates.add(str(r["ny_date"]))

    def _audit_locked(
        self,
        now: datetime,
        stage: str,
        instrument: str | None,
        outcome: str,
        detail: str,
    ) -> None:
        self.db.execute(
            """INSERT INTO v3_audit_events (audit_id, occurred_at, stage, instrument, outcome, detail)
            VALUES (?, ?, ?, ?, ?, ?)""",
            (str(uuid4()), now.isoformat(), stage, instrument, outcome, detail[:500]),
        )

    def _active_open_risk_usd_locked(self) -> Decimal:
        """Compute current open stop-loss risk USD across all live v3 legs (BE-armed legs = 0)."""
        rows = self.db.execute(
            "SELECT * FROM v3_open_legs WHERE status IN ('pending_fill', 'open')"
        ).fetchall()
        total = Decimal("0")
        for r in rows:
            spec = get_instrument_spec(str(r["instrument"]))
            if spec is None:
                continue
            entry = Decimal(str(r["entry_price"]))
            active_sl = Decimal(str(r["active_stop_price"]))
            qty = Decimal(str(r["open_quantity"]))
            side = str(r["side"])
            if side == "buy":
                downside = max(Decimal("0"), entry - active_sl)
            else:
                downside = max(Decimal("0"), active_sl - entry)
            if downside <= Decimal("0"):
                continue
            risk_per_u, _ = instrument_unit_economics_usd(
                spec,
                entry_price=entry,
                stop_distance_price=downside,
            )
            total += risk_per_u * qty
        return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def _open_positions_for_portfolio_locked(
        self, base_portfolio: PortfolioSnapshot
    ) -> PortfolioSnapshot:
        """Merge live v3 tracked legs into PortfolioSnapshot.positions so max-1/symbol is enforced."""
        by_inst: dict[str, Decimal] = {}
        for p in base_portfolio.positions:
            canon = canonicalize_instrument(p.instrument)
            if p.quantity != Decimal("0"):
                by_inst[canon] = by_inst.get(canon, Decimal("0")) + p.quantity
        rows = self.db.execute(
            "SELECT instrument, side, open_quantity FROM v3_open_legs WHERE status IN ('pending_fill', 'open')"
        ).fetchall()
        for r in rows:
            canon = canonicalize_instrument(str(r["instrument"]))
            qty = Decimal(str(r["open_quantity"]))
            signed = qty if str(r["side"]) == "buy" else -qty
            if canon not in by_inst:
                by_inst[canon] = signed
        merged = tuple(Position(instrument=k, quantity=v) for k, v in sorted(by_inst.items()))
        return base_portfolio.model_copy(update={"positions": merged})

    def on_macro_catalyst_decision(
        self,
        *,
        event: Event,
        decision: AgentDecision,
        equity_usd: Decimal,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """Track A hook: arm multi-asset `-35%` pullback & NAS100 5m-ORB watchlines after Gemini 4 signal."""
        now_utc = utc(now or self.clock())
        eur_dir = _extract_eurusd_macro_direction(decision)
        if eur_dir is None:
            return ()

        ladder = self.ladder_policy.evaluate_tier(equity_usd)
        if ladder.phase == "halted":
            return ()

        tapes: dict[str, MacroAssetTape] = {}
        for canon in ("EUR/USD", "USD/JPY", "NAS100"):
            if canon == "EUR/USD" and not self.route_eurusd_in_v3:
                continue
            if canon not in self.instruments or canon not in ladder.unlocked_instruments:
                continue
            broker_sym = to_broker_symbol(canon)
            samples = self.quote_store.recent_mids(
                broker_sym,
                now_utc,
                lookback=timedelta(hours=4),
                basis=self.basis,
            )
            m5_bars = build_causal_bars(
                samples, cutoff=now_utc, timeframe_seconds=300, instrument=canon
            )
            if len(m5_bars) < 15:
                continue
            pre_atr14 = compute_wilder_atr(m5_bars[:-1], period=14)
            if pre_atr14 is None or pre_atr14 <= Decimal("0"):
                continue
            tapes[canon] = MacroAssetTape(
                instrument=canon,
                pre_atr14=pre_atr14,
                shock_bar=m5_bars[-1],
            )

        if not tapes:
            return ()

        candidates = route_macro_catalyst(
            eurusd_direction=eur_dir,
            ladder=ladder,
            tapes=tapes,
        )
        if not candidates:
            return ()

        armed_ids: list[str] = []
        expires_at = now_utc + timedelta(minutes=self.watchline_ttl_minutes)
        with self._lock, self.db:
            for cand in candidates:
                specs_to_arm: list[tuple[str, Decimal]] = [("pullback", cand.pullback_watch_price)]
                if cand.orb_breakout_price is not None and cand.instrument == "NAS100":
                    specs_to_arm.append(("orb", cand.orb_breakout_price))
                for trig_kind, trig_px in specs_to_arm:
                    wid = f"w3-{cand.broker_symbol.lower()}-{uuid4().hex[:10]}"
                    cur = self.db.execute(
                        """INSERT OR IGNORE INTO v3_watchlines (
                            watch_id, source_event_id, instrument, broker_symbol, engine, side,
                            trigger_kind, trigger_price, stop_loss_price, initial_risk_distance,
                            rationale, status, created_at, expires_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)""",
                        (
                            wid,
                            event.event_id,
                            cand.instrument,
                            cand.broker_symbol,
                            cand.engine,
                            cand.side,
                            trig_kind,
                            str(trig_px),
                            str(cand.stop_loss_price),
                            str(cand.initial_risk_distance),
                            cand.rationale,
                            now_utc.isoformat(),
                            expires_at.isoformat(),
                        ),
                    )
                    if cur.rowcount:
                        armed_ids.append(wid)
                        self._audit_locked(
                            now_utc,
                            "track_a_watchline",
                            cand.instrument,
                            "armed",
                            f"engine={cand.engine} side={cand.side} kind={trig_kind} trig={trig_px} sl={cand.stop_loss_price}",
                        )
        return tuple(armed_ids)

    def _dispatch_approved_entry_locked(
        self,
        *,
        assessment: PortfolioRiskAssessment,
        engine: str,
        entry_price: Decimal,
        stop_loss_price: Decimal,
        initial_risk_distance: Decimal,
        now: datetime,
        client_intent_id: str,
        leg_suffix: str = "base",
    ) -> str:
        spec = get_instrument_spec(assessment.instrument)
        assert spec is not None and assessment.approved_quantity is not None
        abs_qty = abs(assessment.approved_quantity)
        exit_mode: QullamaggieExitMode = assessment.ladder.exit_mode
        if assessment.instrument == "EUR/USD":
            exit_mode = "QM_Split10E"

        leg_id = f"leg-{spec.broker_symbol.lower()}-{leg_suffix}-{uuid4().hex[:8]}"
        if self.demo_adapter is not None and bool(
            getattr(self.demo_adapter, "allow_orders", False)
        ):
            self.demo_adapter.submit_portfolio_market_order(
                assessment=assessment,
                client_intent_id=client_intent_id,
                stop_loss_price=stop_loss_price,
                entry_price=entry_price,
                take_profit_pips=None,
            )
            leg_status = "pending_fill"
        else:
            leg_status = "open"

        self.db.execute(
            """INSERT INTO v3_open_legs (
                leg_id, instrument, broker_symbol, engine, side,
                entry_price, initial_stop_price, active_stop_price, initial_risk_distance,
                open_quantity, volume_step, exit_mode, status, client_intent_id,
                opened_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                leg_id,
                spec.canonical_symbol,
                spec.broker_symbol,
                engine,
                assessment.side,
                str(entry_price),
                str(stop_loss_price),
                str(stop_loss_price),
                str(initial_risk_distance),
                str(abs_qty),
                str(spec.volume_step),
                exit_mode,
                leg_status,
                client_intent_id,
                now.isoformat(),
            ),
        )
        self._audit_locked(
            now,
            "entry_dispatch",
            spec.canonical_symbol,
            leg_status,
            f"engine={engine} side={assessment.side} qty={abs_qty} entry={entry_price} sl={stop_loss_price} intent={client_intent_id}",
        )
        return leg_id

    def step_watchlines_and_orb(
        self,
        *,
        portfolio: PortfolioSnapshot,
        free_margin_usd: Decimal | None = None,
        is_live_account: bool = False,
        market: MarketSnapshot | None = None,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Evaluate active Track A watchlines and Track B XAU/USD NY 15m-ORB without LLM latency."""
        now_utc = utc(now or self.clock())
        eff_market = market or build_multi_symbol_market_snapshot(
            self.quote_store,
            now_utc,
            instruments=self.instruments,
            basis=self.basis,
        )
        quotes_by_inst = {canonicalize_instrument(q.instrument): q for q in eff_market.quotes}
        eff_free_margin = free_margin_usd if free_margin_usd is not None else portfolio.equity
        triggered_legs: list[str] = []
        rejected_count = 0

        with self._lock, self.db:
            # 1. Expire stale Track A watchlines
            self.db.execute(
                """UPDATE v3_watchlines
                SET status='expired'
                WHERE status='active' AND expires_at <= ?""",
                (now_utc.isoformat(),),
            )
            active_rows = self.db.execute(
                "SELECT * FROM v3_watchlines WHERE status='active' ORDER BY created_at ASC"
            ).fetchall()

            for row in active_rows:
                canon = canonicalize_instrument(str(row["instrument"]))
                q = quotes_by_inst.get(canon)
                if q is None:
                    continue
                side: Literal["buy", "sell"] = "buy" if str(row["side"]) == "buy" else "sell"
                trig_kind = str(row["trigger_kind"])
                trig_px = Decimal(str(row["trigger_price"]))
                sl_px = Decimal(str(row["stop_loss_price"]))
                risk_dist = Decimal(str(row["initial_risk_distance"]))
                entry_px = q.ask if side == "buy" else q.bid

                if trig_kind == "pullback":
                    hit = entry_px <= trig_px if side == "buy" else entry_px >= trig_px
                else:  # orb breakout
                    hit = entry_px >= trig_px if side == "buy" else entry_px <= trig_px
                if not hit:
                    continue

                eff_port = self._open_positions_for_portfolio_locked(portfolio)
                open_risk = self._active_open_risk_usd_locked()
                assess = self.risk_engine.assess_entry(
                    instrument=canon,
                    side=side,
                    stop_loss_price=sl_px,
                    portfolio=eff_port,
                    market=eff_market,
                    free_margin_usd=eff_free_margin,
                    open_risk_usd=open_risk,
                    is_live_account=is_live_account,
                    track="macro",
                )
                if assess.outcome != "approve":
                    rejected_count += 1
                    self.db.execute(
                        "UPDATE v3_watchlines SET status='cancelled', reject_reason=? WHERE watch_id=?",
                        (",".join(assess.reasons), str(row["watch_id"])),
                    )
                    self._audit_locked(
                        now_utc,
                        "track_a_trigger",
                        canon,
                        "rejected",
                        f"watch={row['watch_id']} reasons={','.join(assess.reasons)}",
                    )
                    continue

                cid = f"v3-{str(row['broker_symbol']).lower()}-{str(row['watch_id'])[-10:]}"
                try:
                    leg_id = self._dispatch_approved_entry_locked(
                        assessment=assess,
                        engine=str(row["engine"]),
                        entry_price=entry_px,
                        stop_loss_price=sl_px,
                        initial_risk_distance=risk_dist,
                        now=now_utc,
                        client_intent_id=cid,
                    )
                except Exception as exc:
                    rejected_count += 1
                    self.db.execute(
                        "UPDATE v3_watchlines SET status='cancelled', reject_reason=? WHERE watch_id=?",
                        (str(exc)[:200], str(row["watch_id"])),
                    )
                    self._audit_locked(
                        now_utc,
                        "track_a_trigger",
                        canon,
                        "dispatch_error",
                        f"watch={row['watch_id']} err={exc}",
                    )
                    continue

                self.db.execute(
                    """UPDATE v3_watchlines
                    SET status='triggered', triggered_at=?, client_intent_id=?
                    WHERE watch_id=?""",
                    (now_utc.isoformat(), cid, str(row["watch_id"])),
                )
                # Cancel any sibling watchline for the same symbol & event once filled
                self.db.execute(
                    """UPDATE v3_watchlines
                    SET status='cancelled', reject_reason='sibling_watchline_triggered'
                    WHERE status='active' AND source_event_id=? AND instrument=? AND watch_id != ?""",
                    (str(row["source_event_id"]), canon, str(row["watch_id"])),
                )
                triggered_legs.append(leg_id)

            # 2. Track B: XAU/USD NY 09:30-09:45 15m-ORB (only when Phase 2+ unlocked!)
            ladder = self.ladder_policy.evaluate_tier(portfolio.equity)
            orb_sym = self.orb_engine.spec.canonical_symbol
            if ladder.xauusd_unlocked and orb_sym in self.instruments:
                xau_samples = self.quote_store.recent_mids(
                    self.orb_engine.spec.broker_symbol,
                    now_utc,
                    lookback=timedelta(hours=30),
                    basis=self.basis,
                )
                if xau_samples:
                    m5_bars = build_causal_bars(
                        xau_samples, cutoff=now_utc, timeframe_seconds=300, instrument=orb_sym
                    )
                    h1_bars = build_causal_bars(
                        xau_samples, cutoff=now_utc, timeframe_seconds=3600, instrument=orb_sym
                    )
                    orb_sig = self.orb_engine.evaluate(
                        m5_bars=m5_bars,
                        h1_bars=h1_bars,
                        as_of=now_utc,
                        mark_fired=False,
                    )
                    if orb_sig is not None:
                        q_xau = quotes_by_inst.get(orb_sym)
                        entry_px = (
                            (q_xau.ask if orb_sig.side == "buy" else q_xau.bid)
                            if q_xau is not None
                            else orb_sig.trigger_close
                        )
                        eff_port = self._open_positions_for_portfolio_locked(portfolio)
                        open_risk = self._active_open_risk_usd_locked()
                        assess = self.risk_engine.assess_entry(
                            instrument=orb_sym,
                            side=orb_sig.side,
                            stop_loss_price=orb_sig.stop_loss_price,
                            portfolio=eff_port,
                            market=eff_market,
                            free_margin_usd=eff_free_margin,
                            open_risk_usd=open_risk,
                            is_live_account=is_live_account,
                            track="structural_orb",
                        )
                        if assess.outcome == "approve":
                            cid = f"v3-orb-xau-{orb_sig.ny_date.replace('-', '')}"
                            try:
                                leg_id = self._dispatch_approved_entry_locked(
                                    assessment=assess,
                                    engine=orb_sig.engine,
                                    entry_price=entry_px,
                                    stop_loss_price=orb_sig.stop_loss_price,
                                    initial_risk_distance=orb_sig.initial_risk_distance,
                                    now=now_utc,
                                    client_intent_id=cid,
                                )
                                self.orb_engine._fired_ny_dates.add(orb_sig.ny_date)
                                self.db.execute(
                                    """INSERT OR IGNORE INTO v3_orb_fired_days
                                    (instrument, ny_date, fired_at, client_intent_id)
                                    VALUES (?, ?, ?, ?)""",
                                    (orb_sym, orb_sig.ny_date, now_utc.isoformat(), cid),
                                )
                                triggered_legs.append(leg_id)
                            except Exception as exc:
                                rejected_count += 1
                                self._audit_locked(
                                    now_utc,
                                    "track_b_orb",
                                    orb_sym,
                                    "dispatch_error",
                                    f"ny_date={orb_sig.ny_date} err={exc}",
                                )
                        else:
                            rejected_count += 1
                            self._audit_locked(
                                now_utc,
                                "track_b_orb",
                                orb_sym,
                                "rejected",
                                f"ny_date={orb_sig.ny_date} reasons={','.join(assess.reasons)}",
                            )

        return {
            "triggered_legs": tuple(triggered_legs),
            "rejected": rejected_count,
        }

    def _sync_broker_legs_locked(self, now: datetime) -> None:
        if self.demo_adapter is None:
            return
        open_broker = self.demo_adapter.open_positions()
        by_label = {str(p.get("label") or ""): p for p in open_broker}
        by_pid = {int(p["broker_position_id"]): p for p in open_broker}

        rows = self.db.execute(
            "SELECT * FROM v3_open_legs WHERE status IN ('pending_fill', 'open')"
        ).fetchall()
        for r in rows:
            leg_id = str(r["leg_id"])
            status = str(r["status"])
            cid = str(r["client_intent_id"] or "")
            pid = int(r["broker_position_id"]) if r["broker_position_id"] is not None else None

            if status == "pending_fill" and cid:
                matched = by_label.get(f"el:{cid}")
                if matched is not None:
                    self.db.execute(
                        """UPDATE v3_open_legs
                        SET status='open',
                            broker_position_id=?,
                            entry_price=?,
                            open_quantity=?
                        WHERE leg_id=?""",
                        (
                            int(matched["broker_position_id"]),
                            str(matched["entry_price"]),
                            str(matched["volume_units"]),
                            leg_id,
                        ),
                    )
                    continue
                intent_row = self.demo_adapter.db.execute(
                    "SELECT status FROM demo_broker_intents WHERE client_intent_id=?",
                    (cid,),
                ).fetchone()
                if intent_row is not None and str(intent_row["status"]) in (
                    "rejected",
                    "expired",
                    "cancelled",
                ):
                    self.db.execute(
                        """UPDATE v3_open_legs
                        SET status='cancelled', closed_at=?, close_reason=?
                        WHERE leg_id=?""",
                        (now.isoformat(), f"broker_intent_{intent_row['status']}", leg_id),
                    )
            elif status == "open" and pid is not None:
                if pid not in by_pid:
                    self.db.execute(
                        """UPDATE v3_open_legs
                        SET status='closed', closed_at=?, close_reason='broker_closed'
                        WHERE leg_id=?""",
                        (now.isoformat(), leg_id),
                    )
                else:
                    bp = by_pid[pid]
                    self.db.execute(
                        "UPDATE v3_open_legs SET open_quantity=? WHERE leg_id=?",
                        (str(bp["volume_units"]), leg_id),
                    )

    def step_qullamaggie_exits(
        self,
        *,
        portfolio: PortfolioSnapshot,
        free_margin_usd: Decimal | None = None,
        is_live_account: bool = False,
        market: MarketSnapshot | None = None,
        now: datetime | None = None,
    ) -> tuple[dict[str, Any], ...]:
        """Advance Qullamaggie BE / partial split / pyramid / M15 EMA exits on all open v3 legs."""
        now_utc = utc(now or self.clock())
        eff_market = market or build_multi_symbol_market_snapshot(
            self.quote_store,
            now_utc,
            instruments=self.instruments,
            basis=self.basis,
        )
        quotes_by_inst = {canonicalize_instrument(q.instrument): q for q in eff_market.quotes}
        eff_free_margin = free_margin_usd if free_margin_usd is not None else portfolio.equity
        actions_taken: list[dict[str, Any]] = []

        with self._lock, self.db:
            self._sync_broker_legs_locked(now_utc)
            open_rows = self.db.execute(
                "SELECT * FROM v3_open_legs WHERE status='open' ORDER BY opened_at ASC"
            ).fetchall()

            for r in open_rows:
                leg_id = str(r["leg_id"])
                canon = canonicalize_instrument(str(r["instrument"]))
                spec = get_instrument_spec(canon)
                q = quotes_by_inst.get(canon)
                if spec is None or q is None:
                    continue

                side: Literal["buy", "sell"] = "buy" if str(r["side"]) == "buy" else "sell"
                mark_px = q.bid if side == "buy" else q.ask
                policy = _policy_for_leg(canon, str(r["exit_mode"]))
                pid = int(r["broker_position_id"]) if r["broker_position_id"] is not None else None
                use_broker = (
                    self.demo_adapter is not None
                    and bool(getattr(self.demo_adapter, "allow_orders", False))
                    and pid is not None
                )

                samples = self.quote_store.recent_mids(
                    spec.broker_symbol,
                    now_utc,
                    lookback=timedelta(hours=10),
                    basis=self.basis,
                )
                m15_bars = build_causal_bars(
                    samples, cutoff=now_utc, timeframe_seconds=900, instrument=canon
                )
                m5_bars = build_causal_bars(
                    samples, cutoff=now_utc, timeframe_seconds=300, instrument=canon
                )
                m15_close = m15_bars[-1].close if m15_bars else None
                m15_end = m15_bars[-1].bar_end if m15_bars else None
                m15_ema = (
                    compute_ema([b.close for b in m15_bars], period=policy.ema_period)
                    if m15_bars
                    else None
                )
                cur_atr14 = compute_wilder_atr(m5_bars, period=14) if m5_bars else None

                pos_state = QullamaggiePositionState(
                    instrument=canon,
                    side=side,
                    entry_price=Decimal(str(r["entry_price"])),
                    initial_stop_price=Decimal(str(r["initial_stop_price"])),
                    active_stop_price=Decimal(str(r["active_stop_price"])),
                    initial_risk_distance=Decimal(str(r["initial_risk_distance"])),
                    open_quantity=Decimal(str(r["open_quantity"])),
                    volume_step=Decimal(str(r["volume_step"])),
                    opened_at=datetime.fromisoformat(str(r["opened_at"])),
                    be_armed=bool(r["be_armed"]),
                    partial_taken=bool(r["partial_taken"]),
                    pyramid_added=bool(r["pyramid_added"]),
                    last_m15_bar_end=(
                        datetime.fromisoformat(str(r["last_m15_bar_end"]))
                        if r["last_m15_bar_end"]
                        else None
                    ),
                )

                dec = evaluate_qullamaggie_step(
                    pos_state,
                    now=now_utc,
                    mark_price=mark_px,
                    round_trip_cost_price=spec.round_trip_cost_price,
                    policy=policy,
                    completed_m15_close=m15_close,
                    completed_m15_ema=m15_ema,
                    completed_m15_bar_end=m15_end,
                    current_atr14=cur_atr14,
                )

                if dec.action == "hold":
                    if dec.next_state.last_m15_bar_end != pos_state.last_m15_bar_end:
                        self.db.execute(
                            "UPDATE v3_open_legs SET last_m15_bar_end=? WHERE leg_id=?",
                            (
                                dec.next_state.last_m15_bar_end.isoformat()
                                if dec.next_state.last_m15_bar_end
                                else None,
                                leg_id,
                            ),
                        )
                    continue

                if dec.action == "move_stop_to_be" and dec.new_stop_price is not None:
                    if use_broker and pid is not None:
                        self.demo_adapter.submit_modify_protection(
                            broker_position_id=pid,
                            stop_loss_price=dec.new_stop_price,
                            client_intent_id=f"be-{leg_id}",
                            protective_reason=dec.reason,
                        )
                    self.db.execute(
                        """UPDATE v3_open_legs
                        SET active_stop_price=?, be_armed=1
                        WHERE leg_id=?""",
                        (str(dec.new_stop_price), leg_id),
                    )
                elif (
                    dec.action == "partial_close_and_be"
                    and dec.close_quantity is not None
                    and dec.new_stop_price is not None
                ):
                    if use_broker and pid is not None:
                        self.demo_adapter.submit_close_position(
                            broker_position_id=pid,
                            volume_units=_norm_vol_num(dec.close_quantity),
                            client_intent_id=f"split-{leg_id}",
                            protective_reason=dec.reason,
                        )
                        self.demo_adapter.submit_modify_protection(
                            broker_position_id=pid,
                            stop_loss_price=dec.new_stop_price,
                            client_intent_id=f"be-{leg_id}",
                            protective_reason=dec.reason,
                        )
                    self.db.execute(
                        """UPDATE v3_open_legs
                        SET active_stop_price=?, open_quantity=?, be_armed=1, partial_taken=1
                        WHERE leg_id=?""",
                        (str(dec.new_stop_price), str(dec.next_state.open_quantity), leg_id),
                    )
                elif (
                    dec.action == "pyramid_add_and_be"
                    and dec.new_stop_price is not None
                    and dec.pyramid_add_quantity is not None
                    and dec.pyramid_stop_price is not None
                ):
                    if use_broker and pid is not None:
                        self.demo_adapter.submit_modify_protection(
                            broker_position_id=pid,
                            stop_loss_price=dec.new_stop_price,
                            client_intent_id=f"be-{leg_id}",
                            protective_reason="qullamaggie_be_before_pyramid",
                        )
                    # Lock BE on base leg first; then attempt 0.5x Free-Roll Pyramid through PortfolioHardRiskEngine
                    self.db.execute(
                        """UPDATE v3_open_legs
                        SET active_stop_price=?, be_armed=1, pyramid_added=1
                        WHERE leg_id=?""",
                        (str(dec.new_stop_price), leg_id),
                    )
                    # Note: base leg is now at BE (0 stop risk); assess pyramid leg with open_same_symbol excluded
                    pyr_port = portfolio.model_copy(
                        update={
                            "positions": tuple(
                                p
                                for p in portfolio.positions
                                if canonicalize_instrument(p.instrument) != canon
                            )
                        }
                    )
                    pyr_assess = self.risk_engine.assess_entry(
                        instrument=canon,
                        side=side,
                        stop_loss_price=dec.pyramid_stop_price,
                        portfolio=pyr_port,
                        market=eff_market,
                        free_margin_usd=eff_free_margin,
                        open_risk_usd=self._active_open_risk_usd_locked(),
                        is_live_account=is_live_account,
                        track="structural_orb" if canon == "XAU/USD" else "macro",
                    )
                    if pyr_assess.outcome == "approve" and pyr_assess.approved_quantity is not None:
                        capped_qty = min(
                            abs(pyr_assess.approved_quantity), dec.pyramid_add_quantity
                        )
                        if capped_qty >= spec.min_volume:
                            signed_pyr = capped_qty if side == "buy" else -capped_qty
                            capped_assess = pyr_assess.model_copy(
                                update={"approved_quantity": signed_pyr}
                            )
                            self._dispatch_approved_entry_locked(
                                assessment=capped_assess,
                                engine=f"{r['engine']}_pyr",
                                entry_price=q.ask if side == "buy" else q.bid,
                                stop_loss_price=dec.pyramid_stop_price,
                                initial_risk_distance=abs(
                                    (q.ask if side == "buy" else q.bid) - dec.pyramid_stop_price
                                ),
                                now=now_utc,
                                client_intent_id=f"pyr-{leg_id}",
                                leg_suffix="pyr",
                            )
                else:
                    # Full close: close_stop_loss / close_m15_ema_trail / close_daily_flatten / close_max_holding
                    if use_broker and pid is not None:
                        self.demo_adapter.submit_close_position(
                            broker_position_id=pid,
                            client_intent_id=f"exit-{leg_id}-{dec.action[:8]}",
                            protective_reason=dec.reason,
                        )
                    self.db.execute(
                        """UPDATE v3_open_legs
                        SET status='closed', closed_at=?, close_reason=?, last_m15_bar_end=?
                        WHERE leg_id=?""",
                        (
                            now_utc.isoformat(),
                            dec.reason,
                            (
                                dec.next_state.last_m15_bar_end.isoformat()
                                if dec.next_state.last_m15_bar_end
                                else None
                            ),
                            leg_id,
                        ),
                    )

                self._audit_locked(
                    now_utc,
                    "qullamaggie_exit",
                    canon,
                    dec.action,
                    f"leg={leg_id} reason={dec.reason} sl={dec.new_stop_price} close_qty={dec.close_quantity}",
                )
                actions_taken.append(
                    {
                        "leg_id": leg_id,
                        "instrument": canon,
                        "action": dec.action,
                        "reason": dec.reason,
                    }
                )
        return tuple(actions_taken)


def inspect_v3_orchestrator_readonly(
    state_db_path: Path,
    *,
    equity_usd: Decimal,
    ladder_policy: CapitalLadderPolicy = CapitalLadderPolicy(),
) -> dict[str, Any] | None:
    """Read-only telemetry extractor for `dashboard.py` (`?mode=ro`, zero write lock contention)."""
    resolved = state_db_path.resolve()
    if not resolved.is_file():
        return None
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        app_id = conn.execute("PRAGMA application_id").fetchone()[0]
        if app_id != V3_APPLICATION_ID:
            return None

        watch_rows = conn.execute(
            """SELECT watch_id, instrument, broker_symbol, engine, side, trigger_kind,
                      trigger_price, stop_loss_price, rationale, created_at, expires_at
            FROM v3_watchlines
            WHERE status='active'
            ORDER BY created_at DESC LIMIT 20"""
        ).fetchall()
        leg_rows = conn.execute(
            """SELECT leg_id, instrument, broker_symbol, engine, side, entry_price,
                      active_stop_price, open_quantity, exit_mode, status,
                      broker_position_id, be_armed, partial_taken, pyramid_added, opened_at
            FROM v3_open_legs
            WHERE status IN ('pending_fill', 'open')
            ORDER BY opened_at DESC"""
        ).fetchall()
        audit_rows = conn.execute(
            """SELECT occurred_at, stage, instrument, outcome, detail
            FROM v3_audit_events
            ORDER BY occurred_at DESC LIMIT 20"""
        ).fetchall()

        open_risk_usd = Decimal("0")
        open_legs: list[dict[str, Any]] = []
        for r in leg_rows:
            spec = get_instrument_spec(str(r["instrument"]))
            entry = Decimal(str(r["entry_price"]))
            sl = Decimal(str(r["active_stop_price"]))
            qty = Decimal(str(r["open_quantity"]))
            side = str(r["side"])
            leg_risk = Decimal("0")
            if spec is not None:
                down = max(Decimal("0"), entry - sl if side == "buy" else sl - entry)
                if down > Decimal("0"):
                    rpu, _ = instrument_unit_economics_usd(
                        spec, entry_price=entry, stop_distance_price=down
                    )
                    leg_risk = (rpu * qty).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    open_risk_usd += leg_risk
            open_legs.append(
                {
                    "leg_id": str(r["leg_id"]),
                    "instrument": str(r["instrument"]),
                    "broker_symbol": str(r["broker_symbol"]),
                    "engine": str(r["engine"]),
                    "side": side,
                    "entry_price": float(entry),
                    "active_stop_price": float(sl),
                    "open_quantity": _norm_vol_num(qty),
                    "exit_mode": str(r["exit_mode"]),
                    "status": str(r["status"]),
                    "broker_position_id": r["broker_position_id"],
                    "be_armed": bool(r["be_armed"]),
                    "partial_taken": bool(r["partial_taken"]),
                    "pyramid_added": bool(r["pyramid_added"]),
                    "open_risk_usd": float(leg_risk),
                    "opened_at": str(r["opened_at"]),
                }
            )

        open_risk_pct = (
            float((open_risk_usd / equity_usd * Decimal("100")).quantize(Decimal("0.01")))
            if equity_usd > Decimal("0")
            else 0.0
        )
        return {
            "enabled": True,
            "open_risk_usd": float(open_risk_usd),
            "open_risk_pct": open_risk_pct,
            "max_simultaneous_risk_pct": float(
                ladder_policy.max_simultaneous_risk_pct * Decimal("100")
            ),
            "active_watchlines": [
                {
                    "watch_id": str(w["watch_id"]),
                    "instrument": str(w["instrument"]),
                    "broker_symbol": str(w["broker_symbol"]),
                    "engine": str(w["engine"]),
                    "side": str(w["side"]),
                    "trigger_kind": str(w["trigger_kind"]),
                    "trigger_price": float(Decimal(str(w["trigger_price"]))),
                    "stop_loss_price": float(Decimal(str(w["stop_loss_price"]))),
                    "rationale": str(w["rationale"]),
                    "created_at": str(w["created_at"]),
                    "expires_at": str(w["expires_at"]),
                }
                for w in watch_rows
            ],
            "open_legs": open_legs,
            "recent_events": [
                {
                    "occurred_at": str(a["occurred_at"]),
                    "stage": str(a["stage"]),
                    "instrument": a["instrument"],
                    "outcome": str(a["outcome"]),
                    "detail": str(a["detail"]),
                }
                for a in audit_rows
            ],
        }
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()
