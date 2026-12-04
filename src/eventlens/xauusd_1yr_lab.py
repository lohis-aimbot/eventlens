"""Offline 1-year XAUUSD Tier-1 US macro backtest & small-account ($162.82) survival engine.

Strictly read-only / offline research module: never touches live EUR/USD runtime, risk,
or auto-evolution state. Uses exact bar-open causal alignment (`anchor_mid = bar[t0].open`,
zero release-bar leakage into pre-event windows) and simulates truthful wall-clock delayed
post-release execution (`d1m`=+60s, `d2m`=+120s primary, `d3m`=+180s) with widened event
Bid/Ask spread ($0.35) + Razor commission ($0.07/oz) across 5 stop-loss tiers.
"""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .dashboard import sanitize_and_verify_snapshot
from .research_lab import _price_at_timestamp
from .xauusd_lab import (
    XAUUSD_PEPPERSTONE_SPECS,
    XauExitTemplateSpec,
    _simulate_xau_exit_spec,
    build_xauusd_bars,
)

XAUUSD_1YR_SCHEMA_VERSION = "xauusd-1yr-macro-v1.1"
XAUUSD_1YR_BUILD = "xauusd-1yr-v1.1"

DEFAULT_EVENT_SPREAD_USD = 0.35
DEFAULT_COMMISSION_ROUNDTRIP_USD = float(
    XAUUSD_PEPPERSTONE_SPECS["razor_commission_roundtrip_usd_per_oz"]
)
DEFAULT_SMALL_EQUITY_USD = 162.82
SL_TIERS_USD: tuple[float, ...] = (6.0, 8.0, 10.0, 12.0, 16.0)
DELAY_OPTIONS_MIN: tuple[int, ...] = (1, 2, 3)
PRIMARY_DELAY_KEY = "d2m"
REGIME_SPLIT_ISO = "2026-07-01T00:00:00Z"
REGIME_SPLIT_TS = int(datetime(2026, 7, 1, 0, 0, tzinfo=UTC).timestamp())
WHIPSAW_EXCLUDE_TITLES: frozenset[str] = frozenset(
    {
        "Non Farm Payrolls",
        "Retail Sales MoM",
        "Retail Sales Ex Autos MoM",
    }
)


@dataclass(frozen=True)
class IndicatorRuleSpec:
    """Macro polarity for Gold: hawkish_usd_sign=+1 means higher actual => SELL Gold."""

    hawkish_usd_sign: int  # +1: higher actual -> USD up -> Gold SELL; -1: higher actual -> Gold BUY
    min_surprise: float
    weight: int


# Deterministic Tier-1 US macro polarity map for Baseline A ($0 numeric rule)
US_INDICATOR_POLARITY: dict[str, IndicatorRuleSpec] = {
    "Non Farm Payrolls": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=15.0, weight=3),
    "Unemployment Rate": IndicatorRuleSpec(hawkish_usd_sign=-1, min_surprise=0.09, weight=2),
    "Core Inflation Rate MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.08, weight=3),
    "Inflation Rate MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.08, weight=2),
    "Core Inflation Rate YoY": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.09, weight=2),
    "Inflation Rate YoY": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.09, weight=2),
    "Core PCE Price Index MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.08, weight=3),
    "PCE Price Index MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.08, weight=2),
    "PCE Price Index YoY": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.09, weight=2),
    "PPI MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.14, weight=2),
    "Core PPI MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.14, weight=2),
    "ISM Manufacturing PMI": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.45, weight=3),
    "ISM Services PMI": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.45, weight=3),
    "Retail Sales MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.19, weight=2),
    "Retail Sales Ex Autos MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.19, weight=2),
    "GDP Growth Rate QoQ Adv": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.24, weight=3),
    "GDP Growth Rate QoQ 2nd Est": IndicatorRuleSpec(
        hawkish_usd_sign=1, min_surprise=0.24, weight=2
    ),
    "GDP Growth Rate QoQ Final": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.24, weight=2),
    "ADP Employment Change": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=15.0, weight=2),
    "JOLTs Job Openings": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.14, weight=2),
    "CB Consumer Confidence": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=2.0, weight=2),
    "Michigan Consumer Sentiment Prel": IndicatorRuleSpec(
        hawkish_usd_sign=1, min_surprise=1.4, weight=2
    ),
    "Durable Goods Orders MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.45, weight=1),
    "Personal Income MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.15, weight=1),
    "Personal Spending MoM": IndicatorRuleSpec(hawkish_usd_sign=1, min_surprise=0.15, weight=1),
    "Initial Jobless Claims": IndicatorRuleSpec(hawkish_usd_sign=-1, min_surprise=6.0, weight=2),
}


