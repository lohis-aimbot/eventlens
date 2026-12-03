"""Unit tests for offline XAUUSD Stage A quantitative lab and Arena scoring helpers."""

from __future__ import annotations

import ast
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from eventlens.xauusd_lab import (
    XAUUSD_LAB_BUILD,
    build_xauusd_bars,
    build_xauusd_lab_bundle,
    build_xauusd_v5_system_prompt,
    check_xauusd_v5_risk_pass,
    classify_xauusd_catalyst,
    compute_xauusd_equity_sizing,
    evaluate_xauusd_dual_track,
    resolve_xauusd_exit_templates,
    score_xauusd_arena_decisions,
    simulate_xauusd_watchline_entry,
)


def _sample_xau_m1_bars(start: datetime, count: int = 360) -> list[dict[str, object]]:
    bars: list[dict[str, object]] = []
    px = 3600.0
    for i in range(count):
        ts = start + timedelta(minutes=i)
        # Sharp +$45 rally starting at minute 60 for 40 minutes
        if 60 <= i < 100:
            delta = 1.15
        elif 100 <= i < 140:
            delta = -0.10
        else:
            delta = 0.05 if i % 2 == 0 else -0.05
        o = round(px, 2)
        c = round(px + delta, 2)
        h = round(max(o, c) + 0.45, 2)
        lo = round(min(o, c) - 0.35, 2)
        bars.append(
            {
                "timestamp": ts.isoformat().replace("+00:00", "Z"),
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": 250,
            }
        )
        px = c
    return bars


def test_classify_xauusd_catalyst_keeps_gold_drivers_and_drops_noise() -> None:
    ok, cat, _ = classify_xauusd_catalyst(
        title="Iran says supertanker sank after Hormuz mine strike",
        provider="investinglive",
        eurusd_filter_reason="no_eurusd_macro_relevance",
    )
    assert ok is True and cat == "geopolitics_gold_flow"

    ok, cat, _ = classify_xauusd_catalyst(
        title="US November CPI +2.8% vs +3.0% expected; core slows",
        provider="investinglive",
    )
    assert ok is True and cat == "us_macro_fed"

    ok, cat, _ = classify_xauusd_catalyst(
        title="Dallas Fed November manufacturing index 6.8 vs 13.4 prior",
        provider="investinglive",
    )
    assert ok is True and cat == "us_macro_fed"

    ok, cat, _ = classify_xauusd_catalyst(
        title="Gold set for $3.3bn of index fund buying in January",
        provider="investinglive",
        eurusd_filter_reason="no_eurusd_macro_relevance",
    )
    assert ok is True and cat == "geopolitics_gold_flow"

    # European/non-US CBs, single stocks, wraps, analyst views, previews, and county stats are rejected
    for bad_title, bad_prov, bad_fr in (
        ("Eurozone November preliminary CPI +3.7% vs +3.9% y/y expected", "investinglive", None),
        ("Christine Lagarde: Hearing of the Committee on Economic Affairs", "ecb", None),
        ("Switzerland Q3 GDP -0.1% vs +0.2% q/q expected", "investinglive", None),
        (
            "WTI crude oil settles at $86.41, up 4.87%. Can buyers carry it to $89?",
            "investinglive",
            None,
        ),
        ("US 10-year yield tops 5%. European stocks close higher.", "investinglive", None),
        ("HSBC flags $3,400 as gold's next big test", "investinglive", None),
        ("US PCE preview: inflation seen near 3.8%", "investinglive", None),
        ("Nvidia stock plunges after hours", "investinglive", "no_eurusd_macro_relevance"),
        ("Gold chart of the day: Buyers find their feet", "investinglive", None),
        ("investingLive European session wrap: equities mixed", "investinglive", None),
        ("GDP by County and Personal Income by County, 2025", "us_bea", None),
        ("US CPI Schedule", "forexfactory", "unreleased_calendar_schedule"),
        ("US Initial Jobless Claims", "investinglive", "baseline_no_eurusd_macro_relevance"),
    ):
        bad_ok, _, _ = classify_xauusd_catalyst(
            title=bad_title,
            provider=bad_prov,
            eurusd_filter_reason=bad_fr,
        )
        assert bad_ok is False, bad_title


