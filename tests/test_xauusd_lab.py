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
    resolve_xauusd_exit_templates,
    score_xauusd_arena_decisions,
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
    assert ok is True and cat == "geopolitics_war"

    ok, cat, _ = classify_xauusd_catalyst(
        title="US November CPI +2.8% vs +3.0% expected; core slows",
        provider="investinglive",
    )
    assert ok is True and cat == "us_macro_fed"

    ok, cat, _ = classify_xauusd_catalyst(
        title="Gold set for $3.3bn of index fund buying in January",
        provider="investinglive",
        eurusd_filter_reason="no_eurusd_macro_relevance",
    )
    assert ok is True and cat == "gold_metals_flow"

    # Single stocks, technical wraps, unreleased calendar, and county stats are rejected
    for bad_title, bad_fr in (
        ("Nvidia stock plunges after hours", "no_eurusd_macro_relevance"),
        ("Gold price analysis: sellers test 200-hour moving average", None),
        ("investingLive European session wrap: equities mixed", None),
        ("GDP by County and Personal Income by County, 2025", None),
        ("US CPI Schedule", "unreleased_calendar_schedule"),
    ):
        bad_ok, _, _ = classify_xauusd_catalyst(
            title=bad_title,
            provider="investinglive",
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
    assert ev["category"] == "geopolitics_war"
    assert ev["qualified_setup"] is True
    assert ev["post_15m_usd"] > 10.0

    scored = score_xauusd_arena_decisions(decisions=[{**ev, "action": "BUY", "side": "long"}])
    assert scored["entries"] == 1
    assert scored["win_rate_pct"] == 100.0
    assert scored["realized_r"] > 1.0
    assert scored["by_session"]["overlap"]["entries"] == 1
    assert scored["total_events"] == 1
    assert scored["ok_calls"] == 1
    assert scored["api_errors"] == 0


def test_score_xauusd_arena_handles_api_errors_and_long_short_actions() -> None:
    assert XAUUSD_LAB_BUILD == "xauusd-lab-v1.2"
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
    assert "xauusd-stage-a-v1.4" in cell1_src
    # Guard against dotted find_spec("eventlens.xauusd_lab") crashing on fresh Colab runtimes
    assert "def _has_module(" in cell1_src
    assert 'find_spec("eventlens.xauusd_lab")' not in cell1_src
    assert "import httpx" in "".join(code_cells[-1]["source"])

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