def build_sl_tier_specs(
    sl_tiers_usd: tuple[float, ...] = SL_TIERS_USD,
) -> tuple[XauExitTemplateSpec, ...]:
    """Build 5 stop-loss templates ($6/$8/$10/$12/$16) with 2:1 R:R and trailing profit lock."""
    specs: list[XauExitTemplateSpec] = []
    for sl in sl_tiers_usd:
        sl_v = round(float(sl), 1)
        hold_min = 120 if sl_v <= 8.0 else (180 if sl_v <= 10.0 else 240)
        specs.append(
            XauExitTemplateSpec(
                name=f"SL_{int(sl_v)}",
                sl_usd=sl_v,
                tp_usd=round(sl_v * 2.0, 1),
                trail_act_usd=round(sl_v * 0.78, 1),
                trail_dist_usd=round(sl_v * 0.44, 1),
                max_hold_min=hold_min,
            )
        )
    return tuple(specs)


def classify_numeric_surprise_rule(indicators: list[dict[str, Any]]) -> dict[str, Any]:
    """Baseline A ($0 pure rule): derive BUY/SELL/HOLD from actual vs. forecast consensus."""
    buy_weight = 0
    sell_weight = 0
    details: list[str] = []

    for ind in indicators:
        title = str(ind.get("title") or "").strip()
        actual = ind.get("actual")
        forecast = ind.get("forecast")
        previous = ind.get("previous")
        if actual is None:
            continue

        if title in ("Interest Rate", "Fed Interest Rate Decision"):
            if previous is not None:
                diff_rate = float(actual) - float(previous)
                if diff_rate >= 0.20:
                    sell_weight += 3
                    details.append(f"FOMC hike ({actual}% vs {previous}%)->SELL")
                elif diff_rate <= -0.20:
                    buy_weight += 3
                    details.append(f"FOMC cut ({actual}% vs {previous}%)->BUY")
                else:
                    details.append(f"FOMC hold ({actual}%)")
            continue

        rule = US_INDICATOR_POLARITY.get(title)
        if rule is None or forecast is None:
            continue
        diff = float(actual) - float(forecast)
        if abs(diff) < rule.min_surprise:
            details.append(f"{title} inline ({actual} vs {forecast})")
            continue
        # gold_sign = +1 => BUY Gold, -1 => SELL Gold
        gold_sign = -rule.hawkish_usd_sign if diff > 0 else rule.hawkish_usd_sign
        if gold_sign > 0:
            buy_weight += rule.weight
            details.append(f"{title} ({actual} vs {forecast})->BUY")
        else:
            sell_weight += rule.weight
            details.append(f"{title} ({actual} vs {forecast})->SELL")

    if buy_weight > 0 and sell_weight > 0:
        # Conflicting simultaneous prints (e.g. strong NFP + higher Unemployment)
        if max(buy_weight, sell_weight) < min(buy_weight, sell_weight) * 2:
            return {
                "action": "HOLD",
                "side": None,
                "reason": "conflicting_simultaneous_prints",
                "buy_weight": buy_weight,
                "sell_weight": sell_weight,
                "summary": "; ".join(details),
            }
    if buy_weight > sell_weight and buy_weight >= 2:
        return {
            "action": "BUY",
            "side": "long",
            "reason": "dovish_us_surprise",
            "buy_weight": buy_weight,
            "sell_weight": sell_weight,
            "summary": "; ".join(details),
        }
    if sell_weight > buy_weight and sell_weight >= 2:
        return {
            "action": "SELL",
            "side": "short",
            "reason": "hawkish_us_surprise",
            "buy_weight": buy_weight,
            "sell_weight": sell_weight,
            "summary": "; ".join(details),
        }
    return {
        "action": "HOLD",
        "side": None,
        "reason": "inline_or_weak_surprise",
        "buy_weight": buy_weight,
        "sell_weight": sell_weight,
        "summary": "; ".join(details),
    }