def test_xauusd_guardrails_and_equity_sizing() -> None:
    # Live vertical spike (+12 USD in 5m, still rising +3 USD in 1m) -> blocked
    ok, rsn = check_xauusd_v5_risk_pass(
        side="long",
        c1m_usd=3.0,
        c5m_usd=12.0,
        c240m_usd=10.0,
        current_mid=3650.0,
        high_15m=3651.0,
        low_15m=3635.0,
    )
    assert ok is False and rsn == "chase_5m_move_exceeds_limit"

    # Pullback entry (-3.5 USD dip in 1m, 7.0 USD below 15m high vs +10 USD 5m) -> exempt & approved
    ok, rsn = check_xauusd_v5_risk_pass(
        side="long",
        c1m_usd=-3.5,
        c5m_usd=10.0,
        c240m_usd=10.0,
        current_mid=3645.0,
        high_15m=3652.0,
        low_15m=3632.0,
    )
    assert ok is True and rsn == "approved"

    # Extreme 4h countertrend (-50 USD vs long) -> blocked
    ok, rsn = check_xauusd_v5_risk_pass(
        side="long",
        c1m_usd=0.0,
        c5m_usd=1.0,
        c240m_usd=-50.0,
        current_mid=3600.0,
        high_15m=3605.0,
        low_15m=3595.0,
    )
    assert ok is False and rsn == "extreme_htf_4h_countertrend_blocked"

    templates = resolve_xauusd_exit_templates(h1_atr_usd=18.0)
    sizing = compute_xauusd_equity_sizing(templates, current_equity_usd=167.04)
    t2 = next(r for r in sizing if r["template"] == "T2_mid_swing")
    assert t2["sl_usd"] == 18.0
    assert t2["tp_usd"] == 36.0
    assert t2["min_lot_risk_usd"] == pytest.approx(18.18)
    assert t2["min_equity_at_2pct_risk_usd"] >= 900.0
    assert "T2_mid_swing" in build_xauusd_v5_system_prompt(18.0)


def test_build_xauusd_lab_bundle_and_arena_scoring() -> None:
    start = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)  # overlap session
    raw_bars = _sample_xau_m1_bars(start, count=360)
    agg = build_xauusd_bars(raw_bars)
    assert len(agg["bars_m1"]) == 360
    assert agg["volatility_summary"]["price_max_usd"] > 3640.0

    ev_ts = int((start + timedelta(minutes=60)).timestamp())
    eur_mock = {
        "window": {
            "first_iso": start.isoformat(),
            "last_iso": (start + timedelta(hours=6)).isoformat(),
        },
        "session_stats": {},
        "algo_markers": [],
        "trades": [],
        "events": [
            {
                "event_uid": "investinglive:news:iran-hormuz:abc:r1",
                "t": ev_ts,
                "iso": (start + timedelta(minutes=60)).isoformat(),
                "provider": "investinglive",
                "title": "Iran reports Hormuz shipping strike, gold jumps on safe-haven bid",
                "snippet": "Middle East escalation lifts spot gold.",
                "filter_reason": "no_eurusd_macro_relevance",
                "runtime_state": "filtered_out",
            },
            {
                "event_uid": "investinglive:news:nvidia-noise:xyz:r1",
                "t": ev_ts + 120,
                "iso": (start + timedelta(minutes=62)).isoformat(),
                "provider": "investinglive",
                "title": "Nvidia stock plunges after hours",
                "snippet": "Single stock noise.",
                "filter_reason": "no_eurusd_macro_relevance",
                "runtime_state": "filtered_out",
            },
        ],
    }
    bundle = build_xauusd_lab_bundle(raw_m1_bars=raw_bars, eurusd_chart_lab=eur_mock)
    assert len(bundle["events"]) == 1
    ev = bundle["events"][0]
    assert ev["category"] == "geopolitics_gold_flow"
    assert ev["qualified_setup"] is True
    assert ev["post_15m_usd"] > 10.0
    assert "t2_watchline_sim" in ev

    scored = score_xauusd_arena_decisions(decisions=[{**ev, "action": "BUY", "side": "long"}])
    assert scored["entries"] == 1
    assert scored["win_rate_pct"] == 100.0
    assert scored["realized_r"] > 1.0
    assert scored["by_session"]["overlap"]["entries"] == 1
    assert scored["by_catalyst_group"]["geopolitics_gold_flow"]["entries"] == 1
    assert scored["total_events"] == 1
    assert scored["ok_calls"] == 1
    assert scored["api_errors"] == 0


