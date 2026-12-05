"""Tests for Auto-Evolution Engine, anti-turtle reward penalties, hot-reload, and dual rollback."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from eventlens.contracts import Event
from eventlens.dashboard import export_dashboard_snapshot
from eventlens.deepseek import ModelResponse
from eventlens.evolution import (
    LiveStrategyReloader,
    SQLiteEvolutionStore,
    StrategyProfile,
    run_evolution_tick,
    save_active_strategy_atomic,
)
from eventlens.quotes import QuoteStore
from eventlens.runtime import IntradayEventRuntime, SQLiteRuntimeStore
from eventlens.shadow_cli import main as shadow_main
from eventlens.sqlite_memory import SQLiteThesisMemory
from eventlens.trading.agent import SinglePassTradingAgent
from eventlens.trading.execution import ProtectiveExitPolicy, ShadowCostModel, SQLiteShadowLedger
from eventlens.trading.portfolio import DeterministicTargetValidator
from eventlens.trading.risk import DeterministicHardRiskEngine, RiskPolicy


def _make_quotes_db_with_move(
    path: Path,
    *,
    start: datetime,
    bars_count: int = 360,
    move_start_min: int = 60,
    move_pips_total: float = 28.0,
) -> Path:
    from uuid import uuid4

    from eventlens.sources.ctrader_demo import BridgeQuote, BridgeStart

    store = QuoteStore(path, clock=lambda: start)
    sid = uuid4()
    try:
        store.start(
            BridgeStart(
                version=1,
                kind="start",
                session_id=sid,
                account_mode="demo",
                running_mode="realtime",
                symbol="EURUSD",
                started_at=start,
                sample_interval_ms=500,
                duration_seconds=max(36000, bars_count * 60 + 300),
                digits=5,
                pip_size=Decimal("0.0001"),
                commission=Decimal("3"),
                commission_type="UsdPerOneLot",
            ),
            start,
            basis="live_poll",
        )
        mid = 1.10000
        for m in range(bars_count):
            ts = start + timedelta(minutes=m)
            store.clock = lambda t=ts: t
            if move_start_min <= m < move_start_min + 40:
                mid += (move_pips_total / 40.0) * 0.0001
            elif m >= move_start_min + 40:
                mid += 0.00001
            bid = Decimal(f"{mid - 0.00001:.5f}")
            ask = Decimal(f"{mid + 0.00001:.5f}")
            bq = BridgeQuote(
                version=1,
                kind="quote",
                session_id=sid,
                sequence=m + 1,
                symbol="EURUSD",
                source_at=ts,
                bridge_at=ts,
                bid=bid,
                ask=ask,
            )
            store.record(bq, received=ts, raw_line=bq.model_dump_json())
    finally:
        store.close()
    return path


def _seed_runtime_event(
    shadow_db: Path,
    *,
    event_id: str,
    ts: datetime,
    headline: str,
    action: str = "HOLD",
    direction: str = "flat",
    state: str = "no_target",
    reason: str = "no_target",
    prompt_version: str = "single-pass-agent-v5.0",
    assessment_json: str | None = None,
) -> None:
    store = SQLiteRuntimeStore(shadow_db)
    try:
        dec_obj = {
            "decision_id": f"dec-{event_id}",
            "event_id": event_id,
            "based_on_memory_version": 0,
            "based_on_snapshot_id": "snap-1",
            "provider": "gemini",
            "model_version": "gemini-4-hydrogen",
            "prompt_version": prompt_version,
            "started_at": ts.isoformat(),
            "completed_at": ts.isoformat(),
            "valid_until": (ts + timedelta(minutes=2)).isoformat(),
            "portfolio_action": action,
            "target": (
                {
                    "target_id": f"tgt-{event_id}",
                    "based_on_snapshot_id": "snap-1",
                    "positions": [
                        {
                            "instrument": "EUR/USD",
                            "weight": "0.2" if direction == "long" else "-0.2",
                            "thesis_ids": [],
                        }
                    ],
                    "rationale": "Test entry",
                }
                if action == "SET_TARGET" and direction in ("long", "short")
                else None
            ),
            "rationale": f"Evaluated {headline}",
        }
        store.upsert_event_state(
            event_id=event_id,
            source_reference=f"https://example.com/{event_id}",
            received_at=ts,
            now=ts,
            state=state,
            reason=reason,
            context_json=json.dumps(
                {
                    "event": {
                        "event_id": event_id,
                        "source": "investinglive_fx",
                        "source_type": "news",
                        "source_reference": f"https://example.com/{event_id}",
                        "source_timestamp": ts.isoformat(),
                        "received_timestamp": ts.isoformat(),
                        "raw_text": headline,
                    },
                    "memory": {"memory_version": 0, "as_of": ts.isoformat(), "theses": []},
                    "portfolio": {
                        "snapshot_id": "pf-1",
                        "as_of": ts.isoformat(),
                        "base_currency": "USD",
                        "equity": "165.00",
                    },
                    "market": {
                        "snapshot_id": "mk-1",
                        "as_of": ts.isoformat(),
                        "quotes": [
                            {
                                "instrument": "EUR/USD",
                                "source_at": ts.isoformat(),
                                "bridge_at": ts.isoformat(),
                                "received_at": ts.isoformat(),
                                "available_at": ts.isoformat(),
                                "source_provider": "ctrader_algo",
                                "basis": "live_poll",
                                "bid": "1.10000",
                                "ask": "1.10002",
                                "commission": "3",
                                "commission_type": "UsdPerOneLot",
                            }
                        ],
                    },
                    "as_of": ts.isoformat(),
                }
            ),
            decision_id=f"dec-{event_id}",
            decision_json=json.dumps(dec_obj),
            assessment_json=assessment_json,
        )
    finally:
        store.close()


class _FakeArenaLLM:
    provider = "gemini"
    model = "gemini-4-hydrogen"

    def __init__(self, candidates_payload: dict[str, Any] | None = None) -> None:
        self.candidates_payload = candidates_payload or {"candidates": []}
        self.calls: list[dict[str, str]] = []

    async def complete_json(self, *, system: str, user: str) -> ModelResponse:
        self.calls.append({"system": system, "user": user})
        if "Meta-Optimizer" in system:
            return ModelResponse(
                provider="gemini",
                model_id="gemini-4-hydrogen",
                content=json.dumps(self.candidates_payload, ensure_ascii=False),
                input_tokens=100,
                output_tokens=80,
            )
        # Head-to-head replay agent mock:
        # Incumbent v5.0 misses if no dynamic rule or chase threshold <= 4.0,
        # while promoted candidate with chase >= 5.0 OR rule takes long on EUR CPI surprise.
        is_improved = ">= 5p" in system or "严禁缩头漏单" in system
        act = "SET_TARGET" if (is_improved and "ECB" in user) else "HOLD"
        payload = {
            "portfolio_action": act,
            "target_direction": "long" if act == "SET_TARGET" else "flat",
            "target_weight": "0.2" if act == "SET_TARGET" else "0",
            "strategy_hypothesis": "fundamental_breakout",
            "market_bias": "bullish_eur" if act == "SET_TARGET" else "neutral",
            "market_state_note": "Replay test",
            "watch_condition": None,
            "rationale": "Replay evaluation decision.",
        }
        return ModelResponse(
            provider="gemini",
            model_id="gemini-4-hydrogen",
            content=json.dumps(payload, ensure_ascii=False),
            input_tokens=80,
            output_tokens=40,
        )


def test_strategy_profile_bounds_and_prompt_rendering() -> None:
    now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)
    base = StrategyProfile.baseline_v5(now=now)
    rendered = base.render_system_prompt()
    assert "structured_price_condition" in rendered
    assert "price_breakout_excursion" in rendered
    assert "change_240m_pips <= -30.0" in rendered

    # Invalid extreme SL / chase / >6 rules / bad R:R rejected
    with pytest.raises(ValueError):
        StrategyProfile(
            version_id="v5.9",
            created_at=now,
            summary_zh="Bad SL",
            stop_loss_pips=Decimal("25.0"),
        )
    with pytest.raises(ValueError):
        StrategyProfile(
            version_id="v5.9",
            created_at=now,
            summary_zh="Bad chase",
            max_same_direction_chase_5m_pips=Decimal("10.0"),
        )
    with pytest.raises(ValueError):
        StrategyProfile(
            version_id="v5.9",
            created_at=now,
            summary_zh="Bad R:R",
            stop_loss_pips=Decimal("18.0"),
            take_profit_pips=Decimal("18.0"),
        )
    with pytest.raises(ValueError):
        StrategyProfile(
            version_id="v5.9",
            created_at=now,
            summary_zh="Too many rules",
            dynamic_prompt_rules=(
                "Rule 1 valid",
                "Rule 2 valid",
                "Rule 3 valid",
                "Rule 4 valid",
                "Rule 5 valid",
                "Rule 6 valid",
                "Rule 7 extra",
            ),
        )

    tuned = StrategyProfile(
        version_id="v5.1",
        parent_version_id="v5.0",
        created_at=now,
        status="promoted",
        summary_zh="适度放宽 5m 追单门禁避免真突破踏空",
        dynamic_prompt_rules=("欧盘一级 CPI 超预期果断顺势做多",),
        max_same_direction_chase_5m_pips=Decimal("5.5"),
        prompt_chase_5m_pips=Decimal("5.0"),
        max_countertrend_htf_4h_pips=Decimal("35.0"),
        stop_loss_pips=Decimal("12.0"),
        take_profit_pips=Decimal("24.0"),
        trailing_activation_pips=Decimal("10.0"),
        trailing_distance_pips=Decimal("6.0"),
        max_holding_seconds=10800,
    )
    tuned_prompt = tuned.render_system_prompt()
    assert "structured_price_condition" in tuned_prompt
    assert "price_breakout_excursion" in tuned_prompt
    assert "change_5m_pips >= 5p" in tuned_prompt
    assert "35.0" in tuned_prompt
    assert "欧盘一级 CPI 超预期果断顺势做多" in tuned_prompt


def test_dual_trigger_rollback_on_consecutive_losses_and_anti_turtle_zero_trade_floor(
    tmp_path: Path,
) -> None:
    base_time = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)  # london session
    evo_db = tmp_path / "evolution.sqlite"
    active_json = tmp_path / "active_strategy.json"
    shd_db = tmp_path / "shadow-ledger.sqlite"
    q_db = _make_quotes_db_with_move(
        tmp_path / "live-quotes.sqlite",
        start=base_time - timedelta(hours=1),
        bars_count=420,
        move_start_min=60,
        move_pips_total=28.0,
    )

    store = SQLiteEvolutionStore(evo_db)
    base, _ = store.ensure_baseline(base_time)
    cand = StrategyProfile(
        version_id="cand-1",
        parent_version_id="v5.0",
        created_at=base_time + timedelta(minutes=1),
        status="promoted",
        summary_zh="Candidate prone to turtle/loss",
        dynamic_prompt_rules=("仅最高级别事件才开仓",),
    )
    v51 = store.promote_candidate(
        cand,
        now=base_time + timedelta(minutes=1),
        incumbent_score=0.5,
        candidate_score=1.2,
        capture_rate=0.8,
    )
    save_active_strategy_atomic(active_json, v51)
    assert v51.version_id == "v5.1"

    # Case A: 0 real trades, but matured missed T2/T3 move after v5.1 promotion gives <= -1.5 reward -> auto rollback!
    _seed_runtime_event(
        shd_db,
        event_id="ev-miss-t3",
        ts=base_time + timedelta(minutes=2),
        headline="ECB hawkish surprise triggers rally",
        action="HOLD",
        direction="flat",
    )
    store.close()
    res_a = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            maturity_seconds=14400,
            clock=lambda: base_time + timedelta(hours=6),
        )
    )
    assert res_a["outcome"] == "rolled_back"
    assert res_a["active_version_before"] == "v5.1"
    assert res_a["active_version_after"] == "v5.0"
    assert res_a["consecutive_losses"] == 0
    assert res_a["version_reward_score"] <= -1.5
    assert json.loads(active_json.read_text(encoding="utf-8"))["version_id"] == "v5.0"

    # Verify v5.1 hash is blacklisted
    store = SQLiteEvolutionStore(evo_db)
    assert v51.profile_hash() in store.blacklisted_hashes()

    # Case B: Promote v5.2, record 2 consecutive losing closed Demo trades -> rollback!
    cand2 = StrategyProfile(
        version_id="cand-2",
        parent_version_id="v5.0",
        created_at=base_time + timedelta(hours=7),
        status="promoted",
        summary_zh="Over-aggressive candidate",
        stop_loss_pips=Decimal("14.0"),
        take_profit_pips=Decimal("28.0"),
        dynamic_prompt_rules=("积极测试入场",),
    )
    v52 = store.promote_candidate(
        cand2,
        now=base_time + timedelta(hours=7),
        incumbent_score=0.2,
        candidate_score=1.0,
        capture_rate=0.8,
    )
    save_active_strategy_atomic(active_json, v52)
    store.close()

    broker_db = tmp_path / "cli-demo-broker.sqlite"
    bconn = sqlite3.connect(broker_db)
    bconn.executescript(
        """
        CREATE TABLE demo_broker_events (event_rowid INTEGER PRIMARY KEY, bridge_session_id TEXT, event_seq INTEGER, kind TEXT, raw_json TEXT NOT NULL DEFAULT '{}');
        INSERT INTO demo_broker_events VALUES (1, 's1', 1, 'snapshot', '{}');
        CREATE TABLE demo_broker_positions (
            broker_position_id INTEGER PRIMARY KEY, client_intent_id TEXT, side TEXT, status TEXT,
            volume_units INTEGER, entry_price TEXT, stop_loss TEXT, take_profit TEXT,
            opened_at TEXT, open_commission_usd TEXT
        );
        CREATE TABLE demo_broker_close_deals (
            closing_deal_id INTEGER PRIMARY KEY, broker_position_id INTEGER, client_intent_id TEXT,
            closing_price TEXT, closing_time TEXT, gross_profit_usd TEXT, net_profit_usd TEXT,
            commissions_usd TEXT, swap_usd TEXT
        );
        """
    )
    t_loss1 = (base_time + timedelta(hours=8)).isoformat()
    t_loss2 = (base_time + timedelta(hours=9)).isoformat()
    bconn.execute(
        "INSERT INTO demo_broker_positions VALUES (101, NULL, 'sell', 'closed', 2000, '1.10000', '1.10140', '1.09720', ?, '-0.06')",
        (t_loss1,),
    )
    bconn.execute(
        "INSERT INTO demo_broker_close_deals VALUES (201, 101, NULL, '1.10140', ?, '-2.80', '-2.92', '-0.12', '0')",
        (t_loss1,),
    )
    bconn.execute(
        "INSERT INTO demo_broker_positions VALUES (102, NULL, 'sell', 'closed', 2000, '1.10050', '1.10190', '1.09770', ?, '-0.06')",
        (t_loss2,),
    )
    bconn.execute(
        "INSERT INTO demo_broker_close_deals VALUES (202, 102, NULL, '1.10190', ?, '-2.80', '-2.92', '-0.12', '0')",
        (t_loss2,),
    )
    bconn.commit()
    bconn.close()

    res_b = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            cli_demo_db=broker_db,
            maturity_seconds=14400,
            clock=lambda: base_time + timedelta(hours=10),
        )
    )
    assert res_b["outcome"] == "rolled_back"
    assert res_b["active_version_before"] == "v5.2"
    assert res_b["active_version_after"] == "v5.0"
    assert res_b["consecutive_losses"] == 2
    assert json.loads(active_json.read_text(encoding="utf-8"))["version_id"] == "v5.0"


def test_six_cluster_arena_vetoes_turtle_and_promotes_winner(tmp_path: Path) -> None:
    start = datetime(2026, 11, 18, 9, 0, tzinfo=UTC)  # london
    # Build 20 hours of M1 quotes with bullish climbs after ECB headline clusters
    q_db = _make_quotes_db_with_move(
        tmp_path / "live-quotes.sqlite",
        start=start,
        bars_count=1200,
        move_start_min=380,  # ~15:20 overlap
        move_pips_total=30.0,
    )
    shd_db = tmp_path / "shadow-ledger.sqlite"
    # Seed 6 separate matured clusters (>300s apart) inside london/overlap;
    # cluster #6 sits right before the +30p climb so incumbent HOLD loses heavily
    for idx in range(5):
        _seed_runtime_event(
            shd_db,
            event_id=f"ev-c-{idx}",
            ts=start + timedelta(minutes=20 * idx + 15),
            headline=f"Minor macro wire #{idx}",
            action="HOLD",
            direction="flat",
        )
    _seed_runtime_event(
        shd_db,
        event_id="ev-c-ecb-miss",
        ts=start + timedelta(minutes=380),
        headline="ECB surprise hawkish pivot lifts Eurozone yields",
        action="HOLD",
        direction="flat",
    )

    fake_llm = _FakeArenaLLM(
        candidates_payload={
            "candidates": [
                {
                    "summary_zh": "缩头乌龟候选（会被捕获率门禁淘汰）",
                    "dynamic_prompt_rules": ["观望为主不要出手"],
                    "max_same_direction_chase_5m_pips": 3.5,
                    "prompt_chase_5m_pips": 3.0,
                    "max_countertrend_htf_4h_pips": 25.0,
                    "stop_loss_pips": 14.0,
                    "take_profit_pips": 24.0,
                    "trailing_activation_pips": 10.0,
                    "trailing_distance_pips": 6.0,
                    "max_holding_seconds": 14400,
                },
                {
                    "summary_zh": "欧盘央行鹰派转向果断做多并适当放宽追高门槛",
                    "dynamic_prompt_rules": ["遇到 ECB 鹰派转向果断顺势做多，严禁缩头漏单"],
                    "max_same_direction_chase_5m_pips": 5.5,
                    "prompt_chase_5m_pips": 5.0,
                    "max_countertrend_htf_4h_pips": 35.0,
                    "stop_loss_pips": 14.0,
                    "take_profit_pips": 24.0,
                    "trailing_activation_pips": 10.0,
                    "trailing_distance_pips": 6.0,
                    "max_holding_seconds": 14400,
                },
            ]
        }
    )

    evo_db = tmp_path / "evolution.sqlite"
    active_json = tmp_path / "active_strategy.json"
    # 1) Mid-week Thursday (2026-11-19 03:00 UTC): settles 6 clusters, but weekly Arena window is closed
    midweek = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            llm_client=fake_llm,
            maturity_seconds=14400,
            clock=lambda: start + timedelta(hours=18),
        )
    )
    assert midweek["matured_clusters_total"] == 6
    assert midweek["outcome"] == "settled_only"
    assert midweek["llm_calls_used"] == 0
    assert "weekly_window=closed" in midweek["detail"]

    # 2) Monday pre-London Asian window (2026-11-23 04:00 UTC): weekly Arena triggers & promotes v5.1
    mon_pre_london = datetime(2026, 11, 23, 4, 0, tzinfo=UTC)
    res = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            llm_client=fake_llm,
            maturity_seconds=14400,
            clock=lambda: mon_pre_london,
        )
    )
    assert res["matured_clusters_total"] == 6
    assert res["outcome"] == "promoted"
    assert res["active_version_before"] == "v5.0"
    assert res["active_version_after"] == "v5.1"
    assert res["capture_rate"] >= 0.40
    assert res["candidate_arena_score"] > res["incumbent_arena_score"]
    promoted_file = StrategyProfile.model_validate_json(active_json.read_text(encoding="utf-8"))
    assert promoted_file.version_id == "v5.1"
    assert promoted_file.max_same_direction_chase_5m_pips == Decimal("5.5")

    # 3) Two hours later in the same Monday window: blocked by 120h weekly cooldown (at most once/week)
    same_window = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            llm_client=fake_llm,
            maturity_seconds=14400,
            clock=lambda: mon_pre_london + timedelta(hours=2),
        )
    )
    assert same_window["outcome"] == "settled_only"
    assert same_window["llm_calls_used"] == 0
    assert "weekly_window=open" in same_window["detail"]


def test_weekly_arena_window_dst_and_next_start() -> None:
    """Weekly Arena window spans Fri 17:00 NY -> Mon 08:00 London across winter & summer DST."""
    from eventlens.evolution import is_weekly_arena_window, next_weekly_arena_window_start

    # Winter (EST = UTC-5, GMT = UTC+0): Fri 22:00 UTC -> Mon 08:00 UTC
    assert is_weekly_arena_window(datetime(2026, 12, 3, 5, 49, tzinfo=UTC)) is False  # Thu
    assert (
        is_weekly_arena_window(datetime(2026, 12, 4, 21, 59, tzinfo=UTC)) is False
    )  # Fri 16:59 NY
    assert is_weekly_arena_window(datetime(2026, 12, 4, 22, 0, tzinfo=UTC)) is True  # Fri 17:00 NY
    assert is_weekly_arena_window(datetime(2026, 12, 6, 22, 0, tzinfo=UTC)) is True  # Sun VM wake
    assert is_weekly_arena_window(datetime(2026, 12, 7, 7, 59, tzinfo=UTC)) is True  # Mon 07:59 LDN
    assert is_weekly_arena_window(datetime(2026, 12, 7, 8, 0, tzinfo=UTC)) is False  # Mon 08:00 LDN

    # Summer (EDT = UTC-4, BST = UTC+1): Fri 21:00 UTC -> Mon 07:00 UTC
    assert is_weekly_arena_window(datetime(2026, 7, 3, 20, 59, tzinfo=UTC)) is False
    assert is_weekly_arena_window(datetime(2026, 7, 3, 21, 0, tzinfo=UTC)) is True
    assert is_weekly_arena_window(datetime(2026, 7, 6, 6, 59, tzinfo=UTC)) is True
    assert is_weekly_arena_window(datetime(2026, 7, 6, 7, 0, tzinfo=UTC)) is False

    # Next eligible window after Dec 7 23:49 UTC (Mon) jumps to Fri Dec 11 22:00 UTC
    nxt = next_weekly_arena_window_start(datetime(2026, 12, 7, 23, 49, tzinfo=UTC))
    assert nxt == datetime(2026, 12, 11, 22, 0, tzinfo=UTC)


def test_live_strategy_reloader_hot_reloads_and_preserves_safety_floors(tmp_path: Path) -> None:
    t0 = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
    active_json = tmp_path / "active_strategy.json"
    save_active_strategy_atomic(active_json, StrategyProfile.baseline_v5(now=t0))

    risk_pol = RiskPolicy.pepperstone_razor_200_guarded()
    exit_pol = ProtectiveExitPolicy.pepperstone_razor_200()
    mem = SQLiteThesisMemory(tmp_path / "mem.sqlite", allow_targets=True)
    shd = SQLiteShadowLedger(
        tmp_path / "shd.sqlite",
        initial_cash_usd=Decimal("165.00"),
        risk_policy=risk_pol,
        exit_policy=exit_pol,
        cost_model=ShadowCostModel.pepperstone_razor(),
    )
    agent = SinglePassTradingAgent(
        _FakeArenaLLM(),
        allow_commission_bearing_zero_spread=True,
        max_risk_per_trade_pct=risk_pol.max_risk_per_trade_pct,
        ex_ante_stop_loss_pips=risk_pol.ex_ante_stop_loss_pips,
    )
    risk_engine = DeterministicHardRiskEngine(policy=risk_pol)
    reloader = LiveStrategyReloader(
        active_json,
        agent=agent,
        risk_engine=risk_engine,
        ledger=shd,
    )
    try:
        reloader.reload_if_changed(has_open_exposure=False)
        assert risk_engine.policy.max_same_direction_chase_5m_pips == Decimal("4.0")

        # Promote updated profile with different knobs; reload while position IS OPEN
        v51 = StrategyProfile(
            version_id="v5.1",
            parent_version_id="v5.0",
            created_at=t0 + timedelta(minutes=5),
            status="promoted",
            summary_zh="Hot reload test",
            dynamic_prompt_rules=("测试热更新动态规则不破坏硬底线",),
            max_same_direction_chase_5m_pips=Decimal("5.5"),
            prompt_chase_5m_pips=Decimal("5.0"),
            max_countertrend_htf_4h_pips=Decimal("40.0"),
            stop_loss_pips=Decimal("12.0"),
            take_profit_pips=Decimal("26.0"),
        )
        save_active_strategy_atomic(active_json, v51)
        reloader.reload_if_changed(has_open_exposure=True)

        # Prompt & entry risk updated immediately; hard capital floors UNTOUCHED; exit_policy deferred while open
        assert agent.prompt_version_override == "single-pass-agent-v5.0+v5.1"
        assert "测试热更新动态规则不破坏硬底线" in (agent.system_prompt_override or "")
        assert risk_engine.policy.max_same_direction_chase_5m_pips == Decimal("5.5")
        assert risk_engine.policy.max_countertrend_htf_4h_pips == Decimal("40.0")
        assert risk_engine.policy.max_risk_per_trade_pct == Decimal("0.02")
        assert risk_engine.policy.max_daily_loss_usd == Decimal("8.00")
        assert risk_engine.policy.min_equity_usd == Decimal("140.00")
        assert shd.exit_policy.stop_loss_pips == Decimal("14.0")

        # Once flat, deferred exit policy takes effect without needing another file write
        reloader.reload_if_changed(has_open_exposure=False)
        assert shd.exit_policy.stop_loss_pips == Decimal("12.0")
        assert shd.exit_policy.take_profit_pips == Decimal("26.0")

        # Verify IntradayEventRuntime accepts strategy_reloader cleanly
        from eventlens.contracts import MarketSnapshot

        rt = IntradayEventRuntime(
            memory=mem,
            portfolio_state=shd,
            market_provider=lambda ts: MarketSnapshot(snapshot_id="m", as_of=ts, quotes=()),
            agent=agent,
            target_validator=DeterministicTargetValidator(),
            risk_engine=risk_engine,
            shadow_executor=shd,
            strategy_reloader=reloader.reload_if_changed,
            clock=lambda: t0 + timedelta(hours=8),
        )
        # Trigger inside non-trading asian/late_ny window just confirms reloader hook runs pre-LLM
        assert rt.strategy_reloader is not None
        _ = Event(
            event_id="e1",
            source="investinglive_fx",
            source_type="news",
            source_reference="https://example.com/e1",
            source_timestamp=t0,
            received_timestamp=t0,
            raw_text="Test",
        )
    finally:
        shd.close()


def test_cli_evolve_tick_and_dashboard_evolution_snapshot_sanitization(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    t0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    shd_db = tmp_path / "shadow-ledger.sqlite"
    mem_db = tmp_path / "shadow-memory.sqlite"
    obs_db = tmp_path / "observer.sqlite"
    q_db = _make_quotes_db_with_move(
        tmp_path / "live-quotes.sqlite", start=t0 - timedelta(hours=1), bars_count=360
    )
    evo_db = tmp_path / "evolution.sqlite"
    active_json = tmp_path / "active_strategy.json"
    _seed_runtime_event(
        shd_db,
        event_id="ev-cli-1",
        ts=t0,
        headline="ECB policy shock with secret sk-antigravitysecret12345",
        action="HOLD",
        direction="flat",
    )
    SQLiteThesisMemory(mem_db, allow_targets=True)

    monkeypatch.setattr(
        "sys.argv",
        [
            "eventlens-shadow",
            "evolve-tick",
            "--shadow-db",
            str(shd_db),
            "--memory-db",
            str(mem_db),
            "--observer-db",
            str(obs_db),
            "--quotes-db",
            str(q_db),
            "--evolution-db",
            str(evo_db),
            "--active-strategy",
            str(active_json),
            "--no-call-model",
            "--maturity-seconds",
            "60",
        ],
    )
    shadow_main()
    out = json.loads(capsys.readouterr().out)
    assert out["active_version_after"] == "v5.0"
    assert active_json.is_file()

    dash_out = tmp_path / "snapshot.json"
    export_dashboard_snapshot(
        output_path=dash_out,
        shadow_db=shd_db,
        memory_db=mem_db,
        quotes_db=q_db,
        evolution_db=evo_db,
        active_strategy_path=active_json,
    )
    raw_dash = dash_out.read_text(encoding="utf-8")
    assert "sk-antigravitysecret12345" not in raw_dash
    snap = json.loads(raw_dash)
    assert "evolution" in snap
    assert snap["evolution"]["active_version"] == "v5.0"
    assert snap["evolution"]["rollback_loss_limit"] == 2
    assert snap["evolution"]["rollback_reward_floor"] == -1.5


def test_legacy_pre_v5_and_kill_switch_events_excluded_from_live_v5_scorecard(
    tmp_path: Path,
) -> None:
    start = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
    q_db = _make_quotes_db_with_move(
        tmp_path / "live-quotes.sqlite",
        start=start,
        bars_count=420,
        move_start_min=60,
        move_pips_total=28.0,
    )
    shd_db = tmp_path / "shadow-ledger.sqlite"
    evo_db = tmp_path / "evolution.sqlite"
    active_json = tmp_path / "active_strategy.json"

    # Legacy v4.1 event -> settles only into legacy_benchmark_clusters, leaving live v5 scorecard clean
    _seed_runtime_event(
        shd_db,
        event_id="ev-legacy-v41",
        ts=start + timedelta(minutes=60),
        headline="ECB hawkish surprise triggers rally",
        action="HOLD",
        direction="flat",
        prompt_version="single-pass-agent-v4.1",
    )
    # Operator kill-switch halts (one in reason, one inside assessment_json) -> completely skipped
    _seed_runtime_event(
        shd_db,
        event_id="ev-ks-reason",
        ts=start + timedelta(minutes=70),
        headline="Major US payrolls print",
        action="SET_TARGET",
        direction="long",
        state="risk_rejected",
        reason="kill_switch_active",
        prompt_version="single-pass-agent-v5.0",
    )
    _seed_runtime_event(
        shd_db,
        event_id="ev-ks-assess",
        ts=start + timedelta(minutes=80),
        headline="Major US CPI print",
        action="SET_TARGET",
        direction="long",
        state="risk_rejected",
        reason="risk_rejected",
        prompt_version="single-pass-agent-v5.0",
        assessment_json=json.dumps({"reasons": ["kill_switch_active"]}),
    )

    fake_llm = _FakeArenaLLM()
    res = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            llm_client=fake_llm,
            maturity_seconds=14400,
            clock=lambda: start + timedelta(hours=6),
        )
    )
    assert res["outcome"] == "insufficient_data"
    assert res["legacy_benchmark_clusters"] == 1
    assert res["matured_clusters_total"] == 0
    assert res["clusters_since_promotion"] == 0
    assert res["cumulative_reward_score"] == 0.0
    assert res["llm_calls_used"] == 0
    assert fake_llm.calls == []

    # Verify DB contains only ev-legacy-v41 (kill_switch rows skipped)
    with sqlite3.connect(evo_db) as conn:
        ids = [r[0] for r in conn.execute("SELECT event_id FROM scored_events").fetchall()]
        assert ids == ["ev-legacy-v41"]


def test_run_evolution_tick_skips_quote_scan_when_all_matured_settled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime(2026, 11, 20, 11, 0, tzinfo=UTC)
    q_db = _make_quotes_db_with_move(
        tmp_path / "live-quotes.sqlite",
        start=start,
        bars_count=420,
        move_start_min=60,
        move_pips_total=28.0,
    )
    shd_db = tmp_path / "shadow-ledger.sqlite"
    evo_db = tmp_path / "evolution.sqlite"
    active_json = tmp_path / "active_strategy.json"

    _seed_runtime_event(
        shd_db,
        event_id="ev-v5-settled",
        ts=start + timedelta(minutes=60),
        headline="ECB surprise hawkish signal",
        action="HOLD",
        direction="flat",
        prompt_version="single-pass-agent-v5.0",
    )

    first = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            maturity_seconds=14400,
            clock=lambda: start + timedelta(hours=6),
        )
    )
    assert first["newly_scored_events"] == 1
    assert first["matured_clusters_total"] == 1
    assert first["cumulative_reward_score"] < 0.0

    def _forbid_quote_scan(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise AssertionError("should not scan quotes when no unsettled matured events")

    monkeypatch.setattr("eventlens.evolution.aggregate_quote_bars", _forbid_quote_scan)
    second = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            maturity_seconds=14400,
            clock=lambda: start + timedelta(hours=6, minutes=30),
        )
    )
    assert second["newly_scored_events"] == 0
    assert second["matured_clusters_total"] == 1
    assert second["cumulative_reward_score"] == first["cumulative_reward_score"]


def test_pullback_entry_exempt_from_chase_5m_in_risk_and_arena() -> None:
    """Pullback entries bouncing off 15m extremes pass chase_5m while live vertical spikes still block."""
    from eventlens.contracts import (
        AgentContext,
        AgentDecision,
        MarketSnapshot,
        MemorySnapshot,
        PortfolioSnapshot,
        PriceTrajectorySummary,
        Quote,
        TargetPortfolio,
        TargetPosition,
    )
    from eventlens.evolution import _check_v5_candidate_risk_pass

    ts = datetime(2026, 12, 1, 15, 9, 39, tzinfo=UTC)  # overlap session
    policy = RiskPolicy.pepperstone_razor_200_guarded().model_copy(
        update={"max_same_direction_chase_5m_pips": Decimal("5.2")}
    )
    engine = DeterministicHardRiskEngine(policy=policy, clock=lambda: ts)
    profile = StrategyProfile.baseline_v5(now=ts).model_copy(
        update={"max_same_direction_chase_5m_pips": Decimal("5.2")}
    )

    def _run_case(
        *,
        side: str,
        mid: Decimal,
        c1m: Decimal,
        c5m: Decimal,
        low_15m: Decimal,
        high_15m: Decimal,
    ) -> tuple[str, list[str], bool]:
        traj = PriceTrajectorySummary(
            as_of=ts,
            current_mid=mid,
            change_1m_pips=c1m,
            change_5m_pips=c5m,
            change_15m_pips=Decimal("-25.6") if side == "short" else Decimal("25.6"),
            change_240m_pips=Decimal("-40.0") if side == "short" else Decimal("40.0"),
            window_15m_low_mid=low_15m,
            window_15m_high_mid=high_15m,
            fx_session="overlap",
            short_window_coverage_status="complete",
        )
        mkt = MarketSnapshot(
            snapshot_id="mkt-pb",
            as_of=ts,
            quotes=(
                Quote(
                    instrument="EUR/USD",
                    bid=mid - Decimal("0.00001"),
                    ask=mid + Decimal("0.00001"),
                    source_at=ts,
                    received_at=ts,
                    source_provider="ctrader_demo",
                    basis="live_poll",
                ),
            ),
            price_trajectory=traj,
        )
        port = PortfolioSnapshot(
            snapshot_id="port-pb",
            as_of=ts,
            base_currency="USD",
            equity=Decimal("169.76"),
            positions=(),
        )
        weight = Decimal("-0.18") if side == "short" else Decimal("0.18")
        ev = Event(
            event_id="ev-pb-test",
            source="internal_stateful_review",
            source_type="internal_review",
            source_reference="internal://watchline",
            source_timestamp=ts,
            received_timestamp=ts,
            raw_text="Pullback watchline triggered.",
        )
        dec = AgentDecision(
            decision_id="dec-pb-test",
            event_id=ev.event_id,
            based_on_memory_version=0,
            based_on_snapshot_id="port-pb",
            provider="gemini",
            started_at=ts,
            completed_at=ts,
            valid_until=ts + timedelta(minutes=5),
            model_version="gemini-4-hydrogen",
            prompt_version="single-pass-agent-v5.0+v5.2",
            portfolio_action="SET_TARGET",
            strategy_hypothesis="fundamental_breakout",
            rationale="Textbook pullback entry.",
            target=TargetPortfolio(
                target_id="tgt-pb-test",
                based_on_snapshot_id="port-pb",
                positions=(TargetPosition(instrument="EUR/USD", weight=weight),),
                rationale="Pullback entry",
            ),
        )
        assessment = asyncio.run(engine.assess(dec, port, mkt, event=ev))
        ctx = AgentContext(
            event=ev,
            memory=MemorySnapshot(memory_version=0, as_of=ts, theses=()),
            market=mkt,
            portfolio=port,
            as_of=ts,
        )
        arena_ok = _check_v5_candidate_risk_pass(profile=profile, ctx=ctx, side=side)
        return assessment.outcome, list(assessment.reasons), arena_ok

    # 1. Exact replay of Dec 1 15:09:39 watchline short: +4.8p 1m bounce, +7.8p off 15m low -> APPROVED
    out, reasons, arena_ok = _run_case(
        side="short",
        mid=Decimal("1.086005"),
        c1m=Decimal("4.8"),
        c5m=Decimal("-7.0"),
        low_15m=Decimal("1.085225"),
        high_15m=Decimal("1.08886"),
    )
    assert out == "approve", reasons
    assert arena_ok is True

    # 2. Mirror long pullback: -3.2p 1m dip, 7.0p below 15m high -> APPROVED
    out, reasons, arena_ok = _run_case(
        side="long",
        mid=Decimal("1.09100"),
        c1m=Decimal("-3.2"),
        c5m=Decimal("7.5"),
        low_15m=Decimal("1.08900"),
        high_15m=Decimal("1.09170"),
    )
    assert out == "approve", reasons
    assert arena_ok is True

    # 3. Live vertical crash (Dec 1 15:06:57): c1m=-9.0p, c5m=-22.9p -> STILL REJECTED
    out, reasons, arena_ok = _run_case(
        side="short",
        mid=Decimal("1.08556"),
        c1m=Decimal("-9.0"),
        c5m=Decimal("-22.9"),
        low_15m=Decimal("1.085445"),
        high_15m=Decimal("1.08886"),
    )
    assert out == "reject" and "chase_5m_move_exceeds_limit" in reasons
    assert arena_ok is False

    # 4. Weak 1m flicker (+1.5p < 2.0p) -> STILL REJECTED
    out, reasons, arena_ok = _run_case(
        side="short",
        mid=Decimal("1.08557"),
        c1m=Decimal("1.5"),
        c5m=Decimal("-9.4"),
        low_15m=Decimal("1.085225"),
        high_15m=Decimal("1.08886"),
    )
    assert out == "reject" and "chase_5m_move_exceeds_limit" in reasons
    assert arena_ok is False

    # 5. Dead-cat bounce (+2.2p 1m, only 2.5p off low vs 20p 5m drop -> < 35%) -> STILL REJECTED
    out, reasons, arena_ok = _run_case(
        side="short",
        mid=Decimal("1.08545"),
        c1m=Decimal("2.2"),
        c5m=Decimal("-20.0"),
        low_15m=Decimal("1.08520"),
        high_15m=Decimal("1.08900"),
    )
    assert out == "reject" and "chase_5m_move_exceeds_limit" in reasons
    assert arena_ok is False


def test_scoring_15m_impulse_article_revision_and_30m_wave_dedup() -> None:
    """Verify immediate 15m directional check, `:rN` article dedup, and 30m same-wave dedup."""
    from eventlens.research_lab import apply_event_cluster_dedup, is_tradable_qualified_setup

    sim_long_loss = {"available": True, "r_net": -1.0, "mfe_pips": 2.0}
    sim_short_win = {"available": True, "r_net": 1.814, "mfe_pips": 28.0}

    # Delayed free-rider (like 14:36 Canada PMI): 60m dropped -26p, but first 15m only moved -1.0p -> NOT qualified
    qual_late, tier_late = is_tradable_qualified_setup(
        "overlap",
        sim_long_loss,
        sim_short_win,
        matched_tier=3,
        immediate_move_60m_pips=-26.0,
        immediate_move_15m_pips=-1.0,
    )
    assert qual_late is False and tier_late is None

    # Genuine immediate catalyst: first 15m already dropped -12.0p in short direction -> qualified T3
    qual_now, tier_now = is_tradable_qualified_setup(
        "overlap",
        sim_long_loss,
        sim_short_win,
        matched_tier=3,
        immediate_move_60m_pips=-26.0,
        immediate_move_15m_pips=-12.0,
    )
    assert qual_now is True and tier_now == 3

    # Same-article `:r1` + `:r4` (6m apart) AND bystander 14:55 Gold in same 30m short wave -> 1 primary miss
    t0 = 1_764_599_730  # 14:55:30 UTC
    rows = [
        {
            "t": t0,
            "event_id": "investinglive:news:gold-moves:5422:r1",
            "score": -2.268,
            "r_net": 0.0,
            "mae_penalty": 0.0,
            "regime": "missed_qualified_setup",
            "has_qualified_setup": True,
            "best_side": "short",
            "post_5m_pips": -1.0,
            "post_15m_pips": -29.0,
        },
        {
            "t": t0 + 375,  # 15:01:45 UTC (JOLTS r1)
            "event_id": "investinglive:news:jolts:bd7094:r1",
            "score": -1.236,
            "r_net": 0.0,
            "mae_penalty": 0.0,
            "regime": "missed_qualified_setup",
            "has_qualified_setup": True,
            "best_side": "short",
            "post_5m_pips": -22.9,
            "post_15m_pips": -25.0,
        },
        {
            "t": t0 + 694,  # 15:07:04 UTC (JOLTS r4 — same article, >300s after r1)
            "event_id": "investinglive:news:jolts:bd7094:r4",
            "score": -2.268,
            "r_net": 0.0,
            "mae_penalty": 0.0,
            "regime": "missed_qualified_setup",
            "has_qualified_setup": True,
            "best_side": "short",
            "post_5m_pips": -5.0,
            "post_15m_pips": -15.0,
        },
    ]
    deduped = apply_event_cluster_dedup(
        rows,
        cluster_window_sec=300,
        dedup_article_revisions=True,
        wave_dedup_window_sec=1800,
    )
    by_id = {r["event_id"]: r for r in deduped}
    assert by_id["investinglive:news:jolts:bd7094:r4"]["regime"] == "article_revision_dedup"
    assert by_id["investinglive:news:jolts:bd7094:r4"]["score"] == 0.0
    assert by_id["investinglive:news:gold-moves:5422:r1"]["regime"] == "wave_dedup_miss"
    assert by_id["investinglive:news:gold-moves:5422:r1"]["score"] == 0.0
    assert by_id["investinglive:news:jolts:bd7094:r1"]["cluster_primary"] is True
    assert by_id["investinglive:news:jolts:bd7094:r1"]["score"] == pytest.approx(-1.236)

    # When a pullback entry fires in the same 30m short wave (15:09:39), prior short miss is covered
    rows_with_entry = [
        *rows,
        {
            "t": t0 + 849,  # 15:09:39 UTC (pullback short entry!)
            "event_id": "internal_review:pullback-108600",
            "score": 1.814,
            "r_net": 1.814,
            "mae_penalty": 0.0,
            "regime": "active_entry",
            "has_qualified_setup": True,
            "best_side": "short",
            "post_5m_pips": -8.0,
            "post_15m_pips": -14.0,
        },
    ]
    deduped_entry = apply_event_cluster_dedup(
        rows_with_entry,
        cluster_window_sec=300,
        dedup_article_revisions=True,
        wave_dedup_window_sec=1800,
    )
    by_id2 = {r["event_id"]: r for r in deduped_entry}
    assert by_id2["internal_review:pullback-108600"]["cluster_primary"] is True
    assert by_id2["investinglive:news:jolts:bd7094:r1"]["regime"] == "wave_covered_by_entry"
    assert by_id2["investinglive:news:jolts:bd7094:r1"]["score"] == 0.0


def test_evolution_dashboard_summary_exports_param_diffs_and_arena_runs(tmp_path: Path) -> None:
    """Dashboard summary exports compact changed-param diffs, rule diffs, and uncrowded arena_runs."""
    from eventlens.evolution import load_evolution_dashboard_summary

    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    evo_db = tmp_path / "evolution.sqlite"
    active_json = tmp_path / "active_strategy.json"
    store = SQLiteEvolutionStore(evo_db)
    try:
        base, _ = store.ensure_baseline(t0)
        cand = StrategyProfile(
            version_id="cand-1",
            parent_version_id=base.version_id,
            created_at=t0 + timedelta(hours=2),
            status="promoted",
            summary_zh="收紧止损并微调持仓时长",
            dynamic_prompt_rules=("美国核心数据大幅超预期时顺势介入",),
            stop_loss_pips=Decimal("13.0"),
            take_profit_pips=Decimal("26.0"),
            trailing_activation_pips=Decimal("10.0"),
            trailing_distance_pips=Decimal("5.0"),
            max_holding_seconds=16200,
            max_same_direction_chase_5m_pips=Decimal("5.2"),
            prompt_chase_5m_pips=Decimal("4.5"),
            max_countertrend_htf_4h_pips=Decimal("35.0"),
        )
        v51 = store.promote_candidate(
            cand,
            now=t0 + timedelta(hours=2),
            incumbent_score=-9.235,
            candidate_score=-3.067,
            capture_rate=0.5,
        )
        save_active_strategy_atomic(active_json, v51)
        # Record a no_upgrade Arena battle followed by 12 settled_only heartbeats
        store.record_run(
            {
                "run_at": (t0 + timedelta(hours=3)).isoformat(),
                "outcome": "no_upgrade",
                "active_version_before": "v5.1",
                "active_version_after": "v5.1",
                "cumulative_reward_score": -3.0,
                "capture_rate": 0.5,
                "llm_calls_used": 28,
                "detail": "Incumbent v5.1 (-3.07) retained; cand-1:score=-4.2",
            }
        )
        for i in range(12):
            store.record_run(
                {
                    "run_at": (t0 + timedelta(hours=4, minutes=30 * i)).isoformat(),
                    "outcome": "settled_only",
                    "active_version_before": "v5.1",
                    "active_version_after": "v5.1",
                    "cumulative_reward_score": -3.0,
                    "capture_rate": 0.5,
                    "llm_calls_used": 0,
                    "detail": "Settled 0 events",
                }
            )
    finally:
        store.close()

    summary = load_evolution_dashboard_summary(
        evolution_db=evo_db,
        active_strategy_path=active_json,
    )
    assert len(summary["versions"]) == 2
    v_top = summary["versions"][0]
    assert v_top["version_id"] == "v5.1"
    assert v_top["arena_score_delta"] == pytest.approx(6.168)
    diff_keys = {d["key"]: (d["from"], d["to"]) for d in v_top["param_diffs"]}
    assert diff_keys["stop_loss_pips"] == ("14p", "13p")
    assert diff_keys["take_profit_pips"] == ("24p", "26p")
    assert diff_keys["trailing"] == ("10/6p", "10/5p")
    assert diff_keys["max_holding_seconds"] == ("4h", "4.5h")
    assert v_top["rules_added"] == ["美国核心数据大幅超预期时顺势介入"]
    assert v_top["rules_removed"] == []
    # arena_runs keeps no_upgrade visible even after 12 settled_only heartbeats
    assert len(summary["arena_runs"]) == 1
    assert summary["arena_runs"][0]["outcome"] == "no_upgrade"

    html = Path("docs/dashboard/index.html").read_text(encoding="utf-8")
    assert 'id="evoArenaCompare"' in html
    assert "擂台 PK 与版本演进对比" in html


def test_continuous_rotating_bridge_watchline_trigger_latency_and_dedup_retry(
    tmp_path: Path,
) -> None:
    """12h rotating continuous bridge never freezes watchlines in last 4h; failed review releases dedup_key; timestamp/lag use triggered_at."""
    from eventlens.quotes import BridgeQuote, BridgeStart, build_market_snapshot
    from eventlens.runtime import ReviewPolicy, ShadowRunner

    t_start = datetime(2026, 12, 4, 2, 38, 42, tzinfo=UTC)  # 12h session started at 02:38:42Z
    clock_now = datetime(2026, 12, 4, 13, 40, 7, tzinfo=UTC)  # Only ~58m left (< 4h max_holding_seconds!)

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    q_db = tmp_path / "quotes.sqlite"
    shd_db = tmp_path / "shadow.sqlite"
    mem_db = tmp_path / "memory.sqlite"

    qstore = QuoteStore(q_db, clock=lambda: clock_now)
    sess_id = "11111111-2222-3333-4444-555555555555"
    qstore.start(
        BridgeStart(
            version=1,
            kind="start",
            session_id=sess_id,
            account_mode="demo",
            running_mode="realtime",
            symbol="EURUSD",
            started_at=t_start,
            sample_interval_ms=200,
            duration_seconds=43200,  # 12h rotation
            digits=5,
            pip_size=Decimal("0.0001"),
            commission=Decimal("3"),
            commission_type="UsdPerOneLot",
        ),
        t_start,
        basis="live_poll",
    )

    def _emit_quote(ts: datetime, mid_str: str) -> None:
        mid = Decimal(mid_str)
        qstore.record(
            BridgeQuote(
                version=1,
                kind="quote",
                session_id=sess_id,
                sequence=int((ts - t_start).total_seconds() * 5) + 1,
                symbol="EURUSD",
                source_at=ts,
                bridge_at=ts,
                bid=mid - Decimal("0.00005"),
                ask=mid + Decimal("0.00005"),
            ),
            ts,
            '{"kind":"quote"}',
        )

    _emit_quote(clock_now - timedelta(minutes=16), "1.08480")
    _emit_quote(clock_now - timedelta(minutes=6), "1.08490")
    _emit_quote(clock_now, "1.08537")

    class _ScriptedClient:
        provider = "gemini"
        model = "gemini-4-hydrogen"

        def __init__(self) -> None:
            self.calls = 0

        async def complete_json(self, *, system: str, user: str) -> ModelResponse:
            del system, user
            self.calls += 1
            if self.calls == 1:
                return ModelResponse(
                    content=json.dumps(
                        {
                            "portfolio_action": "HOLD",
                            "target_direction": "flat",
                            "target_weight": "0",
                            "strategy_hypothesis": "fundamental_breakout",
                            "market_bias": "bullish_eur",
                            "market_state_note": "NFP miss, wait pullback 1.08500",
                            "watch_condition": "EUR/USD <= 1.08500",
                            "rationale": "Hold and wait pullback to 1.08500.",
                        }
                    ),
                    model_id="gemini-4-hydrogen",
                    input_tokens=100,
                    output_tokens=50,
                )
            if self.calls == 2:
                raise RuntimeError("transient_network_timeout")
            return ModelResponse(
                content=json.dumps(
                    {
                        "portfolio_action": "SET_TARGET",
                        "target_direction": "long",
                        "target_weight": "0.10",
                        "strategy_hypothesis": "fundamental_breakout",
                        "market_bias": "bullish_eur",
                        "market_state_note": "Pullback triggered, go long",
                        "watch_condition": None,
                        "rationale": "Triggered <= 1.08500 cleanly.",
                    }
                ),
                model_id="gemini-4-hydrogen",
                input_tokens=120,
                output_tokens=60,
            )

    risk_pol = RiskPolicy.pepperstone_razor_200(max_quote_age_ms=8000)
    exit_pol = ProtectiveExitPolicy.pepperstone_razor_200(max_quote_age_ms=8000)
    state_store = SQLiteRuntimeStore(shd_db)
    ledger = SQLiteShadowLedger(
        shd_db,
        initial_cash_usd=Decimal("163.82"),
        exit_policy=exit_pol,
        clock=lambda: clock_now,
    )
    mem = SQLiteThesisMemory(mem_db, clock=lambda: clock_now, allow_targets=True)
    agent = SinglePassTradingAgent(
        client=_ScriptedClient(),
        clock=lambda: clock_now,
        max_position_weight=Decimal("0.20"),
    )
    rt = IntradayEventRuntime(
        memory=mem,
        portfolio_state=ledger,
        market_provider=lambda as_of: build_market_snapshot(qstore, as_of, basis="live_poll"),
        agent=agent,
        risk_engine=DeterministicHardRiskEngine(policy=risk_pol, clock=lambda: clock_now),
        shadow_executor=ledger,
        state_store=state_store,
        clock=lambda: clock_now,
    )
    runner = ShadowRunner(
        runtime=rt,
        ledger=ledger,
        quote_store=qstore,
        quote_bridge_dir=bridge_dir,  # multi-session 12h rotating bridge!
        strict_window_coverage=True,
        review_policy=ReviewPolicy(
            enabled=True,
            cooldown_seconds=10.0,
            max_reviews_per_thesis=5,
            max_total_review_calls=10,
        ),
        clock=lambda: clock_now,
    )
    try:
        # Continuous mode (_run_duration_seconds is None) must NOT block at 13:40Z even with <1h left in 12h file
        assert runner._active_stop_reason(clock_now) is None

        ev_nfp = Event(
            event_id="investinglive:news:nfp:471ba8:r4",
            source="investinglive_news",
            source_type="news",
            source_reference="https://investinglive.com/nfp",
            source_timestamp=clock_now,
            received_timestamp=clock_now,
            raw_text="[INVESTINGLIVE] US November non-farm payrolls -6K vs +90K expected",
        )
        res0 = asyncio.run(rt.run_cycle(ev_nfp))
        assert res0.status == "no_target"

        # 13:42:10Z (only 2m03s later, still inside the last hour of the 12h bridge file!): price dips to 1.08460
        clock_now = datetime(2026, 12, 4, 13, 42, 10, tzinfo=UTC)
        _emit_quote(clock_now, "1.08460")
        res_fail = asyncio.run(runner.step_reviews())
        assert len(res_fail) == 1
        assert res_fail[0].status == "reasoning_failed"
        # Failed review MUST release dedup_key so watchline is not permanently burned!
        assert not state_store.has_review_dedup_key(
            "market-state-watch-card:r1:price:EUR/USD <= 1.08500"
        )

        # After 10s cooldown (13:42:25Z), watchline retries cleanly without IntegrityError and opens LONG!
        clock_now = datetime(2026, 12, 4, 13, 42, 25, tzinfo=UTC)
        _emit_quote(clock_now, "1.08455")
        res_ok = asyncio.run(runner.step_reviews())
        assert len(res_ok) == 1
        assert res_ok[0].status in ("shadow_recorded", "completed")

        out_snap = tmp_path / "snapshot.json"
        export_dashboard_snapshot(
            output_path=out_snap,
            shadow_db=shd_db,
            memory_db=mem_db,
            quotes_db=q_db,
        )
        snap = json.loads(out_snap.read_text(encoding="utf-8"))
        ok_dec = next(
            d for d in snap["decisions"] if d["event_id"] == res_ok[0].event_id
        )
        assert ok_dec["timestamp"].startswith("2026-12-04T13:42:25")
        assert ok_dec["receipt_to_decision_ms"] == 0
    finally:
        qstore.close()
        ledger.close()
        state_store.close()


def test_pre_nfp_preview_ignored_and_watchline_review_fulfillment_not_penalized_as_misses(
    tmp_path: Path,
) -> None:
    """13:13Z pre-NFP preview is not blamed for 13:30Z NFP, and origin_event_id review entry exempts originating HOLD."""
    base_time = datetime(2026, 12, 4, 13, 0, tzinfo=UTC)
    evo_db = tmp_path / "evolution.sqlite"
    active_json = tmp_path / "active_strategy.json"
    shd_db = tmp_path / "shadow-ledger.sqlite"

    # Build quotes: flat 1.0803 until 13:30Z (min=90 from 12:00Z start), then +35p NFP rally!
    q_db = _make_quotes_db_with_move(
        tmp_path / "live-quotes.sqlite",
        start=base_time - timedelta(hours=1),
        bars_count=420,
        move_start_min=90,  # 13:30Z!
        move_pips_total=35.0,
    )

    store = SQLiteEvolutionStore(evo_db)
    store.ensure_baseline(base_time)
    cand = StrategyProfile(
        version_id="cand-1",
        parent_version_id="v5.0",
        created_at=base_time + timedelta(minutes=1),
        status="promoted",
        summary_zh="v5.1 live profile",
        max_same_direction_chase_5m_pips=Decimal("4.8"),
    )
    v51 = store.promote_candidate(
        cand,
        now=base_time + timedelta(minutes=1),
        incumbent_score=-2.0,
        candidate_score=1.0,
        capture_rate=0.5,
    )
    save_active_strategy_atomic(active_json, v51)
    store.close()

    # 1) 13:13Z pre-NFP preview article -> IGNORE_EVENT (17m BEFORE 13:30Z NFP!)
    _seed_runtime_event(
        shd_db,
        event_id="investinglive:news:locked-and-loaded-nfp-preview:5025b3:r1",
        ts=base_time + timedelta(minutes=13),
        headline="Locked and loaded for the November edition of non-farm payrolls",
        action="IGNORE_EVENT",
        direction="flat",
    )
    # 2) 13:31Z actual NFP release :r1 -> HOLD (armed watchline)
    _seed_runtime_event(
        shd_db,
        event_id="investinglive:news:us-november-nfp:471ba8:r1",
        ts=base_time + timedelta(minutes=31),
        headline="US November non-farm payrolls -6K vs +90K expected",
        action="HOLD",
        direction="flat",
    )
    # 3) 14:25Z (54m later, > 1800s wave_dedup_window!) internal_review linked via origin_event_id -> SET_TARGET LONG
    _seed_runtime_event(
        shd_db,
        event_id="internal_review:fce83d42-watchline",
        ts=base_time + timedelta(minutes=85),
        headline="[INTERNAL STATEFUL REVIEW] origin_event_id=investinglive:news:us-november-nfp:471ba8:r1\nUS November non-farm payrolls",
        action="SET_TARGET",
        direction="long",
    )

    res = asyncio.run(
        run_evolution_tick(
            evolution_db=evo_db,
            active_strategy_path=active_json,
            shadow_db=shd_db,
            quotes_db=q_db,
            maturity_seconds=14400,
            clock=lambda: base_time + timedelta(hours=6),
        )
    )
    # Must NOT roll back v5.1!
    assert res["active_version_after"] == "v5.1"
    assert res["outcome"] != "rolled_back"

    store = SQLiteEvolutionStore(evo_db)
    try:
        scored = {
            str(r["event_id"]): dict(r)
            for r in store.db.execute("SELECT * FROM scored_events").fetchall()
        }
        assert (
            scored["investinglive:news:locked-and-loaded-nfp-preview:5025b3:r1"]["reward_regime"]
            == "neutral_flat"
        )
        assert (
            scored["investinglive:news:locked-and-loaded-nfp-preview:5025b3:r1"]["reward_score"]
            == 0.0
        )
        assert (
            scored["investinglive:news:us-november-nfp:471ba8:r1"]["reward_regime"]
            == "watchline_fulfilled_by_review"
        )
        assert scored["investinglive:news:us-november-nfp:471ba8:r1"]["reward_score"] == 0.0
        assert (
            scored["internal_review:fce83d42-watchline"]["reward_regime"] == "active_entry"
        )
    finally:
        store.close()