def _bar_close(bar: dict[str, Any] | None) -> float | None:
    if bar is None:
        return None
    return round(float(bar["c"]), 2)


def _bar_open(bar: dict[str, Any] | None) -> float | None:
    if bar is None:
        return None
    return round(float(bar["o"]), 2)


def _calc_pre_atr_15m(
    bars_m1: list[dict[str, Any]],
    m1_ts: list[int],
    release_ts: int,
    *,
    n_blocks: int = 12,
) -> float | None:
    """Compute strictly causal pre-release 15m ATR (bars strictly prior to release_ts)."""
    idx_end = bisect_left(m1_ts, release_ts)
    if idx_end < n_blocks * 15:
        return None
    if release_ts - m1_ts[idx_end - n_blocks * 15] > 6 * 3600:
        return None
    ranges: list[float] = []
    for block in range(n_blocks):
        seg = bars_m1[idx_end - (block + 1) * 15 : idx_end - block * 15]
        ranges.append(max(float(x["h"]) for x in seg) - min(float(x["l"]) for x in seg))
    return round(sum(ranges) / len(ranges), 2)


def simulate_event_delay_grid(
    bars_m1: list[dict[str, Any]],
    m1_ts: list[int],
    release_ts: int,
    *,
    event_spread_usd: float = DEFAULT_EVENT_SPREAD_USD,
    commission_roundtrip_usd: float = DEFAULT_COMMISSION_ROUNDTRIP_USD,
    sl_tiers_usd: tuple[float, ...] = SL_TIERS_USD,
    delays_min: tuple[int, ...] = DELAY_OPTIONS_MIN,
) -> dict[str, Any]:
    """Compute strictly causal pre-release trajectory + truthful +1m/+2m/+3m Bid/Ask sims.

    cTrader M1 bars are timestamped by bar OPEN time (e.g. `12:30:00Z` covers `12:30:00..12:30:59`,
    so `bar[t0].o` is exact price at `t0+0s` before the print, `bar[t0].c` is `t0+60s` (`d1m`),
    `bar[t0+60].c` is `t0+120s` (`d2m`), and `bar[t0+120].c` is `t0+180s` (`d3m`)).
    """
    release_bar = _price_at_timestamp(bars_m1, m1_ts, release_ts, tolerance_sec=60)
    if release_bar is None:
        return {"available": False}

    # Exact pre-release price at t0+0s (bar open) => zero leakage of the release candle
    anchor_mid = float(release_bar["o"])
    p_5m = _bar_open(_price_at_timestamp(bars_m1, m1_ts, release_ts - 300, tolerance_sec=180))
    p_15m = _bar_open(_price_at_timestamp(bars_m1, m1_ts, release_ts - 900, tolerance_sec=300))
    p_60m = _bar_open(_price_at_timestamp(bars_m1, m1_ts, release_ts - 3600, tolerance_sec=600))
    p_240m = _bar_open(_price_at_timestamp(bars_m1, m1_ts, release_ts - 14400, tolerance_sec=1200))
    pre_atr_15m = _calc_pre_atr_15m(bars_m1, m1_ts, release_ts, n_blocks=12)

    # True post-release checkpoints:
    #   +1m (t0+60s)  = close of bar[t0]
    #   +2m (t0+120s) = close of bar[t0+60]
    #   +15m / +60m   = close of bar[t0+14m] / bar[t0+59m]
    m1_close = _bar_close(release_bar)
    m2_bar = _price_at_timestamp(bars_m1, m1_ts, release_ts + 60, tolerance_sec=60)
    m2_close = _bar_close(m2_bar)
    post_15m_bar = _price_at_timestamp(bars_m1, m1_ts, release_ts + 14 * 60, tolerance_sec=300)
    post_60m_bar = _price_at_timestamp(bars_m1, m1_ts, release_ts + 59 * 60, tolerance_sec=600)

    def _delta(end_v: float | None, start_v: float | None) -> float | None:
        if end_v is None or start_v is None:
            return None
        return round(end_v - start_v, 2)

    templates = build_sl_tier_specs(sl_tiers_usd)
    half_sp = event_spread_usd / 2.0
    delay_sims: dict[str, dict[str, dict[str, Any]]] = {}

    for d_min in delays_min:
        d_key = f"d{d_min}m"
        # Entry at exact wall-clock t0 + d_min*60 == close of bar starting at t0 + (d_min-1)*60
        entry_bar_ts = release_ts + (d_min - 1) * 60
        entry_bar = _price_at_timestamp(bars_m1, m1_ts, entry_bar_ts, tolerance_sec=120)
        if entry_bar is None:
            continue
        entry_mid = float(entry_bar["c"])
        start_idx = bisect_left(m1_ts, int(entry_bar["t"]) + 60)
        per_sl: dict[str, dict[str, Any]] = {}
        for tmpl in templates:
            long_px = round(entry_mid + half_sp, 2)
            short_px = round(entry_mid - half_sp, 2)
            sim_l = _simulate_xau_exit_spec(
                bars_m1,
                m1_ts,
                entry_bar,
                long_px,
                start_idx,
                "long",
                tmpl,
                commission_roundtrip_usd,
            )
            sim_s = _simulate_xau_exit_spec(
                bars_m1,
                m1_ts,
                entry_bar,
                short_px,
                start_idx,
                "short",
                tmpl,
                commission_roundtrip_usd,
            )
            per_sl[tmpl.name] = {"long": sim_l, "short": sim_s}
        delay_sims[d_key] = per_sl

    return {
        "available": bool(delay_sims),
        "anchor_mid": round(anchor_mid, 2),
        "pre_atr_15m_usd": pre_atr_15m,
        "pre_5m_usd": _delta(anchor_mid, p_5m),
        "pre_15m_usd": _delta(anchor_mid, p_15m),
        "pre_60m_usd": _delta(anchor_mid, p_60m),
        "pre_240m_usd": _delta(anchor_mid, p_240m),
        "react_1m_usd": _delta(m1_close, anchor_mid),
        "pullback_m2_usd": _delta(m2_close, m1_close),
        "react_2m_usd": _delta(m2_close, anchor_mid),
        "post_15m_usd": _delta(_bar_close(post_15m_bar), anchor_mid),
        "post_60m_usd": _delta(_bar_close(post_60m_bar), anchor_mid),
        "delay_sims": delay_sims,
    }