def test_watchline_pullback_fill_and_dual_track_evaluation() -> None:
    start = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    # Build bars: +$12 surge into minute 60, -$5 pullback at minute 63, then +$45 rally
    bars = []
    px = 3600.0
    for i in range(240):
        ts = start + timedelta(minutes=i)
        if 55 <= i <= 60:
            delta = 2.0
        elif 61 <= i <= 64:
            delta = -1.8
        elif 65 <= i < 115:
            delta = 1.0
        else:
            delta = 0.0
        o = round(px, 2)
        c = round(px + delta, 2)
        h = round(max(o, c) + 0.3, 2)
        lo = round(min(o, c) - 0.3, 2)
        bars.append(
            {
                "timestamp": ts.isoformat().replace("+00:00", "Z"),
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": 100,
            }
        )
        px = c

    agg = build_xauusd_bars(bars)
    ev_ts = int((start + timedelta(minutes=60)).timestamp())
    wl_sim = simulate_xauusd_watchline_entry(
        agg["bars_m1"], ev_ts, "long", pre_5m_usd=12.0, h1_atr_usd=18.0
    )
    assert wl_sim["filled"] is True
    assert wl_sim["wait_min"] <= 10
    assert wl_sim["r_net"] > 1.5

    raw_dec = {
        "t": ev_ts,
        "iso": (start + timedelta(minutes=60)).isoformat(),
        "event_uid": "ev:ism:1",
        "session": "overlap",
        "category": "us_macro_fed",
        "provider": "investinglive",
        "title": "US ISM PMI miss",
        "qualified_setup": True,
        "qualified_tier": 2,
        "anchor_mid": 3612.0,
        "h15m": 3612.5,
        "l15m": 3600.0,
        "pre_1m_usd": 2.4,
        "pre_5m_usd": 12.0,
        "pre_60m_usd": 12.0,
        "pre_240m_usd": 12.0,
        "post_15m_usd": 10.0,
        "post_60m_usd": 40.0,
        "raw_action": "BUY",
        "confidence": 0.9,
        "rationale": "Weak ISM boosts Gold",
        "t2_sim": {
            "long": {
                "available": True,
                "sl_pips": 18.0,
                "mfe_pips": 40.0,
                "mae_pips": 6.0,
                "r_net": 1.8,
                "net_usd": 32.0,
                "exit_reason": "take_profit",
            },
            "short": None,
        },
        "t2_watchline_sim": {"long": wl_sim, "short": {"available": True, "filled": False}},
    }
    dual = evaluate_xauusd_dual_track(raw_decisions=[raw_dec], oos_split_ts=ev_ts + 3600)
    # Track 1 (Market-Only) rejects stretched chase_5m (+$12)
    assert dual["market_only"]["entries"] == 0
    # Track 2 (Market + 45m Watchline) fills on the 3-minute pullback and wins!
    assert dual["market_plus_watchline"]["entries"] == 1
    assert dual["market_plus_watchline"]["watchline_entries"] == 1
    assert dual["market_plus_watchline"]["watchline_stats"]["filled_within_45m"] == 1
    assert dual["market_plus_watchline"]["realized_r"] > 1.5
    assert dual["market_plus_watchline"]["by_period"]["first_half_us_data"]["entries"] == 1
    assert len(dual["decision_rows"]) == 1
    assert dual["decision_rows"][0]["watchline_channel"] == "watchline_45m"


