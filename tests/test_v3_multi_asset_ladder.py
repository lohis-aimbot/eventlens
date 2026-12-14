"""Tests for Blueprint v3 Milestone M1 + M2:
- M1: late_ny FOMC whitelist in risk.py & runtime.py + Qullamaggie exit/pyramid state machine
- M2: InstrumentSpec, causal M5/M15/H1 bars & ATR/EMA, Margin-Clamp sizing, 3-Phase Capital Ladder,
      Track B XAU/USD NY 15m-ORB, Track A multi-asset macro router, multi-symbol DemoQuoteCollector,
      and EventLensCliBridge.cs multi-symbol safety invariants.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from eventlens.contracts import (
    AgentContext,
    AgentDecision,
    Event,
    MarketSnapshot,
    PortfolioSnapshot,
    Quote,
    TargetPortfolio,
    TargetPosition,
    Thesis,
    canonicalize_instrument,
    get_instrument_spec,
    to_broker_symbol,
)
from eventlens.dashboard import build_dashboard_snapshot
from eventlens.evolution import StrategyProfile, _check_v5_candidate_risk_pass
from eventlens.quotes import (
    BridgeQuote,
    BridgeStart,
    CausalBar,
    QuoteStore,
    build_causal_bars,
    build_multi_symbol_market_snapshot,
    compute_ema,
    compute_wilder_atr,
    last_completed_h1_ema,
)
from eventlens.research_lab import is_non_tradable_noise_headline, is_tradable_qualified_setup
from eventlens.runtime import IntradayEventRuntime, SQLiteRuntimeStore
from eventlens.sources.ctrader_demo import DemoQuoteCollector, DirectoryTail
from eventlens.sqlite_memory import SQLiteThesisMemory
from eventlens.trading.ctrader_cli_broker import DemoOrderIntent
from eventlens.trading.execution import ProtectiveExitPolicy, SQLiteShadowLedger
from eventlens.trading.macro_router import MacroAssetTape, route_macro_catalyst
from eventlens.trading.portfolio import quantize_instrument_volume
from eventlens.trading.qullamaggie import (
    QullamaggieExitPolicy,
    QullamaggiePositionState,
    compute_dynamic_initial_stop,
    evaluate_qullamaggie_step,
)
from eventlens.trading.risk import (
    CapitalLadderPolicy,
    DeterministicHardRiskEngine,
    PortfolioHardRiskEngine,
    RiskPolicy,
    is_fomc_or_fed_policy_event,
)
from eventlens.trading.structural_orb import NY15mOrbEngine, OrbPolicy


def _make_quote(
    instrument: str,
    bid: str,
    ask: str,
    ts: datetime,
) -> Quote:
    return Quote(
        instrument=instrument,
        source_at=ts,
        bridge_at=ts,
        received_at=ts,
        available_at=ts,
        source_provider="ctrader_algo",
        basis="live_poll",
        bid=Decimal(bid),
        ask=Decimal(ask),
        commission=Decimal("3.0"),
        commission_type="UsdPerMillionUsdVolume",
    )


def _make_decision(
    *,
    ts: datetime,
    event_id: str,
    snapshot_id: str,
    weight: Decimal = Decimal("-0.15"),
    thesis_ids: tuple[str, ...] = (),
) -> AgentDecision:
    return AgentDecision(
        decision_id=f"dec-{uuid4()}",
        event_id=event_id,
        based_on_memory_version=0,
        based_on_snapshot_id=snapshot_id,
        provider="gemini",
        model_version="gemini-4-hydrogen",
        prompt_version="single-pass-agent-v5.0",
        started_at=ts,
        completed_at=ts,
        valid_until=ts + timedelta(seconds=60),
        portfolio_action="SET_TARGET",
        target=TargetPortfolio(
            target_id=f"tgt-{uuid4()}",
            based_on_snapshot_id=snapshot_id,
            positions=(
                TargetPosition(
                    instrument="EUR/USD",
                    weight=weight,
                    thesis_ids=thesis_ids,
                ),
            ),
            rationale="FOMC hawkish surprise",
        ),
        rationale="FOMC hawkish surprise",
    )


class _StubFilter:
    async def evaluate(self, event: Event):
        from eventlens.contracts import FilterResult

        return FilterResult(
            event_id=event.event_id,
            outcome="accept",
            reason="accepted",
            checked_at=event.received_timestamp,
            filter_version="test-v1",
        )


class _CountingHoldAgent:
    def __init__(self) -> None:
        self.calls = 0

    async def decide(self, context: AgentContext) -> AgentDecision:
        self.calls += 1
        return AgentDecision(
            decision_id=f"dec-{self.calls}",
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
            rationale="Observed FOMC release",
        )


# ---------------------------------------------------------------------------
# 1. Milestone M1: FOMC late_ny whitelist (risk.py + runtime.py)
# ---------------------------------------------------------------------------


def test_fomc_detector_accepts_live_fed_release_and_rejects_previews() -> None:
    # Exact event structure captured live on Wed 2026-12-09 19:00:20 UTC
    fomc_bundle = Event(
        event_id="bundle:fed:0a590f4d5129c158",
        source="fed_news",
        source_type="macro",
        source_reference="https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm",
        source_timestamp=datetime(2026, 12, 9, 19, 0, 15, tzinfo=UTC),
        received_timestamp=datetime(2026, 12, 9, 19, 0, 20, tzinfo=UTC),
        raw_text="Federal Reserve issues FOMC statement: target range held steady at 3.50-3.75%.",
    )
    wire_decision = Event(
        event_id="investinglive:fomc-rate-decision-1",
        source="investinglive_news",
        source_type="news",
        source_reference="https://investinglive.com/fomc-decision",
        source_timestamp=datetime(2026, 12, 9, 19, 0, 25, tzinfo=UTC),
        received_timestamp=datetime(2026, 12, 9, 19, 0, 30, tzinfo=UTC),
        raw_text="FOMC rate decision: Fed holds rates unchanged, hawkish dot plot signals fewer cuts.",
    )
    fomc_preview = Event(
        event_id="investinglive:fomc-preview-1",
        source="investinglive_news",
        source_type="news",
        source_reference="https://investinglive.com/fomc-preview",
        source_timestamp=datetime(2026, 12, 9, 18, 0, 0, tzinfo=UTC),
        received_timestamp=datetime(2026, 12, 9, 18, 0, 5, tzinfo=UTC),
        raw_text="FOMC Preview: Forget the rate hike, this is what the market will focus on.",
    )
    generic_news = Event(
        event_id="investinglive:stocks-wrap",
        source="investinglive_news",
        source_type="news",
        source_reference="https://investinglive.com/stocks",
        source_timestamp=datetime(2026, 12, 9, 18, 30, 0, tzinfo=UTC),
        received_timestamp=datetime(2026, 12, 9, 18, 30, 5, tzinfo=UTC),
        raw_text="US stocks drift lower in afternoon trade as tech jitters linger.",
    )
    assert is_fomc_or_fed_policy_event(fomc_bundle) is True
    assert is_fomc_or_fed_policy_event(wire_decision) is True
    assert is_fomc_or_fed_policy_event(fomc_preview) is False
    assert is_fomc_or_fed_policy_event(generic_news) is False


def test_late_ny_fomc_passes_risk_and_runtime_while_generic_remains_blocked(
    tmp_path: Path,
) -> None:
    # 2026-12-09 19:00:20 UTC == 14:00:20 America/New_York (late_ny, 55m before 14:55 NY cutoff)
    fomc_ts = datetime(2026, 12, 9, 19, 0, 20, tzinfo=UTC)
    policy = RiskPolicy.pepperstone_razor_200_guarded()
    engine = DeterministicHardRiskEngine(policy=policy, clock=lambda: fomc_ts)

    fomc_ev = Event(
        event_id="bundle:fed:0a590f4d5129c158",
        source="fed_news",
        source_type="macro",
        source_reference="monetary20261209a.htm",
        source_timestamp=fomc_ts - timedelta(seconds=3),
        received_timestamp=fomc_ts,
        raw_text="Federal Reserve issues FOMC statement: Committee maintains target range.",
    )
    generic_ev = Event(
        event_id="investinglive:stocks-1",
        source="investinglive_news",
        source_type="news",
        source_reference="stocks-1",
        source_timestamp=fomc_ts - timedelta(seconds=3),
        received_timestamp=fomc_ts,
        raw_text="US stocks drift sideways in quiet afternoon trade.",
    )

    port = PortfolioSnapshot(
        snapshot_id="snap-1",
        as_of=fomc_ts,
        base_currency="USD",
        equity=Decimal("168.70"),
    )
    mkt = MarketSnapshot(
        snapshot_id="mkt-1",
        as_of=fomc_ts,
        quotes=(_make_quote("EUR/USD", "1.08400", "1.08405", fomc_ts),),
    )

    res_fomc = asyncio.run(
        engine.assess(
            _make_decision(ts=fomc_ts, event_id=fomc_ev.event_id, snapshot_id="snap-1"),
            port,
            mkt,
            event=fomc_ev,
        )
    )
    assert res_fomc.outcome == "approve", res_fomc.reasons

    res_generic = asyncio.run(
        engine.assess(
            _make_decision(ts=fomc_ts, event_id=generic_ev.event_id, snapshot_id="snap-1"),
            port,
            mkt,
            event=generic_ev,
        )
    )
    assert res_generic.outcome == "reject"
    assert "entry_blocked_outside_allowed_session:late_ny" in res_generic.reasons

    # Pullback internal_review linked to an active FOMC thesis also passes during late_ny
    fomc_thesis = Thesis(
        thesis_id="th-fomc-1",
        revision=1,
        status="active",
        narrative="Hawkish FOMC statement supports USD",
        instruments=("EUR/USD",),
        supporting_event_ids=("bundle:fed:0a590f4d5129c158",),
        invalidation_conditions=("EUR/USD >= 1.08600",),
        confidence=0.8,
        created_at=fomc_ts - timedelta(minutes=10),
        updated_at=fomc_ts - timedelta(minutes=10),
        review_at=fomc_ts + timedelta(hours=2),
    )
    review_ev = Event(
        event_id="review:th-fomc-1",
        source="internal_review",
        source_type="internal_review",
        source_reference="review:th-fomc-1",
        source_timestamp=fomc_ts,
        received_timestamp=fomc_ts,
        raw_text="Pullback condition hit at 1.08450",
    )
    res_rev = asyncio.run(
        engine.assess(
            _make_decision(
                ts=fomc_ts,
                event_id=review_ev.event_id,
                snapshot_id="snap-1",
                thesis_ids=("th-fomc-1",),
            ),
            port,
            mkt,
            prior_theses=(fomc_thesis,),
            event=review_ev,
        )
    )
    assert res_rev.outcome == "approve", res_rev.reasons

    # Pre-close cutoff (15:00 NY == 20:00 UTC EST) STILL blocks even FOMC
    post_cutoff_ts = datetime(2026, 12, 9, 20, 0, 0, tzinfo=UTC)
    late_engine = DeterministicHardRiskEngine(policy=policy, clock=lambda: post_cutoff_ts)
    late_port = port.model_copy(update={"as_of": post_cutoff_ts})
    late_mkt = MarketSnapshot(
        snapshot_id="mkt-2",
        as_of=post_cutoff_ts,
        quotes=(_make_quote("EUR/USD", "1.08400", "1.08405", post_cutoff_ts),),
    )
    res_post = asyncio.run(
        late_engine.assess(
            _make_decision(ts=post_cutoff_ts, event_id=fomc_ev.event_id, snapshot_id="snap-1"),
            late_port,
            late_mkt,
            event=fomc_ev,
        )
    )
    assert res_post.outcome == "reject"
    assert "pre_close_entry_cutoff_active" in res_post.reasons

    # End-to-end runtime.py pre-LLM check: FOMC reaches LLM while generic is filtered_out
    ledger = SQLiteShadowLedger(
        tmp_path / "shd.sqlite",
        initial_cash_usd=Decimal("168.70"),
        risk_policy=policy,
        exit_policy=ProtectiveExitPolicy.pepperstone_razor_200(),
        clock=lambda: fomc_ts,
    )
    mem = SQLiteThesisMemory(tmp_path / "mem.sqlite", clock=lambda: fomc_ts, allow_targets=True)
    store = SQLiteRuntimeStore(tmp_path / "shd.sqlite")
    agent = _CountingHoldAgent()
    rt = IntradayEventRuntime(
        event_filter=_StubFilter(),
        memory=mem,
        portfolio_state=ledger,
        agent=agent,
        risk_engine=engine,
        shadow_executor=ledger,
        market_provider=lambda _ts: mkt,
        state_store=store,
        clock=lambda: fomc_ts,
    )
    try:
        out_generic = asyncio.run(rt.run_cycle(generic_ev))
        assert out_generic.status == "filtered_out"
        assert out_generic.reason == "outside_allowed_entry_session:late_ny"
        assert agent.calls == 0

        out_fomc = asyncio.run(rt.run_cycle(fomc_ev))
        assert out_fomc.status == "no_target"
        assert agent.calls == 1
    finally:
        store.close()
        ledger.close()


# ---------------------------------------------------------------------------
# 2. Milestone M1b: Qullamaggie exit & pyramid state machine
# ---------------------------------------------------------------------------


def test_qullamaggie_split_10e_and_pyramid_20e_state_machines() -> None:
    t0 = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    eur_pol = QullamaggieExitPolicy.eurusd_split_10e()
    sl_px, risk_dist = compute_dynamic_initial_stop(
        side="sell",
        entry_price=Decimal("1.08500"),
        pre_atr14=Decimal("0.00040"),  # 1.5x = 6p -> clamped up to 8p floor
        round_trip_cost_price=Decimal("0.00007"),
        policy=eur_pol,
    )
    assert risk_dist == Decimal("0.0008")
    assert sl_px == Decimal("1.08580")

    st = QullamaggiePositionState(
        instrument="EUR/USD",
        side="sell",
        entry_price=Decimal("1.08500"),
        initial_stop_price=sl_px,
        active_stop_price=sl_px,
        initial_risk_distance=risk_dist,
        open_quantity=Decimal("2000"),
        volume_step=Decimal("1000"),
        opened_at=t0,
    )
    # Hits +1.0R at 1.08420 -> partial 50% (1000) close + BE stop armed
    d1 = evaluate_qullamaggie_step(
        st,
        now=t0 + timedelta(minutes=10),
        mark_price=Decimal("1.08420"),
        round_trip_cost_price=Decimal("0.00007"),
        policy=eur_pol,
    )
    assert d1.action == "partial_close_and_be"
    assert d1.close_quantity == Decimal("1000")
    assert d1.next_state.be_armed is True
    assert d1.next_state.open_quantity == Decimal("1000")
    assert d1.next_state.active_stop_price < Decimal("1.08500")

    # Completed M15 bar closes above EMA10 -> exits remainder
    d2 = evaluate_qullamaggie_step(
        d1.next_state,
        now=t0 + timedelta(minutes=30),
        mark_price=Decimal("1.08440"),
        round_trip_cost_price=Decimal("0.00007"),
        policy=eur_pol,
        completed_m15_close=Decimal("1.08445"),
        completed_m15_ema=Decimal("1.08430"),
        completed_m15_bar_end=t0 + timedelta(minutes=30),
    )
    assert d2.action == "close_m15_ema_trail"
    assert d2.close_quantity == Decimal("1000")

    # Phase 2 Free-Roll Pyramid: 2 oz XAU/USD adds 1 oz at +1R; 1 oz cannot pyramid
    pyr_pol = QullamaggieExitPolicy.phase2_full_20e_pyr()
    xau_2oz = QullamaggiePositionState(
        instrument="XAU/USD",
        side="buy",
        entry_price=Decimal("3800.00"),
        initial_stop_price=Decimal("3790.00"),
        active_stop_price=Decimal("3790.00"),
        initial_risk_distance=Decimal("10.00"),
        open_quantity=Decimal("2.0"),
        volume_step=Decimal("1.0"),
        opened_at=t0,
    )
    p_yes = evaluate_qullamaggie_step(
        xau_2oz,
        now=t0 + timedelta(minutes=15),
        mark_price=Decimal("3810.50"),
        round_trip_cost_price=Decimal("0.30"),
        policy=pyr_pol,
        current_atr14=Decimal("6.50"),
    )
    assert p_yes.action == "pyramid_add_and_be"
    assert p_yes.pyramid_add_quantity == Decimal("1.0")
    assert p_yes.next_state.open_quantity == Decimal("3.0")
    assert p_yes.next_state.be_armed is True

    xau_1oz = xau_2oz.model_copy(update={"open_quantity": Decimal("1.0")})
    p_no = evaluate_qullamaggie_step(
        xau_1oz,
        now=t0 + timedelta(minutes=15),
        mark_price=Decimal("3810.50"),
        round_trip_cost_price=Decimal("0.30"),
        policy=pyr_pol,
    )
    assert p_no.action == "move_stop_to_be"
    assert p_no.pyramid_add_quantity is None

    # NY 16:50 daily flatten overrides hold (2026-12-10 21:51 UTC == 16:51 EST)
    flat_dec = evaluate_qullamaggie_step(
        xau_1oz,
        now=datetime(2026, 12, 10, 21, 51, tzinfo=UTC),
        mark_price=Decimal("3802.00"),
        round_trip_cost_price=Decimal("0.30"),
        policy=pyr_pol,
    )
    assert flat_dec.action == "close_daily_flatten"


# ---------------------------------------------------------------------------
# 3. Milestone M2a: InstrumentSpec & Causal Multi-Symbol Bars / ATR / EMA
# ---------------------------------------------------------------------------


def test_instrument_specs_and_strictly_causal_bars() -> None:
    assert canonicalize_instrument("XAUUSD") == "XAU/USD"
    assert canonicalize_instrument("usdjpy") == "USD/JPY"
    assert to_broker_symbol("EUR/USD") == "EURUSD"
    assert get_instrument_spec("NAS100") is not None
    assert get_instrument_spec("NAS100").volume_step == Decimal("0.1")  # type: ignore[union-attr]

    base = datetime(2026, 12, 10, 13, 0, tzinfo=UTC)
    # 20 complete 5-min bars (13:00..14:40) + 1 IN-PROGRESS bar at 14:42 (ends 14:45 > cutoff 14:43)
    samples: list[tuple[datetime, Decimal]] = []
    for i in range(20):
        t_bar = base + timedelta(minutes=5 * i)
        px = Decimal("3800") + Decimal(i)
        samples.append((t_bar + timedelta(seconds=10), px))
        samples.append((t_bar + timedelta(minutes=4), px + Decimal("2")))
    # In-progress bar spike must NOT leak into completed bars at cutoff=14:43
    samples.append((base + timedelta(minutes=102), Decimal("3999")))

    cutoff = base + timedelta(minutes=103)
    bars = build_causal_bars(samples, cutoff=cutoff, timeframe_seconds=300, instrument="XAUUSD")
    assert len(bars) == 20
    assert all(b.bar_end <= cutoff for b in bars)
    assert max(b.high for b in bars) < Decimal("3900")

    atr = compute_wilder_atr(bars, period=14)
    ema10 = compute_ema([b.close for b in bars], period=10)
    assert atr is not None and atr > Decimal("0")
    assert ema10 is not None and Decimal("3800") < ema10 < Decimal("3830")


# ---------------------------------------------------------------------------
# 4. Milestone M2b: Margin-Clamp Sizing & 3-Phase Capital Ladder
# ---------------------------------------------------------------------------


def test_margin_clamp_unit_economics_and_capital_ladder_engine() -> None:
    # Hard prohibition on >5% per-trade risk (8%+ forbidden)
    with pytest.raises(ValidationError):
        CapitalLadderPolicy(phase1_risk_pct=Decimal("0.08"))

    ladder = CapitalLadderPolicy()
    assert ladder.evaluate_tier(Decimal("34.99")).phase == "halted"
    p1 = ladder.evaluate_tier(Decimal("168.70"))
    assert p1.phase == "phase1"
    assert p1.risk_per_trade_pct == Decimal("0.05")
    assert p1.xauusd_unlocked is False
    assert "NAS100" in p1.unlocked_instruments and "USD/JPY" in p1.unlocked_instruments

    p2 = ladder.evaluate_tier(Decimal("220.00"))
    assert p2.phase == "phase2"
    assert p2.xauusd_unlocked is True
    assert p2.pyramid_enabled is True

    p3 = ladder.evaluate_tier(Decimal("600.00"))
    assert p3.phase == "phase3"
    assert p3.risk_per_trade_pct == Decimal("0.04")

    p3_taper = ladder.evaluate_tier(Decimal("1500.00"))
    assert p3_taper.phase == "phase3_taper"
    assert p3_taper.risk_per_trade_pct == Decimal("0.025")

    # USD/JPY tight stop triggers Margin-Clamp smoothly instead of dropping trade
    usdjpy = get_instrument_spec("USD/JPY")
    assert usdjpy is not None
    # Equity $160, 5% risk = $8.00; tight 0.045 JPY SL at 150.0 -> ~22,000 units ($110 margin),
    # free_margin $100 * 70% = $70 -> clamps cleanly to 14,000 units ($70.00 margin)!
    clamped = quantize_instrument_volume(
        usdjpy,
        side="buy",
        equity_usd=Decimal("160.00"),
        free_margin_usd=Decimal("100.00"),
        entry_price=Decimal("150.000"),
        stop_loss_price=Decimal("149.955"),
        risk_pct=Decimal("0.05"),
        max_margin_utilization_pct=Decimal("0.70"),
    )
    assert clamped.margin_clamped is True
    assert clamped.quantity == Decimal("14000")
    assert clamped.margin_required_usd == Decimal("70.00")
    assert clamped.pyramid_eligible is True

    # PortfolioHardRiskEngine enforces Demo-only, Phase 1 XAU lock, Phase 2 XAU unlock, 12% cap
    ts_overlap = datetime(2026, 12, 10, 14, 50, tzinfo=UTC)  # 09:50 NY (overlap)
    risk_eng = PortfolioHardRiskEngine(policy=ladder, clock=lambda: ts_overlap)
    mkt = MarketSnapshot(
        snapshot_id="mkt-multi",
        as_of=ts_overlap,
        quotes=(
            _make_quote("NAS100", "26560.00", "26561.50", ts_overlap),
            _make_quote("XAU/USD", "3770.00", "3770.30", ts_overlap),
        ),
    )
    port_p1 = PortfolioSnapshot(
        snapshot_id="s-p1", as_of=ts_overlap, base_currency="USD", equity=Decimal("168.70")
    )

    # Live account hard-blocked
    live_rej = risk_eng.assess_entry(
        instrument="NAS100",
        side="buy",
        stop_loss_price=Decimal("26535.00"),
        portfolio=port_p1,
        market=mkt,
        free_margin_usd=Decimal("168.70"),
        is_live_account=True,
    )
    assert live_rej.outcome == "reject"
    assert "live_account_forbidden" in live_rej.reasons

    # XAU/USD locked in Phase 1 ($168.70 < $220)
    xau_p1 = risk_eng.assess_entry(
        instrument="XAU/USD",
        side="buy",
        stop_loss_price=Decimal("3760.00"),
        portfolio=port_p1,
        market=mkt,
        free_margin_usd=Decimal("168.70"),
        track="structural_orb",
    )
    assert xau_p1.outcome == "reject"
    assert "capital_ladder_instrument_locked:phase1:XAU/USD" in xau_p1.reasons

    # NAS100 approved in Phase 1 with discrete 0.1 steps
    nas_p1 = risk_eng.assess_entry(
        instrument="NAS100",
        side="buy",
        stop_loss_price=Decimal("26535.00"),
        portfolio=port_p1,
        market=mkt,
        free_margin_usd=Decimal("168.70"),
    )
    assert nas_p1.outcome == "approve", nas_p1.reasons
    assert nas_p1.approved_quantity is not None and nas_p1.approved_quantity >= Decimal("0.1")

    # XAU/USD unlocked in Phase 2 ($230 >= $220)
    port_p2 = PortfolioSnapshot(
        snapshot_id="s-p2", as_of=ts_overlap, base_currency="USD", equity=Decimal("230.00")
    )
    xau_p2 = risk_eng.assess_entry(
        instrument="XAU/USD",
        side="buy",
        stop_loss_price=Decimal("3760.00"),
        portfolio=port_p2,
        market=mkt,
        free_margin_usd=Decimal("230.00"),
        track="structural_orb",
    )
    assert xau_p2.outcome == "approve", xau_p2.reasons
    assert xau_p2.approved_quantity == Decimal("1.0")

    # Simultaneous 12% risk cap rejects when open_risk already at 12%
    cap_rej = risk_eng.assess_entry(
        instrument="NAS100",
        side="buy",
        stop_loss_price=Decimal("26535.00"),
        portfolio=port_p1,
        market=mkt,
        free_margin_usd=Decimal("168.70"),
        open_risk_usd=Decimal("21.00"),  # > 12% of $168.70 ($20.24)
    )
    assert cap_rej.outcome == "reject"
    assert "portfolio_simultaneous_risk_cap_exceeded" in cap_rej.reasons


# ---------------------------------------------------------------------------
# 5. Track B NY 15m-ORB Engine & Track A Multi-Asset Macro Router
# ---------------------------------------------------------------------------


def test_track_b_ny_15m_orb_and_track_a_macro_router() -> None:
    # 2026-12-10 is EST (UTC-5): 09:30 NY == 14:30 UTC, 09:45 NY == 14:45 UTC
    box_start = datetime(2026, 12, 10, 14, 30, tzinfo=UTC)
    m5_bars: list[CausalBar] = []
    # 16 pre-09:30 M5 bars with steady 4.0 range -> pre_atr14 = 4.0
    for i in range(16):
        s = box_start - timedelta(minutes=5 * (16 - i))
        m5_bars.append(
            CausalBar(
                instrument="XAU/USD",
                timeframe_seconds=300,
                bar_start=s,
                bar_end=s + timedelta(minutes=5),
                open=Decimal("3768.00"),
                high=Decimal("3771.00"),
                low=Decimal("3767.00"),
                close=Decimal("3770.00"),
                sample_count=5,
            )
        )
    # 3 ORB box bars (09:30-09:45 NY): range 3768..3774 = 6.0 (within [0.6, 14.0])
    for i in range(3):
        s = box_start + timedelta(minutes=5 * i)
        m5_bars.append(
            CausalBar(
                instrument="XAU/USD",
                timeframe_seconds=300,
                bar_start=s,
                bar_end=s + timedelta(minutes=5),
                open=Decimal("3770.00"),
                high=Decimal("3774.00") if i == 1 else Decimal("3773.00"),
                low=Decimal("3768.00") if i == 0 else Decimal("3769.00"),
                close=Decimal("3772.50"),
                sample_count=5,
            )
        )
    # 09:45-09:50 NY breakout bar closes at 3777.00 > box_high (3774.00)
    bo_start = box_start + timedelta(minutes=15)
    bo_end = bo_start + timedelta(minutes=5)
    m5_bars.append(
        CausalBar(
            instrument="XAU/USD",
            timeframe_seconds=300,
            bar_start=bo_start,
            bar_end=bo_end,
            open=Decimal("3773.00"),
            high=Decimal("3778.00"),
            low=Decimal("3772.00"),
            close=Decimal("3777.00"),
            sample_count=5,
        )
    )
    # 22 completed H1 bars below 3765 so last_completed H1 EMA(20) < 3777 -> bullish trend confirmed
    h1_bars = [
        CausalBar(
            instrument="XAU/USD",
            timeframe_seconds=3600,
            bar_start=datetime(2026, 12, 9, 14, 0, tzinfo=UTC) + timedelta(hours=i),
            bar_end=datetime(2026, 12, 9, 15, 0, tzinfo=UTC) + timedelta(hours=i),
            open=Decimal("3750.00"),
            high=Decimal("3765.00"),
            low=Decimal("3745.00"),
            close=Decimal("3760.00"),
            sample_count=10,
        )
        for i in range(22)
    ]
    assert last_completed_h1_ema(h1_bars, cutoff=bo_end, period=20) == Decimal("3760.00")

    orb = NY15mOrbEngine(OrbPolicy())
    # Before 09:45 NY box finishes -> None (no lookahead!)
    assert (
        orb.evaluate(m5_bars=m5_bars, h1_bars=h1_bars, as_of=box_start + timedelta(minutes=10))
        is None
    )

    sig = orb.evaluate(m5_bars=m5_bars, h1_bars=h1_bars, as_of=bo_end)
    assert sig is not None
    assert sig.side == "buy"
    assert sig.trigger_close == Decimal("3777.00")
    assert sig.stop_loss_price == Decimal("3771.00")  # 3777 - 1.5*4.0

    # One signal per NY day dedup
    assert (
        orb.evaluate(m5_bars=m5_bars, h1_bars=h1_bars, as_of=bo_end + timedelta(minutes=5)) is None
    )

    # Track A macro router: EUR/USD sell -> EUR/USD sell, USD/JPY buy, NAS100 tape-aligned
    ladder_p1 = CapitalLadderPolicy().evaluate_tier(Decimal("168.70"))
    bar_t0 = datetime(2026, 12, 10, 13, 30, tzinfo=UTC)
    bar_t1 = bar_t0 + timedelta(minutes=5)
    routed = route_macro_catalyst(
        eurusd_direction="sell",
        ladder=ladder_p1,
        tapes={
            "EUR/USD": MacroAssetTape(
                instrument="EUR/USD",
                pre_atr14=Decimal("0.00040"),
                shock_bar=CausalBar(
                    instrument="EUR/USD",
                    timeframe_seconds=300,
                    bar_start=bar_t0,
                    bar_end=bar_t1,
                    open=Decimal("1.08600"),
                    high=Decimal("1.08610"),
                    low=Decimal("1.08500"),
                    close=Decimal("1.08510"),
                    sample_count=5,
                ),
            ),
            "USD/JPY": MacroAssetTape(
                instrument="USD/JPY",
                pre_atr14=Decimal("0.050"),
                shock_bar=CausalBar(
                    instrument="USD/JPY",
                    timeframe_seconds=300,
                    bar_start=bar_t0,
                    bar_end=bar_t1,
                    open=Decimal("150.000"),
                    high=Decimal("150.100"),
                    low=Decimal("149.990"),
                    close=Decimal("150.090"),
                    sample_count=5,
                ),
            ),
            "NAS100": MacroAssetTape(
                instrument="NAS100",
                pre_atr14=Decimal("20.00"),
                shock_bar=CausalBar(
                    instrument="NAS100",
                    timeframe_seconds=300,
                    bar_start=bar_t0,
                    bar_end=bar_t1,
                    open=Decimal("26500.00"),
                    high=Decimal("26505.00"),
                    low=Decimal("26460.00"),
                    close=Decimal("26465.00"),
                    sample_count=5,
                ),
            ),
        },
    )
    by_sym = {c.instrument: c for c in routed}
    assert set(by_sym) == {"EUR/USD", "USD/JPY", "NAS100"}
    assert by_sym["EUR/USD"].side == "sell"
    assert by_sym["USD/JPY"].side == "buy"
    assert by_sym["NAS100"].side == "sell"
    assert by_sym["NAS100"].orb_breakout_price == Decimal("26460.00")


# ---------------------------------------------------------------------------
# 6. Multi-Symbol Bridge Ingestion, DemoOrderIntent, C# Safety & Dashboard
# ---------------------------------------------------------------------------


def test_multi_symbol_bridge_ingestion_and_cs_safety_invariants(tmp_path: Path) -> None:
    t0 = datetime(2026, 12, 10, 14, 0, tzinfo=UTC)
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    tail = DirectoryTail(bridge_dir, max_active_files=16)
    qstore = QuoteStore(tmp_path / "quotes.sqlite", clock=lambda: t0 + timedelta(seconds=2))
    collector = DemoQuoteCollector(
        qstore,
        watch_started_at=t0,
        allow_multiple_sessions=True,
        allowed_symbols=frozenset({"EURUSD", "NAS100", "USDJPY", "XAUUSD"}),
    )

    quotes_spec = [
        ("EURUSD", 5, "0.0001", "1.08400", "1.08406"),
        ("NAS100", 2, "1.0", "26560.00", "26561.50"),
        ("USDJPY", 3, "0.01", "150.100", "150.109"),
        ("XAUUSD", 2, "0.1", "3770.00", "3770.30"),
    ]
    try:
        for sym, digits, pip_sz, bid, ask in quotes_spec:
            sid = uuid4()
            st_msg = BridgeStart(
                version=1,
                kind="start",
                session_id=sid,
                account_mode="demo",
                running_mode="realtime",
                symbol=sym,  # type: ignore[arg-type]
                started_at=t0,
                sample_interval_ms=200,
                duration_seconds=3600,
                digits=digits,
                pip_size=Decimal(pip_sz),
                commission=Decimal("3.0"),
                commission_type="UsdPerMillionUsdVolume",
            )
            q_msg = BridgeQuote(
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
            f = bridge_dir / f"quotes-{sym}-{sid}.jsonl"
            f.write_text(
                st_msg.model_dump_json() + "\n" + q_msg.model_dump_json() + "\n",
                encoding="utf-8",
            )

        accepted = [
            collector.accept(raw, t0 + timedelta(seconds=1, milliseconds=200))
            for raw in tail.poll()
        ]
        assert accepted.count("start") == 4
        assert accepted.count("quote") == 4

        multi_snap = build_multi_symbol_market_snapshot(
            qstore,
            t0 + timedelta(seconds=2),
            instruments=("EUR/USD", "NAS100", "USD/JPY", "XAU/USD"),
        )
        assert {q.instrument for q in multi_snap.quotes} == {
            "EUR/USD",
            "NAS100",
            "USD/JPY",
            "XAU/USD",
        }
    finally:
        qstore.close()

    # DemoOrderIntent supports fractional NAS100 0.1 lots and XAUUSD 1.0 oz
    nas_intent = DemoOrderIntent(
        client_intent_id="intent-nas-1",
        intent_type="market_order",
        symbol="NAS100",
        created_at=t0,
        expires_at=t0 + timedelta(seconds=30),
        side="buy",
        volume_units=0.1,
    )
    assert nas_intent.symbol == "NAS100"
    assert nas_intent.volume_units == 0.1

    # Static safety invariants on multi-symbol EventLensCliBridge.cs
    cs_src = Path("ctrader/EventLensCliBridge/EventLensCliBridge.cs").read_text(encoding="utf-8")
    assert "Account.IsLive" in cs_src
    assert '"EURUSD", "NAS100", "USDJPY", "XAUUSD"' in cs_src
    assert "public string SymbolsCsv" in cs_src
    assert "NormalizeVolumeInUnits" in cs_src
    assert "Environment.Exit(75);" in cs_src

    # Dashboard snapshot exposes allow_late_ny_fomc_events + live capital_ladder telemetry
    shd = SQLiteShadowLedger(tmp_path / "dash.sqlite", initial_cash_usd=Decimal("168.70"))
    shd.close()
    snap = build_dashboard_snapshot(shadow_db=tmp_path / "dash.sqlite")
    assert snap["model_config"]["risk_profile"]["allow_late_ny_fomc_events"] is True
    assert snap["capital_ladder"]["phase"] == "phase1"
    assert snap["capital_ladder"]["xauusd_unlocked"] is False
    assert snap["capital_ladder"]["distance_to_phase2_usd"] == pytest.approx(51.3, abs=0.01)


def test_evolution_noise_headline_exclusion_and_arena_fomc_late_ny() -> None:
    # Exact Dec 7-10 noise wraps that previously caused false anti-turtle rollback v5.1 -> v5.0
    noise_headlines = [
        "US stocks set for a rough open as Nscale pauses data center",
        "Crude oil remains rangebound as Trump renews threats against Iran, while growth concerns increase",
        "EUR/USD rallies ahead of the Fed decision. Is it too late for prop traders to buy?",
        "Gold moves higher despite rising yields. Can buyers clear $3,700?",
        "investingLive European session wrap: Post-Fed relief fades as markets brace for US inflation test",
    ]
    real_catalysts = [
        "US November core CPI +0.2% vs +0.2% expected",
        "ECB's Lane: I believe it would be wise to raise interest rates at the next meeting",
        "Federal Reserve issues FOMC statement: target range held steady",
    ]
    good_eval = {"available": True, "r_net": 1.2, "mfe_pips": 22.0}
    for hl in noise_headlines:
        assert is_non_tradable_noise_headline(hl) is True, hl
        qual, tier = is_tradable_qualified_setup(
            "overlap",
            good_eval,
            None,
            immediate_move_60m_pips=14.0,
            immediate_move_15m_pips=6.0,
            headline=hl,
        )
        assert (qual, tier) == (False, None)

    for hl in real_catalysts:
        assert is_non_tradable_noise_headline(hl) is False, hl

    # late_ny FOMC release qualifies in both research_lab and evolution arena risk check
    qual_fomc, _ = is_tradable_qualified_setup(
        "late_ny",
        good_eval,
        None,
        immediate_move_60m_pips=18.0,
        immediate_move_15m_pips=8.0,
        headline="Federal Reserve issues FOMC statement: target range unchanged",
    )
    assert qual_fomc is True

    from eventlens.contracts import MemorySnapshot, PriceTrajectorySummary

    fomc_ts = datetime(2026, 12, 9, 19, 0, 20, tzinfo=UTC)
    prof = StrategyProfile.baseline_v5(fomc_ts)
    traj = PriceTrajectorySummary(
        instrument="EUR/USD",
        as_of=fomc_ts,
        current_mid=Decimal("1.08400"),
        change_1m_pips=Decimal("-1.0"),
        change_5m_pips=Decimal("-2.0"),
        change_15m_pips=Decimal("-3.0"),
        change_240m_pips=Decimal("-5.0"),
        fx_session="late_ny",
    )
    mkt = MarketSnapshot(
        snapshot_id="m-fomc",
        as_of=fomc_ts,
        quotes=(_make_quote("EUR/USD", "1.08398", "1.08402", fomc_ts),),
        price_trajectory=traj,
    )
    port = PortfolioSnapshot(
        snapshot_id="p-fomc", as_of=fomc_ts, base_currency="USD", equity=Decimal("168.70")
    )
    mem = MemorySnapshot(memory_version=0, as_of=fomc_ts)

    fomc_ctx = AgentContext(
        event=Event(
            event_id="bundle:fed:0a590f4d5129c158",
            source="fed_news",
            source_type="macro",
            source_reference="monetary20261209a.htm",
            source_timestamp=fomc_ts - timedelta(seconds=3),
            received_timestamp=fomc_ts,
            raw_text="Federal Reserve issues FOMC statement",
        ),
        memory=mem,
        portfolio=port,
        market=mkt,
        as_of=fomc_ts,
    )
    generic_ctx = fomc_ctx.model_copy(
        update={
            "event": Event(
                event_id="investinglive:afternoon-wrap",
                source="investinglive_news",
                source_type="news",
                source_reference="wrap-1",
                source_timestamp=fomc_ts - timedelta(seconds=3),
                received_timestamp=fomc_ts,
                raw_text="US stocks drift sideways in afternoon session",
            )
        }
    )
    assert _check_v5_candidate_risk_pass(profile=prof, ctx=fomc_ctx, side="short") is True
    assert _check_v5_candidate_risk_pass(profile=prof, ctx=generic_ctx, side="short") is False