def classify_gold_regime(ts: int) -> str:
    """Split the 1-year study into H1 bull rally vs. H2 correction/chop regime."""
    return "bull_h1_2026" if ts < REGIME_SPLIT_TS else "correction_h2_2026"


def build_xauusd_1yr_bundle(
    *,
    raw_m1_bars: list[dict[str, Any]],
    macro_bundles: list[dict[str, Any]],
    event_spread_usd: float = DEFAULT_EVENT_SPREAD_USD,
    commission_roundtrip_usd: float = DEFAULT_COMMISSION_ROUNDTRIP_USD,
    initial_equity_usd: float = DEFAULT_SMALL_EQUITY_USD,
) -> dict[str, Any]:
    """Assemble complete sanitized 1-year XAUUSD Tier-1 macro dataset & Baseline A survival stats."""
    agg = build_xauusd_bars(raw_m1_bars, spread_usd=event_spread_usd)
    bars_m1 = agg["bars_m1"]
    m1_ts = [int(b["t"]) for b in bars_m1]

    events: list[dict[str, Any]] = []
    skipped_no_bars = 0
    for idx, b in enumerate(sorted(macro_bundles, key=lambda x: int(x["t"]))):
        t_ev = int(b["t"])
        iso = str(b["iso"])
        indicators = list(b.get("indicators") or [])
        grid = simulate_event_delay_grid(
            bars_m1,
            m1_ts,
            t_ev,
            event_spread_usd=event_spread_usd,
            commission_roundtrip_usd=commission_roundtrip_usd,
        )
        if not grid.get("available"):
            skipped_no_bars += 1
            continue
        rule = classify_numeric_surprise_rule(indicators)
        headline = " | ".join(
            f"{ind['title']}: {ind['actual']} vs {ind['forecast']} (prev {ind.get('previous')})"
            for ind in indicators
        )
        events.append(
            {
                "event_id": f"us-macro-1yr-{idx + 1:03d}-{t_ev}",
                "t": t_ev,
                "iso": iso,
                "month": iso[:7],
                "regime": classify_gold_regime(t_ev),
                "headline": headline,
                "indicators": indicators,
                "anchor_mid": grid["anchor_mid"],
                "pre_atr_15m_usd": grid["pre_atr_15m_usd"],
                "pre_5m_usd": grid["pre_5m_usd"],
                "pre_15m_usd": grid["pre_15m_usd"],
                "pre_60m_usd": grid["pre_60m_usd"],
                "pre_240m_usd": grid["pre_240m_usd"],
                "react_1m_usd": grid["react_1m_usd"],
                "pullback_m2_usd": grid["pullback_m2_usd"],
                "react_2m_usd": grid["react_2m_usd"],
                "post_15m_usd": grid["post_15m_usd"],
                "post_60m_usd": grid["post_60m_usd"],
                "rule_action": rule["action"],
                "rule_side": rule["side"],
                "rule_reason": rule["reason"],
                "rule_summary": rule["summary"],
                "delay_sims": grid["delay_sims"],
            }
        )

    templates = build_sl_tier_specs()
    baseline_matrix: list[dict[str, Any]] = []
    for d_min in DELAY_OPTIONS_MIN:
        d_key = f"d{d_min}m"
        for tmpl in templates:
            surv = simulate_small_account_survival(
                events=events,
                decisions=[
                    {"action": e["rule_action"], "side": e["rule_side"], "confidence": 1.0}
                    for e in events
                ],
                delay_key=d_key,
                sl_name=tmpl.name,
                initial_equity_usd=initial_equity_usd,
            )
            baseline_matrix.append(
                {
                    "track": "Baseline_A_Numeric_Rule",
                    "delay": d_key,
                    "sl_tier": tmpl.name,
                    "sl_usd": tmpl.sl_usd,
                    "tp_usd": tmpl.tp_usd,
                    **{k: v for k, v in surv.items() if k != "equity_curve"},
                }
            )

    payload: dict[str, Any] = {
        "schema_version": XAUUSD_1YR_SCHEMA_VERSION,
        "lab_build": XAUUSD_1YR_BUILD,
        "generated_at": datetime.now(UTC).isoformat(),
        "specs": {
            **XAUUSD_PEPPERSTONE_SPECS,
            "event_spread_usd": event_spread_usd,
            "total_event_friction_usd": round(event_spread_usd + commission_roundtrip_usd, 2),
        },
        "window": {
            "first_iso": events[0]["iso"] if events else None,
            "last_iso": events[-1]["iso"] if events else None,
            "regime_split_iso": REGIME_SPLIT_ISO,
            "m1_bars_loaded": len(bars_m1),
            "total_macro_events": len(events),
            "skipped_no_bars": skipped_no_bars,
            "bull_h1_events": sum(1 for e in events if e["regime"] == "bull_h1_2026"),
            "correction_h2_events": sum(1 for e in events if e["regime"] == "correction_h2_2026"),
        },
        "sl_templates": [
            {
                "name": t.name,
                "sl_usd": t.sl_usd,
                "tp_usd": t.tp_usd,
                "trail_act_usd": t.trail_act_usd,
                "trail_dist_usd": t.trail_dist_usd,
                "max_hold_min": t.max_hold_min,
            }
            for t in templates
        ],
        "baseline_a_matrix": baseline_matrix,
        "events": events,
    }
    sanitize_and_verify_snapshot(payload, indent=None)
    return payload


