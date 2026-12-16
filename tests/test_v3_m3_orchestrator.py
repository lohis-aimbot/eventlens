"""End-to-end integration tests for Blueprint v3 Milestone M3:
- Multi-symbol ShadowRunner bridge attachment & ingestion (EURUSD, NAS100, USDJPY, XAUUSD)
- Track A macro catalyst (anti-chase HOLD + watch_condition) -> NAS100/USDJPY watchlines ->
  PortfolioHardRiskEngine Margin-Clamp -> DemoOrderIntent multi-symbol dispatch
- Qullamaggie BE modify_protection + M15 EMA close_position + fractional NAS100 deal reconciliation
- Track B XAU/USD NY 15m-ORB Phase 1 lock vs Phase 2 unlock + SQLite restart dedup
- Dashboard `v3_runtime` read-only live telemetry export.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

from eventlens.contracts import (
    AgentContext,
    AgentDecision,
    Event,
    MarketSnapshot,
    MarketStateCard,
    PortfolioSnapshot,
)
from eventlens.dashboard import build_dashboard_snapshot
from eventlens.quotes import BridgeQuote, BridgeStart, QuoteStore
from eventlens.runtime import IntradayEventRuntime, ShadowRunner, SQLiteRuntimeStore
from eventlens.sqlite_memory import SQLiteThesisMemory
from eventlens.trading.ctrader_cli_broker import (
    CTraderCliDemoBrokerAdapter,
    CTraderCliDemoExecutionEngine,
)
from eventlens.trading.execution import ProtectiveExitPolicy, SQLiteShadowLedger
from eventlens.trading.risk import DeterministicHardRiskEngine, RiskPolicy
from eventlens.trading.v3_orchestrator import MultiAssetV3Orchestrator


def _seed_symbol_ticks(
    qstore: QuoteStore,
    *,
    symbol: str,
    digits: int,
    pip_size: str,
    start_ts: datetime,
    ticks: list[tuple[datetime, Decimal, Decimal]],
) -> None:
    sid = uuid4()
    st = BridgeStart(
        version=1,
        kind="start",
        session_id=sid,
        account_mode="demo",
        running_mode="realtime",
        symbol=symbol,  # type: ignore[arg-type]
        started_at=start_ts,
        sample_interval_ms=200,
        duration_seconds=86400,
        digits=digits,
        pip_size=Decimal(pip_size),
        commission=Decimal("3.0"),
        commission_type="UsdPerMillionUsdVolume",
    )
    qstore.start(st, start_ts, basis="live_poll")
    for seq, (ts, bid, ask) in enumerate(ticks, start=1):
        bq = BridgeQuote(
            version=1,
            kind="quote",
            session_id=sid,
            sequence=seq,
            symbol=symbol,  # type: ignore[arg-type]
            source_at=ts,
            bridge_at=ts,
            bid=bid,
            ask=ask,
        )
        qstore.record(bq, ts, bq.model_dump_json())


def _write_reconcile_snapshot(
    bridge_dir: Path,
    *,
    bridge_session_id: str,
    seq: int,
    emitted_at: datetime,
    equity_usd: Decimal,
    free_margin_usd: Decimal,
    open_positions: list[dict] | None = None,
    closed_deals: list[dict] | None = None,
) -> None:
    ev = {
        "version": 1,
        "kind": "reconcile_snapshot",
        "bridge_session_id": bridge_session_id,
        "bridge_started_at": (emitted_at - timedelta(minutes=10)).isoformat(),
        "event_seq": seq,
        "emitted_at": emitted_at.isoformat(),
        "trigger": "test",
        "account_mode": "demo",
        "is_live": False,
        "account_number": 9876543,
        "account_currency": "USD",
        "allow_demo_orders": True,
        "symbol": "EURUSD",
        "symbols": ["EURUSD", "NAS100", "USDJPY", "XAUUSD"],
        "balance_usd": str(equity_usd),
        "equity_usd": str(equity_usd),
        "margin_used_usd": str(max(Decimal("0"), equity_usd - free_margin_usd)),
        "free_margin_usd": str(free_margin_usd),
        "open_positions": open_positions or [],
        "pending_orders": [],
        "closed_deals": closed_deals or [],
    }
    with (bridge_dir / "execution-events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev) + "\n")


def _write_order_event(
    bridge_dir: Path,
    *,
    bridge_session_id: str,
    seq: int,
    emitted_at: datetime,
    payload: dict,
) -> None:
    ev = {
        "version": 1,
        "kind": "order_event",
        "bridge_session_id": bridge_session_id,
        "bridge_started_at": (emitted_at - timedelta(minutes=10)).isoformat(),
        "event_seq": seq,
        "emitted_at": emitted_at.isoformat(),
        "account_mode": "demo",
        "is_live": False,
        "account_number": 9876543,
        "account_currency": "USD",
        **payload,
    }
    with (bridge_dir / "execution-events.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(ev) + "\n")


class _NoOpAgent:
    async def decide(self, context: AgentContext) -> AgentDecision:
        return AgentDecision(
            decision_id="d-noop",
            event_id=context.event.event_id,
            based_on_memory_version=context.memory.memory_version,
            based_on_snapshot_id=context.portfolio.snapshot_id,
            provider="gemini",
            model_version="gemini-4-hydrogen",
            prompt_version="single-pass-agent-v5.0",
            started_at=context.as_of,
            completed_at=context.as_of,
            valid_until=context.as_of + timedelta(seconds=60),
            portfolio_action="HOLD",
            rationale="noop",
        )


def test_shadow_runner_attaches_four_concurrent_bridge_symbols(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    now_box = [t0 + timedelta(seconds=2)]
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    qstore = QuoteStore(tmp_path / "quotes.sqlite", clock=lambda: now_box[0])
    shd_db = tmp_path / "shd.sqlite"
    ledger = SQLiteShadowLedger(
        shd_db, initial_cash_usd=Decimal("168.70"), clock=lambda: now_box[0]
    )
    store = SQLiteRuntimeStore(shd_db)
    mem = SQLiteThesisMemory(tmp_path / "mem.sqlite", clock=lambda: now_box[0], allow_targets=True)
    rt = IntradayEventRuntime(
        memory=mem,
        portfolio_state=ledger,
        market_provider=lambda ts: MarketSnapshot(snapshot_id="m0", as_of=ts, quotes=()),
        agent=_NoOpAgent(),
        risk_engine=DeterministicHardRiskEngine(clock=lambda: now_box[0]),
        shadow_executor=ledger,
        state_store=store,
        clock=lambda: now_box[0],
    )

    files: dict[str, tuple[Path, str]] = {}
    for sym, digits, pip_sz, bid, ask in [
        ("EURUSD", 5, "0.0001", "1.08400", "1.08405"),
        ("NAS100", 2, "1.0", "26560.00", "26561.50"),
        ("USDJPY", 3, "0.01", "150.100", "150.109"),
        ("XAUUSD", 2, "0.1", "3770.00", "3770.30"),
    ]:
        sid = uuid4()
        st = BridgeStart(
            version=1,
            kind="start",
            session_id=sid,
            account_mode="demo",
            running_mode="realtime",
            symbol=sym,  # type: ignore[arg-type]
            started_at=t0,
            sample_interval_ms=200,
            duration_seconds=43200,
            digits=digits,
            pip_size=Decimal(pip_sz),
            commission=Decimal("3.0"),
            commission_type="UsdPerMillionUsdVolume",
        )
        q1 = BridgeQuote(
            version=1,
            kind="quote",
            session_id=sid,
            sequence=1,
            symbol=sym,  # type: ignore[arg-type]
            source_at=t0 + timedelta(seconds=1),
            bridge_at=t0 + timedelta(seconds=1),
            bid=Decimal(bid),
            ask=Decimal(ask),
        )
        fp = bridge_dir / f"quotes-{sym}-{sid}.jsonl"
        fp.write_text(st.model_dump_json() + "\n" + q1.model_dump_json() + "\n", encoding="utf-8")
        files[sym] = (fp, str(sid))

    try:
        runner = ShadowRunner(
            runtime=rt,
            ledger=ledger,
            quote_store=qstore,
            quote_bridge_dir=bridge_dir,
            bridge_symbols=("EURUSD", "NAS100", "USDJPY", "XAUUSD"),
            clock=lambda: now_box[0],
        )
        # All 4 preexisting active sessions attached cleanly on startup
        for sym, (_, sid_str) in files.items():
            assert qstore.has_session(sid_str), f"Missing attached session for {sym}"
            assert qstore.last_sequence(sid_str) == 1

        # Append sequence=2 to every symbol and verify live poll ingests all 4
        now_box[0] = t0 + timedelta(seconds=3)
        for sym, (fp, sid_str) in files.items():
            q2 = BridgeQuote(
                version=1,
                kind="quote",
                session_id=sid_str,  # type: ignore[arg-type]
                sequence=2,
                symbol=sym,  # type: ignore[arg-type]
                source_at=t0 + timedelta(seconds=2),
                bridge_at=t0 + timedelta(seconds=2),
                bid=Decimal("1.08410")
                if sym == "EURUSD"
                else Decimal("150.110")
                if sym == "USDJPY"
                else Decimal("26562.00")
                if sym == "NAS100"
                else Decimal("3771.00"),
                ask=Decimal("1.08415")
                if sym == "EURUSD"
                else Decimal("150.119")
                if sym == "USDJPY"
                else Decimal("26563.50")
                if sym == "NAS100"
                else Decimal("3771.30"),
            )
            with fp.open("a", encoding="utf-8") as fh:
                fh.write(q2.model_dump_json() + "\n")
        runner._poll_quote_bridge_sync()
        for sym, (_, sid_str) in files.items():
            assert qstore.last_sequence(sid_str) == 2, f"Seq 2 not ingested for {sym}"
    finally:
        store.close()
        ledger.close()
        qstore.close()


def test_m3_track_a_routing_demo_execution_qullamaggie_be_ema_exit_and_dashboard(
    tmp_path: Path,
) -> None:
    # 2026-12-10 13:35 UTC (overlap session, right after 13:30 US CPI 5m bar closes)
    t_macro = datetime(2026, 12, 10, 13, 35, 0, tzinfo=UTC)
    now_box = [t_macro]
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    qstore = QuoteStore(tmp_path / "quotes.sqlite", clock=lambda: now_box[0])

    # Seed 15 pre-bars + 1 strong CPI shock M5 bar (13:30-13:35) for NAS100 & USDJPY
    start_ts = t_macro - timedelta(minutes=85)
    nas_ticks: list[tuple[datetime, Decimal, Decimal]] = []
    uj_ticks: list[tuple[datetime, Decimal, Decimal]] = []
    for i in range(15):
        bt = t_macro - timedelta(minutes=5 * (16 - i))
        # Steady 10-pt NAS100 bars (ATR ~ 10) and 0.04 JPY USDJPY bars (ATR ~ 0.04)
        nas_ticks.append((bt + timedelta(seconds=10), Decimal("26500.00"), Decimal("26501.50")))
        nas_ticks.append((bt + timedelta(minutes=2), Decimal("26508.00"), Decimal("26509.50")))
        nas_ticks.append((bt + timedelta(minutes=4), Decimal("26498.00"), Decimal("26499.50")))
        uj_ticks.append((bt + timedelta(seconds=10), Decimal("150.000"), Decimal("150.009")))
        uj_ticks.append((bt + timedelta(minutes=2), Decimal("150.030"), Decimal("150.039")))
        uj_ticks.append((bt + timedelta(minutes=4), Decimal("149.990"), Decimal("149.999")))
    # 13:30-13:35 CPI shock bar: NAS100 drops 25 pts (2.5x ATR), USDJPY rallies +0.10 JPY (2.5x ATR)
    shock_t = t_macro - timedelta(minutes=5)
    nas_ticks.extend(
        [
            (shock_t + timedelta(seconds=10), Decimal("26500.00"), Decimal("26501.50")),
            (shock_t + timedelta(minutes=4), Decimal("26474.25"), Decimal("26475.75")),
        ]
    )
    uj_ticks.extend(
        [
            (shock_t + timedelta(seconds=10), Decimal("150.000"), Decimal("150.009")),
            (shock_t + timedelta(minutes=4), Decimal("150.100"), Decimal("150.109")),
        ]
    )
    now_box[0] = t_macro
    _seed_symbol_ticks(
        qstore, symbol="NAS100", digits=2, pip_size="1.0", start_ts=start_ts, ticks=nas_ticks
    )
    _seed_symbol_ticks(
        qstore, symbol="USDJPY", digits=3, pip_size="0.01", start_ts=start_ts, ticks=uj_ticks
    )

    adapter = CTraderCliDemoBrokerAdapter(
        state_db_path=tmp_path / "cli-demo-broker.sqlite",
        bridge_dir=bridge_dir,
        allow_orders=True,
        confirm_demo_execution=True,
        expected_demo_account_number=9876543,
        clock=lambda: now_box[0],
    )
    v3_db = tmp_path / "v3-multi-asset.sqlite"
    orch = MultiAssetV3Orchestrator(
        state_db_path=v3_db,
        quote_store=qstore,
        demo_adapter=adapter,
        clock=lambda: now_box[0],
    )
    bridge_sess = str(uuid4())
    ev_seq = 0
    try:
        # Gemini 4 emits anti-chase HOLD + bearish_eur + watch_condition on US CPI
        cpi_ev = Event(
            event_id="investinglive:us-cpi-dec10",
            source="investinglive_news",
            source_type="macro",
            source_reference="us-cpi",
            source_timestamp=t_macro - timedelta(seconds=5),
            received_timestamp=t_macro,
            raw_text="US November core CPI beats expectations",
        )
        cpi_dec = AgentDecision(
            decision_id="dec-cpi-1",
            event_id=cpi_ev.event_id,
            based_on_memory_version=0,
            based_on_snapshot_id="s-0",
            provider="gemini",
            model_version="gemini-4-hydrogen",
            prompt_version="single-pass-agent-v5.0",
            started_at=t_macro,
            completed_at=t_macro,
            valid_until=t_macro + timedelta(seconds=60),
            portfolio_action="HOLD",
            market_state_card=MarketStateCard(
                market_bias="bearish_eur",
                market_state_note="Hot US CPI supports USD; waiting pullback",
                watch_condition="EUR/USD >= 1.08475",
                updated_at=t_macro,
                source_event_id=cpi_ev.event_id,
            ),
            rationale="Hot CPI, anti-chase pullback watchline",
        )
        armed = orch.on_macro_catalyst_decision(
            event=cpi_ev,
            decision=cpi_dec,
            equity_usd=Decimal("168.70"),
            now=t_macro,
        )
        # Expect USD/JPY pullback + NAS100 pullback + NAS100 5m-ORB watchlines armed
        assert len(armed) == 3

        # Trigger NAS100 pullback (bounce up to 26485) & USDJPY pullback (dip to 150.06)
        t_trig = t_macro + timedelta(minutes=2)
        now_box[0] = t_trig
        _seed_symbol_ticks(
            qstore,
            symbol="NAS100",
            digits=2,
            pip_size="1.0",
            start_ts=t_trig - timedelta(seconds=1),
            ticks=[(t_trig, Decimal("26486.00"), Decimal("26487.50"))],
        )
        _seed_symbol_ticks(
            qstore,
            symbol="USDJPY",
            digits=3,
            pip_size="0.01",
            start_ts=t_trig - timedelta(seconds=1),
            ticks=[(t_trig, Decimal("150.045"), Decimal("150.054"))],
        )
        ev_seq += 1
        _write_reconcile_snapshot(
            bridge_dir,
            bridge_session_id=bridge_sess,
            seq=ev_seq,
            emitted_at=t_trig,
            equity_usd=Decimal("168.70"),
            free_margin_usd=Decimal("168.70"),
        )
        port = PortfolioSnapshot(
            snapshot_id="s-1", as_of=t_trig, base_currency="USD", equity=Decimal("168.70")
        )
        step_res = orch.step_watchlines_and_orb(
            portfolio=port,
            free_margin_usd=Decimal("168.70"),
            now=t_trig,
        )
        assert len(step_res["triggered_legs"]) == 2

        intents = [
            json.loads(ln)
            for ln in (bridge_dir / "order-intents.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        by_sym_intent = {i["symbol"]: i for i in intents if i["intent_type"] == "market_order"}
        assert set(by_sym_intent) == {"NAS100", "USDJPY"}
        assert by_sym_intent["NAS100"]["side"] == "sell"
        assert by_sym_intent["NAS100"]["volume_units"] >= 0.1
        assert by_sym_intent["USDJPY"]["side"] == "buy"
        assert by_sym_intent["USDJPY"]["volume_units"] >= 1000

        # Simulate broker fill for NAS100 sell 0.4 contracts @ 26486.00, SL = 26501.00 (15pt risk)
        nas_cid = by_sym_intent["NAS100"]["client_intent_id"]
        t_fill = t_trig + timedelta(seconds=5)
        now_box[0] = t_fill
        ev_seq += 1
        _write_order_event(
            bridge_dir,
            bridge_session_id=bridge_sess,
            seq=ev_seq,
            emitted_at=t_fill,
            payload={
                "client_intent_id": nas_cid,
                "intent_type": "market_order",
                "symbol": "NAS100",
                "side": "sell",
                "status": "filled",
                "broker_position_id": 55001,
                "requested_units": by_sym_intent["NAS100"]["volume_units"],
                "filled_units": 0.4,
                "fill_price": "26486.00",
                "stop_loss": "26501.00",
                "take_profit": None,
                "sl_confirmed": True,
                "tp_confirmed": False,
                "commission_usd": "-0.10",
            },
        )
        ev_seq += 1
        _write_reconcile_snapshot(
            bridge_dir,
            bridge_session_id=bridge_sess,
            seq=ev_seq,
            emitted_at=t_fill,
            equity_usd=Decimal("168.70"),
            free_margin_usd=Decimal("115.00"),
            open_positions=[
                {
                    "broker_position_id": 55001,
                    "symbol": "NAS100",
                    "side": "sell",
                    "volume_units": 0.4,
                    "entry_price": "26486.00",
                    "stop_loss": "26501.00",
                    "take_profit": None,
                    "sl_confirmed": True,
                    "tp_confirmed": False,
                    "label": f"el:{nas_cid}",
                    "entry_time": t_fill.isoformat(),
                }
            ],
        )
        rec = adapter.reconcile()
        assert rec.clean is True
        assert any(
            p["symbol"] == "NAS100" and p["volume_units"] == 0.4 for p in adapter.open_positions()
        )

        # Legacy EUR/USD CTraderCliDemoExecutionEngine must NEVER count or close NAS100!
        eur_exec = CTraderCliDemoExecutionEngine(
            adapter=adapter,
            risk_policy=RiskPolicy.pepperstone_razor_200_guarded(),
            exit_policy=ProtectiveExitPolicy.pepperstone_razor_200(),
            clock=lambda: now_box[0],
        )
        assert eur_exec.open_quantity_eur() == Decimal("0")

        # Advance NAS100 to +1.2R favorable drop (26466.00) -> Qullamaggie arms BE modify_protection!
        t_be = t_fill + timedelta(minutes=10)
        now_box[0] = t_be
        _seed_symbol_ticks(
            qstore,
            symbol="NAS100",
            digits=2,
            pip_size="1.0",
            start_ts=t_be - timedelta(seconds=1),
            ticks=[(t_be, Decimal("26464.50"), Decimal("26466.00"))],
        )
        be_actions = orch.step_qullamaggie_exits(
            portfolio=port.model_copy(update={"as_of": t_be}),
            free_margin_usd=Decimal("115.00"),
            now=t_be,
        )
        assert any(
            a["instrument"] == "NAS100" and a["action"] == "move_stop_to_be" for a in be_actions
        )
        all_intents = [
            json.loads(ln)
            for ln in (bridge_dir / "order-intents.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip()
        ]
        mod_intents = [i for i in all_intents if i["intent_type"] == "modify_protection"]
        assert len(mod_intents) == 1
        assert mod_intents[0]["symbol"] == "NAS100"
        assert mod_intents[0]["broker_position_id"] == 55001
        assert mod_intents[0]["stop_loss_price"] < 26486.0

        # Seed 12 completed M15 bars ending with a sharp bullish close above EMA(10) -> M15 EMA close exit!
        t_ema = datetime(2026, 12, 10, 17, 0, 1, tzinfo=UTC)
        now_box[0] = t_ema
        m15_ticks: list[tuple[datetime, Decimal, Decimal]] = []
        for idx in range(12):
            bt = datetime(2026, 12, 10, 14, 0, tzinfo=UTC) + timedelta(minutes=15 * idx)
            px = Decimal("26460.00") if idx < 11 else Decimal("26480.00")
            m15_ticks.append(
                (bt + timedelta(minutes=14), px - Decimal("0.75"), px + Decimal("0.75"))
            )
        m15_ticks.append((t_ema, Decimal("26479.25"), Decimal("26480.75")))
        _seed_symbol_ticks(
            qstore,
            symbol="NAS100",
            digits=2,
            pip_size="1.0",
            start_ts=datetime(2026, 12, 10, 13, 59, tzinfo=UTC),
            ticks=m15_ticks,
        )
        exit_actions = orch.step_qullamaggie_exits(
            portfolio=port.model_copy(update={"as_of": t_ema}),
            free_margin_usd=Decimal("115.00"),
            now=t_ema,
        )
        assert any(
            a["instrument"] == "NAS100" and a["action"] == "close_m15_ema_trail"
            for a in exit_actions
        )
        close_intents = [
            json.loads(ln)
            for ln in (bridge_dir / "order-intents.jsonl").read_text(encoding="utf-8").splitlines()
            if ln.strip() and json.loads(ln)["intent_type"] == "close_position"
        ]
        assert len(close_intents) == 1
        assert close_intents[0]["symbol"] == "NAS100"
        assert close_intents[0]["broker_position_id"] == 55001

        # Broker reports fractional 0.4 NAS100 closed deal -> ingested cleanly without int truncation
        ev_seq += 1
        _write_reconcile_snapshot(
            bridge_dir,
            bridge_session_id=bridge_sess,
            seq=ev_seq,
            emitted_at=t_ema + timedelta(seconds=2),
            equity_usd=Decimal("171.00"),
            free_margin_usd=Decimal("171.00"),
            open_positions=[],
            closed_deals=[
                {
                    "closing_deal_id": 88001,
                    "broker_position_id": 55001,
                    "symbol": "NAS100",
                    "position_side": "sell",
                    "volume_units": 0.4,
                    "entry_price": "26486.00",
                    "closing_price": "26480.00",
                    "gross_profit_usd": "2.40",
                    "net_profit_usd": "2.30",
                    "commissions_usd": "-0.10",
                    "swap_usd": "0.00",
                    "label": f"el:{nas_cid}",
                    "entry_time": t_fill.isoformat(),
                    "closing_time": (t_ema + timedelta(seconds=1)).isoformat(),
                }
            ],
        )
        now_box[0] = t_ema + timedelta(seconds=3)
        rec_after = adapter.reconcile()
        assert rec_after.closed_deal_ids_count == 1
        deals = adapter.closed_deals()
        assert len(deals) == 1
        assert deals[0]["symbol"] == "NAS100"
        assert Decimal(str(deals[0]["volume_units"])) == Decimal("0.4")
        # Confirmed fill emission preserves canonical multi-asset symbol + fractional volume
        exit_fills, open_fills = eur_exec._emit_new_confirmed_fills(
            market=None, rec=rec_after, now=now_box[0]
        )
        assert any(
            f.instrument == "NAS100" and f.delta_quantity == Decimal("-0.4") for f in open_fills
        )
        assert any(
            f.instrument == "NAS100"
            and f.delta_quantity == Decimal("0.4")
            and f.realized_pnl_usd == Decimal("2.30")
            for f in exit_fills
        )

        # Dashboard read-only telemetry exposes `v3_runtime`
        shd = SQLiteShadowLedger(tmp_path / "dash.sqlite", initial_cash_usd=Decimal("171.00"))
        shd.close()
        snap = build_dashboard_snapshot(shadow_db=tmp_path / "dash.sqlite", v3_state_db=v3_db)
        assert snap["v3_runtime"]["enabled"] is True
        assert snap["v3_runtime"]["max_simultaneous_risk_pct"] == 12.0
        assert len(snap["v3_runtime"]["recent_events"]) > 0
    finally:
        orch.close()
        adapter.close()
        qstore.close()


def test_m3_track_b_xauusd_orb_phase1_locked_phase2_unlocked_and_restart_dedup(
    tmp_path: Path,
) -> None:
    # 2026-12-10 EST: 09:30 NY = 14:30 UTC, 09:45 NY = 14:45 UTC, breakout bar ends 14:50 UTC
    box_start = datetime(2026, 12, 10, 14, 30, tzinfo=UTC)
    bo_end = box_start + timedelta(minutes=20)
    now_box = [bo_end + timedelta(seconds=1)]
    qstore = QuoteStore(tmp_path / "quotes.sqlite", clock=lambda: now_box[0])

    # Build 22 H1 bars (~3760) + 16 pre-09:30 M5 bars (range 4.0) + 3 ORB box bars + breakout bar
    ticks: list[tuple[datetime, Decimal, Decimal]] = []
    h1_start = box_start - timedelta(hours=23)
    for h in range(21):
        ht = h1_start + timedelta(hours=h)
        ticks.append((ht + timedelta(minutes=10), Decimal("3759.85"), Decimal("3760.15")))
    for i in range(16):
        bt = box_start - timedelta(minutes=5 * (16 - i))
        ticks.append((bt + timedelta(seconds=10), Decimal("3767.85"), Decimal("3768.15")))
        ticks.append((bt + timedelta(minutes=2), Decimal("3770.85"), Decimal("3771.15")))
        ticks.append((bt + timedelta(minutes=4), Decimal("3766.85"), Decimal("3767.15")))
    for i in range(3):
        bt = box_start + timedelta(minutes=5 * i)
        ticks.append((bt + timedelta(seconds=10), Decimal("3767.85"), Decimal("3768.15")))
        ticks.append((bt + timedelta(minutes=2), Decimal("3773.85"), Decimal("3774.15")))
        ticks.append((bt + timedelta(minutes=4), Decimal("3771.85"), Decimal("3772.15")))
    # Breakout M5 bar [14:45, 14:50) closes at 3777.00 > box_high (3774.00) & > H1 EMA20 (~3761)
    ticks.append((box_start + timedelta(minutes=16), Decimal("3772.85"), Decimal("3773.15")))
    ticks.append((box_start + timedelta(minutes=19), Decimal("3776.85"), Decimal("3777.15")))
    ticks.append((bo_end + timedelta(seconds=1), Decimal("3776.85"), Decimal("3777.15")))
    _seed_symbol_ticks(
        qstore,
        symbol="XAUUSD",
        digits=2,
        pip_size="0.1",
        start_ts=h1_start - timedelta(minutes=1),
        ticks=ticks,
    )

    v3_db = tmp_path / "v3-orb.sqlite"
    orch = MultiAssetV3Orchestrator(
        state_db_path=v3_db,
        quote_store=qstore,
        clock=lambda: now_box[0],
    )
    try:
        # Phase 1 ($168.70 < $220): XAUUSD Track B MUST stay locked!
        p1 = PortfolioSnapshot(
            snapshot_id="s-p1", as_of=now_box[0], base_currency="USD", equity=Decimal("168.70")
        )
        res_p1 = orch.step_watchlines_and_orb(
            portfolio=p1, free_margin_usd=Decimal("168.70"), now=now_box[0]
        )
        assert res_p1["triggered_legs"] == ()

        # Phase 2 ($235.00 >= $220): XAUUSD Track B unlocks and fires 1.0 oz!
        p2 = PortfolioSnapshot(
            snapshot_id="s-p2", as_of=now_box[0], base_currency="USD", equity=Decimal("235.00")
        )
        res_p2 = orch.step_watchlines_and_orb(
            portfolio=p2, free_margin_usd=Decimal("235.00"), now=now_box[0]
        )
        assert len(res_p2["triggered_legs"]) == 1
    finally:
        orch.close()

    # Restart orchestrator against same SQLite DB -> same NY date MUST NOT double-fire!
    orch_restarted = MultiAssetV3Orchestrator(
        state_db_path=v3_db,
        quote_store=qstore,
        clock=lambda: now_box[0],
    )
    try:
        p2 = PortfolioSnapshot(
            snapshot_id="s-p2-r", as_of=now_box[0], base_currency="USD", equity=Decimal("235.00")
        )
        res_dup = orch_restarted.step_watchlines_and_orb(
            portfolio=p2, free_margin_usd=Decimal("235.00"), now=now_box[0]
        )
        assert res_dup["triggered_legs"] == ()
    finally:
        orch_restarted.close()
        qstore.close()


def test_runtime_state_store_migrates_legacy_retryable_review_dedup_key(tmp_path: Path) -> None:
    import sqlite3

    from eventlens.contracts import ReviewContext
    from eventlens.runtime import SQLiteRuntimeStore

    db_path = tmp_path / "shadow.sqlite"
    store = SQLiteRuntimeStore(db_path)
    t0 = datetime(2026, 11, 27, 14, 8, tzinfo=UTC)
    dkey = "thesis-legacy:r7:review_at:2026-11-13T15:01:24+00:00"
    ctx = ReviewContext(
        review_id="rev-legacy-1",
        trigger_kind="scheduled_review_at",
        trigger_detail="scheduled review_at reached",
        triggered_at=t0,
        thesis_id="thesis-legacy",
        thesis_revision=7,
        origin_event_id="ev-1",
        origin_source="fed",
        origin_source_timestamp=t0,
        origin_received_timestamp=t0,
        origin_event_age_seconds=1.0,
        condition_evaluations=(),
    )
    store.record_review_started(
        review_id="rev-legacy-1",
        dedup_key=dkey,
        review_context=ctx,
        market_snapshot_id="m-1",
        market_mid=Decimal("1.0850"),
        now=t0,
    )
    # Simulate legacy DB state where state='awaiting_market_quote' had NO ':failed:' dedup suffix
    with store._lock, store.db:
        store.db.execute(
            "UPDATE runtime_reviews SET state='awaiting_market_quote' WHERE review_id='rev-legacy-1'"
        )
    store.close()

    # Re-opening migrates legacy row automatically so re-triggering never throws UNIQUE constraint failed
    reopened = SQLiteRuntimeStore(db_path)
    try:
        assert reopened.has_review_dedup_key(dkey) is False
        reopened.record_review_started(
            review_id="rev-retry-2",
            dedup_key=dkey,
            review_context=ctx.model_copy(update={"review_id": "rev-retry-2"}),
            market_snapshot_id="m-2",
            market_mid=Decimal("1.0860"),
            now=t0 + timedelta(minutes=5),
        )
        assert reopened.has_review_dedup_key(dkey) is True
    finally:
        reopened.close()

    con = sqlite3.connect(db_path)
    keys = [r[0] for r in con.execute("SELECT dedup_key FROM runtime_reviews ORDER BY rowid")]
    con.close()
    assert keys == [f"{dkey}:failed:rev-legacy-1", dkey]


def test_storage_retention_pruning_observer_and_quotes(tmp_path: Path) -> None:
    import gzip
    import sqlite3

    from eventlens.observer import ObserverStore
    from eventlens.sources.ctrader_demo import BridgeStop

    now = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)

    # 1. ObserverStore.prune_old_payloads preserves sightings + FKs while stubbing >48h payloads
    obs_path = tmp_path / "observer.sqlite"
    obs = ObserverStore(obs_path, clock=lambda: now)
    try:
        old_body = gzip.compress(b"X" * 4096)
        recent_body = gzip.compress(b"Y" * 4096)
        orphan_body = gzip.compress(b"Z" * 4096)
        t_20d = (now - timedelta(days=20)).isoformat()
        t_5d = (now - timedelta(days=5)).isoformat()
        t_1h = (now - timedelta(hours=1)).isoformat()
        with obs._lock, obs.db:
            obs.db.executemany(
                "INSERT INTO observer_payloads VALUES (?, ?)",
                [
                    ("h_old_empty", old_body),
                    ("h_old_sighted", old_body),
                    ("h_recent", recent_body),
                    ("h_orphan", orphan_body),
                ],
            )
            obs.db.executemany(
                "INSERT INTO observer_polls VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        "p_old_empty",
                        "il",
                        "main",
                        "news",
                        "live_poll",
                        t_20d,
                        t_20d,
                        t_20d,
                        t_20d,
                        "h_old_empty",
                        "{}",
                        "{}",
                    ),
                    (
                        "p_old_sighted",
                        "il",
                        "main",
                        "news",
                        "live_poll",
                        t_5d,
                        t_5d,
                        t_5d,
                        t_5d,
                        "h_old_sighted",
                        "{}",
                        "{}",
                    ),
                    (
                        "p_recent",
                        "il",
                        "main",
                        "news",
                        "live_poll",
                        t_1h,
                        t_1h,
                        t_1h,
                        t_1h,
                        "h_recent",
                        "{}",
                        "{}",
                    ),
                ],
            )
            obs.db.execute(
                "INSERT INTO observer_sightings VALUES ('p_old_sighted', 'src-1', 1, 'new')"
            )

        res = obs.prune_old_payloads(
            payload_retention_hours=48.0, empty_poll_retention_days=14.0, now=now
        )
        assert res["deleted_empty_polls"] == 1
        assert res["deleted_orphan_payloads"] == 2  # h_orphan + h_old_empty
        assert res["stubbed_payloads"] == 1  # h_old_sighted stubbed to 20B
    finally:
        obs.close()

    con = sqlite3.connect(obs_path)
    con.execute("PRAGMA foreign_keys=ON")
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    assert con.execute("SELECT COUNT(*) FROM observer_sightings").fetchone()[0] == 1
    sizes = dict(con.execute("SELECT sha256, length(body_gzip) FROM observer_payloads").fetchall())
    con.close()
    assert sizes["h_old_sighted"] == len(gzip.compress(b""))
    assert sizes["h_recent"] == len(recent_body)

    # 2. QuoteStore.prune_old_observations prunes >30d ticks + stopped empty sessions, keeps recent
    q_path = tmp_path / "quotes.sqlite"
    qs = QuoteStore(q_path, clock=lambda: now)
    try:
        old_ts = now - timedelta(days=35)
        _seed_symbol_ticks(
            qs,
            symbol="EURUSD",
            digits=5,
            pip_size="0.0001",
            start_ts=old_ts,
            ticks=[(old_ts + timedelta(seconds=5), Decimal("1.0800"), Decimal("1.0801"))],
        )
        old_sid = str(qs.db.execute("SELECT session_id FROM quote_sessions").fetchone()[0])
        qs.stop(
            BridgeStop(
                version=1,
                kind="stop",
                session_id=old_sid,
                stopped_at=old_ts + timedelta(minutes=1),
                quotes=1,
            ),
            received=old_ts + timedelta(minutes=1),
        )
        recent_ts = now - timedelta(hours=2)
        _seed_symbol_ticks(
            qs,
            symbol="NAS100",
            digits=2,
            pip_size="1.0",
            start_ts=recent_ts,
            ticks=[(recent_ts + timedelta(seconds=5), Decimal("26300.0"), Decimal("26301.0"))],
        )

        qres = qs.prune_old_observations(retention_days=30.0, now=now)
        assert qres["deleted_observations"] == 1
        assert qres["deleted_sessions"] == 1
        assert qs.latest(cutoff=now, symbol="EURUSD") is None
        assert qs.latest(cutoff=now, symbol="NAS100") is not None
    finally:
        qs.close()


def test_dashboard_snapshot_attaches_per_trade_klines_and_mfe_mae(tmp_path: Path) -> None:
    from eventlens.trading.execution import SQLiteShadowLedger

    t_open = datetime(2026, 12, 15, 13, 30, tzinfo=UTC)
    t_close = datetime(2026, 12, 15, 14, 30, tzinfo=UTC)
    q_path = tmp_path / "quotes.sqlite"
    qs = QuoteStore(q_path, clock=lambda: t_close + timedelta(minutes=30))
    ticks: list[tuple[datetime, Decimal, Decimal]] = []
    # Seed 150 minutes of M1/M5 ticks around the trade with clear MFE (+20p) and MAE (-5p)
    for m in range(-40, 80, 2):
        ts = t_open + timedelta(minutes=m)
        if m == 20:
            mid = Decimal("1.07280")  # -5p MAE
        elif m == 40:
            mid = Decimal("1.07530")  # +20p MFE
        elif m >= 60:
            mid = Decimal("1.07504")  # +17.4p exit
        else:
            mid = Decimal("1.07330")
        ticks.append((ts, mid - Decimal("0.00004"), mid + Decimal("0.00004")))
    _seed_symbol_ticks(
        qs,
        symbol="EURUSD",
        digits=5,
        pip_size="0.0001",
        start_ts=t_open - timedelta(minutes=45),
        ticks=ticks,
    )
    qs.close()

    bridge_dir = tmp_path / "bridge"
    adapter = CTraderCliDemoBrokerAdapter(
        state_db_path=tmp_path / "cli-demo-broker.sqlite",
        bridge_dir=bridge_dir,
        allow_orders=False,
        clock=lambda: t_close,
    )
    with adapter._lock, adapter.db:
        adapter.db.execute(
            """INSERT INTO demo_broker_events (bridge_session_id, event_seq, kind, raw_json, received_at)
            VALUES ('s-1', 1, 'reconcile_snapshot', ?, ?)""",
            (
                json.dumps(
                    {
                        "kind": "reconcile_snapshot",
                        "equity_usd": "173.42",
                        "balance_usd": "173.42",
                        "is_live": False,
                    }
                ),
                t_close.isoformat(),
            ),
        )
        adapter.db.execute(
            """INSERT INTO demo_broker_positions (
                broker_position_id, client_intent_id, symbol, side,
                initial_volume_units, volume_units, priced_closed_units, unpriced_closed_units,
                entry_price, stop_loss, take_profit, sl_confirmed, tp_confirmed,
                label, status, opened_at, closed_at, close_price, realized_net_pnl_usd, commission_usd, swap_usd
            ) VALUES (
                275075862, 'cid-1', 'EURUSD', 'buy',
                2000, 0, 2000, 0,
                '1.07330', '1.07190', '1.07570', 1, 1,
                'el:cid-1', 'closed', ?, ?, '1.07504', '3.36', '-0.12', '0.00'
            )""",
            (t_open.isoformat(), t_close.isoformat()),
        )
    adapter.close()

    shd_path = tmp_path / "shadow.sqlite"
    shd = SQLiteShadowLedger(shd_path, initial_cash_usd=Decimal("173.42"))
    shd.close()

    snap = build_dashboard_snapshot(
        shadow_db=shd_path,
        quotes_db=q_path,
        cli_demo_db=tmp_path / "cli-demo-broker.sqlite",
    )
    assert len(snap["trades"]) == 1
    tr = snap["trades"][0]
    assert tr["instrument"] == "EUR/USD"
    assert tr["net_pnl_usd"] == 3.36
    assert tr["mfe_pips"] == 20.0
    assert tr["mae_pips"] == -5.0
    assert tr["kline"] is not None
    assert len(tr["kline"]["m5"]) >= 15
    assert len(tr["kline"]["m1"]) >= 30
    assert "EURUSD" in snap["quotes_latest"]
