"""Unit tests for 1-year XAUUSD Tier-1 US macro backtest & $162.82 survival engine."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from eventlens.xauusd_1yr_lab import (
    XAUUSD_1YR_BUILD,
    build_sl_tier_specs,
    build_xauusd_1yr_bundle,
    build_xauusd_1yr_system_prompt,
    classify_numeric_surprise_rule,
    evaluate_xauusd_1yr_three_way,
)


def _synthetic_macro_window_bars(
    release_dt: datetime, *, post_step: float = -0.6
) -> list[dict[str, object]]:
    bars: list[dict[str, object]] = []
    px = 4100.0
    start = release_dt - timedelta(hours=4, minutes=30)
    for i in range(600):
        ts = start + timedelta(minutes=i)
        if ts >= release_dt and ts < release_dt + timedelta(minutes=45):
            delta = post_step
        else:
            delta = 0.02 if i % 2 == 0 else -0.02
        o = round(px, 2)
        c = round(px + delta, 2)
        h = round(max(o, c) + 0.25, 2)
        lo = round(min(o, c) - 0.25, 2)
        bars.append(
            {
                "timestamp": ts.isoformat().replace("+00:00", "Z"),
                "open": o,
                "high": h,
                "low": lo,
                "close": c,
                "volume": 200,
            }
        )
        px = c
    return bars


def test_numeric_surprise_rule_handles_hawkish_dovish_and_conflicting() -> None:
    assert XAUUSD_1YR_BUILD == "xauusd-1yr-v1.1"
    assert len(build_sl_tier_specs()) == 5
    assert "XAU/USD" in build_xauusd_1yr_system_prompt()

    # Hot CPI -> SELL Gold
    res = classify_numeric_surprise_rule(
        [{"title": "Core Inflation Rate MoM", "actual": 0.4, "forecast": 0.2, "previous": 0.2}]
    )
    assert res["action"] == "SELL" and res["side"] == "short"

    # Weak NFP + higher Unemployment -> BUY Gold
    res = classify_numeric_surprise_rule(
        [
            {"title": "Non Farm Payrolls", "actual": 90, "forecast": 160, "previous": 150},
            {"title": "Unemployment Rate", "actual": 4.4, "forecast": 4.2, "previous": 4.2},
        ]
    )
    assert res["action"] == "BUY" and res["side"] == "long"

    # Conflicting NFP strong (+3) vs Unemployment jump (+2) -> HOLD
    res = classify_numeric_surprise_rule(
        [
            {"title": "Non Farm Payrolls", "actual": 220, "forecast": 150, "previous": 140},
            {"title": "Unemployment Rate", "actual": 4.5, "forecast": 4.2, "previous": 4.2},
        ]
    )
    assert res["action"] == "HOLD" and res["reason"] == "conflicting_simultaneous_prints"


def test_build_1yr_bundle_and_three_way_survival() -> None:
    dt1 = datetime(2026, 2, 12, 13, 30, tzinfo=UTC)  # Bull H1
    dt2 = datetime(2026, 10, 14, 13, 30, tzinfo=UTC)  # Correction H2
    raw_bars = _synthetic_macro_window_bars(dt1, post_step=-0.65) + _synthetic_macro_window_bars(
        dt2, post_step=0.65
    )
    macro_bundles = [
        {
            "t": int(dt1.timestamp()),
            "iso": dt1.isoformat().replace("+00:00", "Z"),
            "indicators": [
                {
                    "title": "Core Inflation Rate MoM",
                    "actual": 0.4,
                    "forecast": 0.2,
                    "previous": 0.2,
                }
            ],
        },
        {
            "t": int(dt2.timestamp()),
            "iso": dt2.isoformat().replace("+00:00", "Z"),
            "indicators": [
                {"title": "Non Farm Payrolls", "actual": 60, "forecast": 150, "previous": 140}
            ],
        },
    ]

    bundle = build_xauusd_1yr_bundle(
        raw_m1_bars=raw_bars, macro_bundles=macro_bundles, initial_equity_usd=162.82
    )
    assert bundle["window"]["total_macro_events"] == 2
    assert bundle["window"]["bull_h1_events"] == 1
    assert bundle["window"]["correction_h2_events"] == 1
    assert len(bundle["baseline_a_matrix"]) == 15  # 3 delays (d1m/d2m/d3m) x 5 SL tiers

    # Regression guard for 1-minute bar-open causal alignment:
    # pre_5m_usd must NOT leak the release-bar move (-0.65 / +0.65), while react_1m_usd captures it!
    ev_cpi, ev_nfp = bundle["events"]
    assert abs(ev_cpi["pre_5m_usd"]) <= 0.1
    assert ev_cpi["react_1m_usd"] == pytest.approx(-0.65, abs=0.05)
    assert ev_cpi["pullback_m2_usd"] == pytest.approx(-0.65, abs=0.05)
    assert abs(ev_nfp["pre_5m_usd"]) <= 0.1
    assert ev_nfp["react_1m_usd"] == pytest.approx(0.65, abs=0.05)

    gem_raw = [
        {"raw_action": "SELL", "confidence": 0.85, "rationale": "Hot core CPI"},
        {"raw_action": "BUY", "confidence": 0.88, "rationale": "Big NFP miss"},
    ]
    pk = evaluate_xauusd_1yr_three_way(
        events=bundle["events"], gemini_raw_decisions=gem_raw, initial_equity_usd=162.82
    )
    # Track B trades both CPI & NFP; Track C excludes structurally mean-reverting NFP!
    best_std = pk["best_primary_by_track"]["TrackB_Gemini4_Standard"]["summary"]
    best_sniper = pk["best_primary_by_track"]["TrackC_Gemini4_Sniper_162"]["summary"]
    assert best_std["trades"] == 2
    assert best_std["win_rate_pct"] == 100.0
    assert best_std["bull_h1_pnl_usd"] > 0.0
    assert best_std["corr_h2_pnl_usd"] > 0.0
    assert best_sniper["trades"] == 1
    assert best_sniper["win_rate_pct"] == 100.0
    assert best_sniper["final_equity_usd"] > 162.82
    assert best_sniper["survived_100_floor"] is True
    assert best_sniper["return_pct"] == pytest.approx(
        round(best_sniper["net_pnl_usd"] / 162.82 * 100.0, 1)
    )


def test_1yr_colab_notebook_structure_and_privacy() -> None:
    nb_path = Path(__file__).resolve().parents[1] / "notebooks" / "stage_a_xauusd_1yr_lab.ipynb"
    raw = nb_path.read_text(encoding="utf-8")
    assert "/Users/" not in raw
    nb = json.loads(raw)
    assert nb["nbformat"] == 4
    code_cells = [c for c in nb["cells"] if c.get("cell_type") == "code"]
    assert len(code_cells) == 4
    cell1 = "".join(code_cells[0]["source"])
    assert "xauusd-1yr-stage-a-v1.1" in cell1
    assert "def _has_module(" in cell1
    assert 'find_spec("eventlens.xauusd_1yr_lab")' not in cell1
    assert "pullback_m2_usd" in "".join(code_cells[-1]["source"])
    assert "xauusd_1yr_arena_summary.json" in "".join(code_cells[-1]["source"])