def simulate_small_account_survival(
    *,
    events: list[dict[str, Any]],
    decisions: list[dict[str, Any]],
    delay_key: str = "d1m",
    sl_name: str = "SL_10",
    initial_equity_usd: float = DEFAULT_SMALL_EQUITY_USD,
    min_lot_oz: float = 1.0,
) -> dict[str, Any]:
    """Simulate chronological 0.01-lot ($1/oz) compounding & drawdown survival from $162.82."""
    equity = float(initial_equity_usd)
    peak_eq = equity
    min_eq = equity
    max_dd_usd = 0.0
    max_dd_pct = 0.0
    cur_consec_loss = 0
    max_consec_loss = 0

    trades = 0
    wins = 0
    gross_win = 0.0
    gross_loss = 0.0
    total_r = 0.0

    by_regime: dict[str, dict[str, Any]] = {
        "bull_h1_2026": {"trades": 0, "wins": 0, "pnl_usd": 0.0, "total_r": 0.0},
        "correction_h2_2026": {"trades": 0, "wins": 0, "pnl_usd": 0.0, "total_r": 0.0},
    }
    by_side: dict[str, dict[str, Any]] = {
        "long": {"trades": 0, "wins": 0, "pnl_usd": 0.0, "total_r": 0.0},
        "short": {"trades": 0, "wins": 0, "pnl_usd": 0.0, "total_r": 0.0},
    }
    curve: list[dict[str, Any]] = [
        {"iso": events[0]["iso"] if events else "", "equity": round(equity, 2), "pnl": 0.0}
    ]

    for ev, dec in zip(events, decisions, strict=False):
        act = str(dec.get("action") or "HOLD").strip().upper()
        if act == "LONG":
            act = "BUY"
        elif act == "SHORT":
            act = "SELL"
        if act not in ("BUY", "SELL"):
            continue
        side = "long" if act == "BUY" else "short"
        sim = (((ev.get("delay_sims") or {}).get(delay_key) or {}).get(sl_name) or {}).get(side)
        if not sim or not sim.get("available"):
            continue

        pnl_usd = round(float(sim["net_usd"]) * min_lot_oz, 2)
        r_net = float(sim["r_net"])
        equity = round(equity + pnl_usd, 2)
        trades += 1
        total_r += r_net

        if pnl_usd > 0.0:
            wins += 1
            gross_win += pnl_usd
            cur_consec_loss = 0
        else:
            gross_loss += abs(pnl_usd)
            cur_consec_loss += 1
            max_consec_loss = max(max_consec_loss, cur_consec_loss)

        peak_eq = max(peak_eq, equity)
        min_eq = min(min_eq, equity)
        dd_usd = peak_eq - equity
        dd_pct = (dd_usd / peak_eq * 100.0) if peak_eq > 0 else 0.0
        max_dd_usd = max(max_dd_usd, dd_usd)
        max_dd_pct = max(max_dd_pct, dd_pct)

        reg = str(ev.get("regime") or "bull_h1_2026")
        if reg in by_regime:
            by_regime[reg]["trades"] += 1
            if pnl_usd > 0:
                by_regime[reg]["wins"] += 1
            by_regime[reg]["pnl_usd"] = round(by_regime[reg]["pnl_usd"] + pnl_usd, 2)
            by_regime[reg]["total_r"] = round(by_regime[reg]["total_r"] + r_net, 3)

        by_side[side]["trades"] += 1
        if pnl_usd > 0:
            by_side[side]["wins"] += 1
        by_side[side]["pnl_usd"] = round(by_side[side]["pnl_usd"] + pnl_usd, 2)
        by_side[side]["total_r"] = round(by_side[side]["total_r"] + r_net, 3)

        curve.append(
            {
                "iso": str(ev.get("iso") or ""),
                "equity": equity,
                "pnl": pnl_usd,
                "r_net": round(r_net, 3),
                "side": side,
                "regime": reg,
                "exit_reason": sim.get("exit_reason"),
            }
        )

    for grp in (by_regime, by_side):
        for st in grp.values():
            st["win_rate_pct"] = (
                round(st["wins"] / st["trades"] * 100.0, 1) if st["trades"] else None
            )

    net_pnl = round(equity - initial_equity_usd, 2)
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)
    return {
        "trades": trades,
        "wins": wins,
        "win_rate_pct": round(wins / trades * 100.0, 1) if trades else None,
        "initial_equity_usd": round(initial_equity_usd, 2),
        "final_equity_usd": round(equity, 2),
        "net_pnl_usd": net_pnl,
        "return_pct": round(net_pnl / max(1.0, initial_equity_usd) * 100.0, 1),
        "total_r": round(total_r, 3),
        "expectancy_r": round(total_r / trades, 3) if trades else 0.0,
        "profit_factor": pf,
        "min_equity_usd": round(min_eq, 2),
        "max_drawdown_usd": round(max_dd_usd, 2),
        "max_drawdown_pct": round(max_dd_pct, 1),
        "max_consec_losses": max_consec_loss,
        "survived_95_floor": bool(min_eq >= 95.0),
        "survived_100_floor": bool(min_eq >= 100.0),
        "bull_h1_pnl_usd": by_regime["bull_h1_2026"]["pnl_usd"],
        "bull_h1_wr_pct": by_regime["bull_h1_2026"]["win_rate_pct"],
        "corr_h2_pnl_usd": by_regime["correction_h2_2026"]["pnl_usd"],
        "corr_h2_wr_pct": by_regime["correction_h2_2026"]["win_rate_pct"],
        "buy_trades": by_side["long"]["trades"],
        "buy_wr_pct": by_side["long"]["win_rate_pct"],
        "buy_pnl_usd": by_side["long"]["pnl_usd"],
        "sell_trades": by_side["short"]["trades"],
        "sell_wr_pct": by_side["short"]["win_rate_pct"],
        "sell_pnl_usd": by_side["short"]["pnl_usd"],
        "equity_curve": curve,
    }


