"""Unit tests for offline XAUUSD Stage A quantitative lab and Arena scoring helpers."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from eventlens.xauusd_lab import (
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