def test_score_xauusd_arena_handles_api_errors_and_long_short_actions() -> None:
    assert XAUUSD_LAB_BUILD == "xauusd-lab-v2.0"
    base_sim = {
        "long": {
            "available": True,
            "sl_pips": 16.0,
            "mfe_pips": 32.0,
            "mae_pips": 2.0,
            "r_net": 1.5,
            "net_usd": 24.0,
            "exit_reason": "take_profit",
        },
        "short": {
            "available": True,
            "sl_pips": 16.0,
            "mfe_pips": 1.0,
            "mae_pips": 16.0,
            "r_net": -1.0,
            "net_usd": -16.2,
            "exit_reason": "stop_loss",
        },
    }
    decisions = [
        # Normalized LONG without explicit side -> derives long
        {
            "t": 1_763_640_000,
            "event_uid": "ev:long",
            "session": "overlap",
            "category": "us_macro_fed",
            "qualified_setup": True,
            "qualified_tier": 2,
            "action": "LONG",
            "side": None,
            "t2_sim": base_sim,
        },
        # Separated by > 30m so wave dedup keeps both clusters distinct
        {
            "t": 1_763_643_600,
            "event_uid": "ev:short",
            "session": "late_ny",
            "category": "geopolitics_war",
            "qualified_setup": False,
            "qualified_tier": None,
            "action": "SHORT",
            "t2_sim": base_sim,
        },
        {
            "t": 1_763_647_200,
            "event_uid": "ev:err",
            "session": "asian",
            "category": "global_cb_macro",
            "qualified_setup": False,
            "qualified_tier": None,
            "action": "API_ERROR",
            "side": None,
            "t2_sim": base_sim,
        },
    ]
    scored = score_xauusd_arena_decisions(decisions=decisions)
    assert scored["total_events"] == 3
    assert scored["ok_calls"] == 2
    assert scored["api_errors"] == 1
    assert scored["entries"] == 2
    assert scored["win_rate_pct"] == 50.0
    assert scored["realized_r"] == pytest.approx(0.5)
    assert scored["by_session"]["overlap"]["entries"] == 1
    assert scored["by_session"]["late_ny"]["entries"] == 1

    all_err = score_xauusd_arena_decisions(decisions=[decisions[2]])
    assert all_err["total_events"] == 1
    assert all_err["ok_calls"] == 0
    assert all_err["api_errors"] == 1
    assert all_err["win_rate_pct"] is None


def test_xauusd_notebook_structure_privacy_and_json_parser() -> None:
    nb_path = Path(__file__).resolve().parents[1] / "notebooks" / "stage_a_xauusd_lab.ipynb"
    raw_nb = nb_path.read_text(encoding="utf-8")
    assert "/Users/" not in raw_nb

    nb = json.loads(raw_nb)
    assert nb["nbformat"] == 4
    code_cells = [c for c in nb["cells"] if c.get("cell_type") == "code"]
    assert len(code_cells) == 6
    cell1_src = "".join(code_cells[0]["source"])
    assert "xauusd-stage-a-v2.0" in cell1_src
    # Guard against dotted find_spec("eventlens.xauusd_lab") crashing on fresh Colab runtimes
    assert "def _has_module(" in cell1_src
    assert 'find_spec("eventlens.xauusd_lab")' not in cell1_src
    assert "import httpx" in "".join(code_cells[-1]["source"])
    assert "xauusd_v2_arena_summary.json" in "".join(code_cells[-1]["source"])

    # Extract and test Section 6's _parse_json_reply directly without Colab/matplotlib deps
    sec6_src = "".join(code_cells[-1]["source"])
    tree = ast.parse(sec6_src)
    fn_nodes = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_parse_json_reply"
    ]
    assert len(fn_nodes) == 1
    ns: dict[str, Any] = {"json": json, "re": re}
    exec(compile(ast.Module(body=fn_nodes, type_ignores=[]), str(nb_path), "exec"), ns)
    parse_fn = ns["_parse_json_reply"]

    assert parse_fn('{"action": "BUY", "rationale": "Fed cut"}')["action"] == "BUY"
    assert parse_fn('```json\n{"action": "SELL", "confidence": 0.9}\n```')["action"] == "SELL"
    assert parse_fn('[{"action": "BUY", "rationale": "list"}]')["action"] == "BUY"
    prose_res = parse_fn(
        'Here is the decision:\n{"action": "HOLD", "rationale": "noise"}\nDone {ignored}.'
    )
    assert prose_res == {"action": "HOLD", "rationale": "noise"}

    with pytest.raises(ValueError):
        parse_fn("not json at all")
    with pytest.raises(ValueError):
        parse_fn("[]")