def build_xauusd_1yr_system_prompt() -> str:
    """Render concise US Tier-1 Macro Gold Sniper prompt for 1-year Colab PK (v1.1 exact causal)."""
    return (
        "你是 XAU/USD（现货黄金）美国一级宏观数据日内交易专家（v1.1 精确因果校准版）。"
        "每次你会收到同一时刻公布的美国一级宏观数据（实际值 actual、一致预期 forecast、前值 previous），"
        "以及严格公布前的涨跌幅 `pre_5m/15m/60m/240m`、真实首分钟 `0s→60s` 初始反应 `react_1m_usd` 和真实第 2 分钟 `60s→120s` 回踩 `pullback_m2_usd`（美元/盎司）。"
        "请严格输出一个合法 JSON 对象（不要 Markdown 代码块）：\n"
        '{"action":"BUY|SELL|HOLD","confidence":0.0-1.0,"rationale":"1-2句简体中文，写清核心预期差、多指标是否一致、首分钟反应与4h趋势"}\n\n'
        "核心判断纪律：\n"
        "1. 因果方向：美国通胀（CPI/PCE/PPI）/就业/增长/ISM/零售/信心**显著强于预期**（推高美债实际利率）→ 偏空黄金 `SELL`；"
        "数据**显著弱于预期**或失业率/初请飙升（压低实际利率）→ 偏多黄金 `BUY`。\n"
        "2. 必须输出 `HOLD` 的 3 种情况：\n"
        "   - 核心指标基本符合预期（无实质预期差）；\n"
        "   - 同秒公布的多项重磅指标方向互相打架（例如非农强但失业率飙升）；\n"
        "   - 极端 4h 趋势逆势（`pre_240m_usd <= -$45` 禁逆势 BUY；`pre_240m_usd >= +$45` 禁逆势 SELL），或首分钟 `react_1m_usd` 出现大幅反向证伪。\n"
        "3. `confidence` 校准：单向清晰大意外且首分钟反应同向给 `0.78–0.92`；中等意外给 `0.60–0.75`；犹豫或噪音给 `<= 0.50` 并输出 `HOLD`。"
    )


def _is_whipsaw_excluded_event(ev: dict[str, Any]) -> bool:
    titles = {str(ind.get("title") or "").strip() for ind in (ev.get("indicators") or [])}
    return bool(titles & WHIPSAW_EXCLUDE_TITLES)


def evaluate_xauusd_1yr_three_way(
    *,
    events: list[dict[str, Any]],
    gemini_raw_decisions: list[dict[str, Any]],
    initial_equity_usd: float = DEFAULT_SMALL_EQUITY_USD,
    sniper_min_confidence: float = 0.60,
    primary_delay: str = PRIMARY_DELAY_KEY,
) -> dict[str, Any]:
    """Compare Track A (Numeric Rule), Track B (Gemini Standard), Track C (Gemini Drift Sniper)."""
    templates = build_sl_tier_specs()
    rule_decs = [{"action": e["rule_action"], "side": e["rule_side"]} for e in events]

    gem_std_decs: list[dict[str, Any]] = []
    for ev, gd in zip(events, gemini_raw_decisions, strict=False):
        act = str(gd.get("raw_action") or gd.get("action") or "HOLD").strip().upper()
        if act == "LONG":
            act = "BUY"
        elif act == "SHORT":
            act = "SELL"
        elif act not in ("BUY", "SELL"):
            act = "HOLD"
        c240 = ev.get("pre_240m_usd")
        if act == "BUY" and c240 is not None and float(c240) <= -45.0:
            act = "HOLD"
        elif act == "SELL" and c240 is not None and float(c240) >= 45.0:
            act = "HOLD"
        gem_std_decs.append(
            {
                "action": act,
                "side": "long" if act == "BUY" else ("short" if act == "SELL" else None),
                "confidence": gd.get("confidence"),
            }
        )

    def _sniper_decs() -> list[dict[str, Any]]:
        """Track C (v1.1): exclude 3yr-whipsaw NFP & Retail Sales + moderate conf + 4h cap."""
        out: list[dict[str, Any]] = []
        for ev, std, gd in zip(events, gem_std_decs, gemini_raw_decisions, strict=False):
            act = std["action"]
            conf = float(gd.get("confidence") or 0.0)
            if act not in ("BUY", "SELL") or conf < sniper_min_confidence:
                out.append({"action": "HOLD", "side": None})
                continue
            if _is_whipsaw_excluded_event(ev):
                out.append({"action": "HOLD", "side": None})
                continue
            sgn = 1.0 if act == "BUY" else -1.0
            c240 = ev.get("pre_240m_usd")
            if c240 is not None and (-sgn * float(c240)) >= 35.0:
                out.append({"action": "HOLD", "side": None})
                continue
            out.append({"action": act, "side": std["side"]})
        return out

    sniper_decs = _sniper_decs()
    matrix_rows: list[dict[str, Any]] = []
    best_curves: dict[str, dict[str, Any]] = {}

    for d_min in DELAY_OPTIONS_MIN:
        d_key = f"d{d_min}m"
        for tmpl in templates:
            for track_name, decs in (
                ("TrackA_Numeric_Rule", rule_decs),
                ("TrackB_Gemini4_Standard", gem_std_decs),
                ("TrackC_Gemini4_Sniper_162", sniper_decs),
            ):
                surv = simulate_small_account_survival(
                    events=events,
                    decisions=decs,
                    delay_key=d_key,
                    sl_name=tmpl.name,
                    initial_equity_usd=initial_equity_usd,
                )
                row = {
                    "track": track_name,
                    "delay": d_key,
                    "sl_tier": tmpl.name,
                    "sl_usd": tmpl.sl_usd,
                    "tp_usd": tmpl.tp_usd,
                    **{k: v for k, v in surv.items() if k != "equity_curve"},
                }
                matrix_rows.append(row)
                if d_key == primary_delay:
                    prev_best = best_curves.get(track_name)
                    score_key = (
                        1 if surv["survived_100_floor"] else 0,
                        1 if surv["survived_95_floor"] else 0,
                        surv["final_equity_usd"],
                    )
                    if prev_best is None or score_key > prev_best["_rank"]:
                        best_curves[track_name] = {
                            "_rank": score_key,
                            "sl_tier": tmpl.name,
                            "sl_usd": tmpl.sl_usd,
                            "summary": row,
                            "equity_curve": surv["equity_curve"],
                        }

    for bc in best_curves.values():
        bc.pop("_rank", None)

    return {
        "primary_delay": primary_delay,
        "matrix": matrix_rows,
        "best_primary_by_track": best_curves,
        "best_d1m_by_track": best_curves,
    }
