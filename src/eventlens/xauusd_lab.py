"""Offline XAUUSD (Spot Gold) Stage A quantitative research, attribution, and Arena engine.

Reuses EventLens's exact Net-R scoring, event-cluster/article/wave deduplication,
and causal Bid/Ask exit simulation, scaled empirically to Pepperstone XAUUSD spot
volatility (USD/oz) and contract specifications. Read-only / offline only: never
touches live EUR/USD runtime, risk, or auto-evolution state.
"""

from __future__ import annotations

import re
import statistics
from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .dashboard import sanitize_and_verify_snapshot, sanitize_string
from .quotes import classify_fx_session
from .research_lab import (
    _price_at_timestamp,
    apply_event_cluster_dedup,
    evaluate_anti_turtle_gate,
    is_tradable_qualified_setup,
    score_decision_net_r,
    split_chronological_oos,
)

XAUUSD_LAB_SCHEMA_VERSION = "xauusd-lab-v1"
XAUUSD_LAB_BUILD = "xauusd-lab-v1.2"

# Verified Pepperstone Demo XAUUSD contract specs (from cTrader get_symbol_details)
XAUUSD_PEPPERSTONE_SPECS: dict[str, Any] = {
    "symbol": "XAUUSD",
    "description": "Gold vs US Dollar (Spot Metals)",
    "digits": 2,
    "pip_size": 0.1,  # $0.10 = 1 pip; $1.00 = 10 pips
    "lot_size_oz": 100.0,
    "min_lot": 0.01,
    "min_lot_oz": 1.0,  # 0.01 lot = 1 troy oz ($1 move = $1 PnL)
    "typical_spread_usd": 0.11,
    "razor_commission_roundtrip_usd_per_oz": 0.07,  # ~$7/lot round-trip = $0.07/oz
}

XAUUSD_SESSIONS: tuple[str, ...] = ("asian", "london", "overlap", "late_ny")


@dataclass(frozen=True)
class XauExitTemplateSpec:
    name: str
    sl_usd: float
    tp_usd: float
    trail_act_usd: float | None
    trail_dist_usd: float | None
    max_hold_min: int


@dataclass(frozen=True)
class XauOptimalTierSpec:
    tier: int
    label: str
    min_move_usd: float
    horizon_min: int
    max_mae_usd: float


XAU_OPTIMAL_TIERS: tuple[XauOptimalTierSpec, ...] = (
    XauOptimalTierSpec(
        tier=1, label="T1_scalp", min_move_usd=10.0, horizon_min=30, max_mae_usd=6.0
    ),
    XauOptimalTierSpec(
        tier=2, label="T2_mid_swing", min_move_usd=22.0, horizon_min=120, max_mae_usd=11.0
    ),
    XauOptimalTierSpec(
        tier=3, label="T3_major_trend", min_move_usd=42.0, horizon_min=360, max_mae_usd=16.0
    ),
)

# Gold-calibrated v5 guardrails (empirically scaled ~1.35x USD/oz vs EUR/USD pips)
XAUUSD_V5_GUARDRAILS: dict[str, float] = {
    "max_chase_5m_usd": 7.0,
    "prompt_chase_5m_usd": 6.0,
    "pullback_1m_min_usd": 2.5,
    "pullback_retrace_15m_min_usd": 4.0,
    "pullback_retrace_5m_ratio": 0.35,
    "max_countertrend_4h_usd": 45.0,
    "moderate_countertrend_4h_usd": 22.0,
    "moderate_countertrend_1h_cap_usd": 14.0,
    "min_qualified_60m_usd": 10.0,
    "min_immediate_15m_usd": 5.0,
}

_EXCLUDED_FILTER_REASONS = frozenset(
    {
        "unreleased_calendar_schedule",
        "baseline_snapshot_not_live_arrival",
        "baseline_technical_or_non_macro_category",
        "rapid_revision_cooldown",
        "revision_no_substantive_text_delta",
    }
)

_TECH_OR_NOISE_RE = re.compile(
    r"\b("
    r"technical analysis|technical ceiling|moving average|100-day|200-day|200-hour|"
    r"red box|key ma target|session wrap|it'?s a wrap|weekly outlook|market outlook|"
    r"reader questions|financial literacy|digital euro|gdp by county|"
    r"nvidia|apple|tesla|microsoft|meta|amazon|google|alphabet|warren buffet|"
    r"netflix|walmart|boeing|disney|dow rises|nasdaq|s&p 500 closes|dax and ibex|"
    r"us stocks close|bitcoin|ethereum|solana|xrp|dogecoin|altcoin|crypto|coinbase|"
    r"natural gas storage|travel has gone|"
    r"consumer staple|charting|price analysis: sellers"
    r")\b",
    re.IGNORECASE,
)

_US_MACRO_FED_RE = re.compile(
    r"\b("
    r"fomc|federal reserve|fed'?s|powell|waller|williams|goolsbee|jefferson|bostic|"
    r"kashkari|bowman|cook|barr|daly|hammack|musalem|schmid|mirans?|bessent|"
    r"(?:us|u\.s\.|usa)\s+(?:\w+\s+){0,2}(?:cpi|pce|ppi|gdp|pmi|ism|retail|inflation|jobs|employment|housing|construction)|"
    r"core cpi|core pce|pce|ppi|nonfarm|non-farm|nfp|payroll|adp|"
    r"jolts|job openings|jobless|initial claims|ism manufacturing|ism services|"
    r"s&p global pmi|retail sales|philly fed|empire state|michigan|consumer confidence|"
    r"durable goods|treasury|real yields?|bond yields?|rate hike|rate cut|"
    r"federal budget deficit|fiscal deficit|us dollar|u\.s\. dollar|dxy"
    r")\b",
    re.IGNORECASE,
)

_GEOPOLITICS_WAR_RE = re.compile(
    r"\b("
    r"iran|iranian|hormuz|middle east|israel|gaza|hezbollah|yemen|houthi|red sea|"
    r"russia|russian|ukraine|ukrainian|putin|zelensky|nato|"
    r"tariff|tariffs|trade war|sanction|sanctions|embargo|"
    r"trump|white house|pentagon|military|airstrike|strike|missile|mine strike|"
    r"supertanker|warship|ceasefire|peace talks|nuclear|escalat|de-escalat|"
    r"china-?u\.?s\.?|us-?china|cuba|venezuela|taiwan|geopolit"
    r")\b",
    re.IGNORECASE,
)

_GOLD_METALS_RE = re.compile(
    r"\b("
    r"gold|xau|xauusd|bullion|precious metal|silver|central bank buying|"
    r"gold etf|index fund buying|gold reserve|pboc|shanghai gold|comex"
    r")\b",
    re.IGNORECASE,
)

_ENERGY_INFLATION_RE = re.compile(
    r"\b("
    r"crude oil|oil prices?|brent|wti|opec|oil shock|energy shock|pipeline|"
    r"saudi production|oil supply|shipping"
    r")\b",
    re.IGNORECASE,
)

_GLOBAL_CB_MACRO_RE = re.compile(
    r"\b("
    r"ecb|lagarde|lane|schnabel|de cos|knot|nagel|cipollone|eurozone|german|"
    r"boe|bailey|boj|ueda|pboc|rba|boc|snb|bank of japan|bank of england|"
    r"inflation|cpi|pmi|gdp|central bank|interest rate|yield curve|intervention"
    r")\b",
    re.IGNORECASE,
)


def classify_xauusd_catalyst(
    *,
    title: str,
    snippet: str = "",
    provider: str = "",
    eurusd_filter_reason: str | None = None,
) -> tuple[bool, str, str]:
    """Classify whether a raw news item is an eligible fundamental catalyst for XAUUSD."""
    fr = str(eurusd_filter_reason or "").strip()
    if fr in _EXCLUDED_FILTER_REASONS or fr.startswith("bundled_into:"):
        return False, "excluded", fr or "excluded"

    blob = f"{title} {snippet}".strip()
    if not blob:
        return False, "excluded", "empty_text"
    if _TECH_OR_NOISE_RE.search(title) or _TECH_OR_NOISE_RE.search(blob[:220]):
        # Allow genuine fundamental gold/macro headlines even if snippet mentions a level,
        # unless the headline itself is clearly technical / wrap / stock noise.
        if _TECH_OR_NOISE_RE.search(title):
            return False, "noise", "technical_stock_or_wrap_noise"

    if provider == "fed":
        return True, "us_macro_fed", "official_fed"
    if provider == "us_bea":
        if "county" in title.lower():
            return False, "noise", "lagged_county_stats"
        return True, "us_macro_fed", "official_us_bea"

    if _GEOPOLITICS_WAR_RE.search(blob):
        return True, "geopolitics_war", "geopolitical_or_tariff_catalyst"
    if _US_MACRO_FED_RE.search(blob):
        return True, "us_macro_fed", "us_macro_or_real_yield_catalyst"
    if _GOLD_METALS_RE.search(blob):
        if "analysis:" in title.lower() or "levels" in title.lower() or "ma" in title.lower():
            return False, "noise", "gold_technical_recap"
        return True, "gold_metals_flow", "gold_fundamental_or_flow_catalyst"
    if _ENERGY_INFLATION_RE.search(blob):
        if "analysis:" in title.lower() or "eia weekly" in title.lower():
            return False, "noise", "routine_oil_inventory_or_chart"
        return True, "energy_inflation", "energy_supply_inflation_catalyst"
    if provider == "ecb" or _GLOBAL_CB_MACRO_RE.search(blob):
        if provider == "ecb" and not re.search(
            r"\b(rate|inflation|hike|cut|policy|speech|interview|cpi|tariff|oil|war)\b",
            blob,
            re.IGNORECASE,
        ):
            return False, "noise", "ecb_non_policy_release"
        return True, "global_cb_macro", "global_cb_or_macro_catalyst"

    return False, "noise", "no_xauusd_catalyst"


def resolve_xauusd_exit_templates(h1_atr_usd: float = 18.0) -> tuple[XauExitTemplateSpec, ...]:
    """Resolve 4 volatility-calibrated Gold exit templates (SL/TP/Trail in USD/oz)."""
    atr = max(10.0, min(30.0, float(h1_atr_usd)))
    sl_t1 = round(max(10.0, min(14.0, atr * 0.65)), 1)
    sl_t2 = round(max(15.0, min(20.0, atr * 1.00)), 1)
    sl_t3 = round(max(19.0, min(25.0, atr * 1.25)), 1)
    sl_t4 = round(max(22.0, min(30.0, atr * 1.45)), 1)
    return (
        XauExitTemplateSpec(
            name="T1_scalp",
            sl_usd=sl_t1,
            tp_usd=round(sl_t1 * 1.65, 1),
            trail_act_usd=round(sl_t1 * 0.75, 1),
            trail_dist_usd=round(sl_t1 * 0.38, 1),
            max_hold_min=90,
        ),
        XauExitTemplateSpec(
            name="T2_mid_swing",
            sl_usd=sl_t2,
            tp_usd=round(sl_t2 * 2.00, 1),
            trail_act_usd=round(sl_t2 * 0.78, 1),
            trail_dist_usd=round(sl_t2 * 0.44, 1),
            max_hold_min=240,
        ),
        XauExitTemplateSpec(
            name="T3_trend",
            sl_usd=sl_t3,
            tp_usd=round(sl_t3 * 2.25, 1),
            trail_act_usd=round(sl_t3 * 0.80, 1),
            trail_dist_usd=round(sl_t3 * 0.45, 1),
            max_hold_min=360,
        ),
        XauExitTemplateSpec(
            name="T4_wide",
            sl_usd=sl_t4,
            tp_usd=round(sl_t4 * 2.50, 1),
            trail_act_usd=round(sl_t4 * 0.85, 1),
            trail_dist_usd=round(sl_t4 * 0.46, 1),
            max_hold_min=480,
        ),
    )


def _attach_atr14_usd(bars: list[dict[str, Any]], step_seconds: int) -> None:
    prev_c: float | None = None
    prev_t: int | None = None
    trs: list[float] = []
    for bar in bars:
        h, lo, c = float(bar["h"]), float(bar["l"]), float(bar["c"])
        t = int(bar["t"])
        if prev_c is not None and prev_t is not None and (t - prev_t) <= step_seconds * 4:
            tr = max(h - lo, abs(h - prev_c), abs(lo - prev_c))
        else:
            tr = h - lo
        trs.append(tr)
        if len(trs) > 14:
            trs.pop(0)
        bar["atr14_usd"] = round(sum(trs) / len(trs), 2)
        prev_c, prev_t = c, t


def _rollup_xau_bars(bars_m1: list[dict[str, Any]], step_minutes: int) -> list[dict[str, Any]]:
    step_s = step_minutes * 60
    buckets: dict[int, dict[str, Any]] = {}
    for b in bars_m1:
        bt = (int(b["t"]) // step_s) * step_s
        if bt not in buckets:
            dt = datetime.fromtimestamp(bt, tz=UTC)
            buckets[bt] = {
                "t": bt,
                "iso": dt.isoformat(),
                "o": b["o"],
                "h": b["h"],
                "l": b["l"],
                "c": b["c"],
                "v": int(b.get("v") or 0),
                "s": classify_fx_session(dt),
            }
        else:
            cur = buckets[bt]
            cur["h"] = max(cur["h"], b["h"])
            cur["l"] = min(cur["l"], b["l"])
            cur["c"] = b["c"]
            cur["v"] += int(b.get("v") or 0)
    out = [buckets[k] for k in sorted(buckets)]
    _attach_atr14_usd(out, step_seconds=step_s)
    return out


def build_xauusd_bars(
    raw_m1_bars: list[dict[str, Any]],
    *,
    spread_usd: float = XAUUSD_PEPPERSTONE_SPECS["typical_spread_usd"],
) -> dict[str, Any]:
    """Convert raw Pepperstone cTrader M1 OHLC bars into Bid/Ask M1 + M5/M15/H1 bars & session stats."""
    half_sp = round(float(spread_usd) * 0.5, 4)
    dedup: dict[int, dict[str, Any]] = {}
    for raw in raw_m1_bars:
        ts_str = str(raw["timestamp"])
        dt = datetime.fromisoformat(ts_str.replace("Z", "+00:00")).astimezone(UTC)
        t = int(dt.timestamp())
        o = round(float(raw["open"]), 2)
        h = round(float(raw["high"]), 2)
        lo = round(float(raw["low"]), 2)
        c = round(float(raw["close"]), 2)
        dedup[t] = {
            "t": t,
            "iso": dt.isoformat(),
            "o": o,
            "h": h,
            "l": lo,
            "c": c,
            "bo": round(o - half_sp, 3),
            "bh": round(h - half_sp, 3),
            "bl": round(lo - half_sp, 3),
            "bc": round(c - half_sp, 3),
            "ao": round(o + half_sp, 3),
            "ah": round(h + half_sp, 3),
            "al": round(lo + half_sp, 3),
            "ac": round(c + half_sp, 3),
            "sp_usd": round(float(spread_usd), 2),
            "v": int(raw.get("volume") or 0),
            "s": classify_fx_session(dt),
        }

    bars_m1 = [dedup[k] for k in sorted(dedup)]
    _attach_atr14_usd(bars_m1, step_seconds=60)
    bars_m5 = _rollup_xau_bars(bars_m1, step_minutes=5)
    bars_m15 = _rollup_xau_bars(bars_m1, step_minutes=15)
    bars_h1 = _rollup_xau_bars(bars_m1, step_minutes=60)

    session_stats: dict[str, dict[str, Any]] = {}
    for sess in XAUUSD_SESSIONS:
        s1 = [b for b in bars_m1 if b["s"] == sess]
        s5 = [b for b in bars_m5 if b["s"] == sess]
        sh1 = [b for b in bars_h1 if b["s"] == sess]
        r5 = [round(float(b["h"]) - float(b["l"]), 2) for b in s5]
        rh1 = [round(float(b["h"]) - float(b["l"]), 2) for b in sh1]
        session_stats[sess] = {
            "m1_bars": len(s1),
            "m5_bars": len(s5),
            "h1_bars": len(sh1),
            "avg_spread_usd": round(float(spread_usd), 2),
            "avg_m5_range_usd": round(statistics.mean(r5), 2) if r5 else 0.0,
            "med_m5_range_usd": round(statistics.median(r5), 2) if r5 else 0.0,
            "avg_h1_range_usd": round(statistics.mean(rh1), 2) if rh1 else 0.0,
            "med_h1_range_usd": round(statistics.median(rh1), 2) if rh1 else 0.0,
        }

    all_h1_ranges = [float(b["h"]) - float(b["l"]) for b in bars_h1]
    all_m5_ranges = [float(b["h"]) - float(b["l"]) for b in bars_m5]
    h1_atr_med = round(statistics.median(all_h1_ranges), 2) if all_h1_ranges else 18.0
    m5_med = round(statistics.median(all_m5_ranges), 2) if all_m5_ranges else 4.8

    return {
        "bars_m1": bars_m1,
        "bars_m5": bars_m5,
        "bars_m15": bars_m15,
        "bars_h1": bars_h1,
        "first_iso": bars_m1[0]["iso"] if bars_m1 else None,
        "last_iso": bars_m1[-1]["iso"] if bars_m1 else None,
        "session_stats": session_stats,
        "volatility_summary": {
            "m5_med_range_usd": m5_med,
            "m5_avg_range_usd": round(statistics.mean(all_m5_ranges), 2) if all_m5_ranges else 0.0,
            "h1_med_range_usd": h1_atr_med,
            "h1_avg_range_usd": round(statistics.mean(all_h1_ranges), 2) if all_h1_ranges else 0.0,
            "price_min_usd": round(min(float(b["l"]) for b in bars_m1), 2) if bars_m1 else None,
            "price_max_usd": round(max(float(b["h"]) for b in bars_m1), 2) if bars_m1 else None,
        },
    }


def compute_xauusd_drifts(
    bars_m1: list[dict[str, Any]],
    m1_ts: list[int],
    anchor_ts: int,
) -> dict[str, float | None]:
    """Compute signed XAUUSD price changes (USD/oz) across pre- and post-anchor windows."""
    anchor_bar = _price_at_timestamp(bars_m1, m1_ts, anchor_ts, tolerance_sec=900)
    if anchor_bar is None:
        return {
            "anchor_mid": None,
            "pre_240m_usd": None,
            "pre_60m_usd": None,
            "pre_15m_usd": None,
            "pre_5m_usd": None,
            "pre_1m_usd": None,
            "post_5m_usd": None,
            "post_15m_usd": None,
            "post_30m_usd": None,
            "post_60m_usd": None,
            "post_15m_to_60m_usd": None,
            "post_4h_usd": None,
        }

    p0 = float(anchor_bar["c"])

    def _delta(offset_min: int, tol: int = 600) -> tuple[float | None, float | None]:
        b = _price_at_timestamp(bars_m1, m1_ts, anchor_ts + offset_min * 60, tolerance_sec=tol)
        if b is None:
            return None, None
        pc = float(b["c"])
        if offset_min < 0:
            return round(p0 - pc, 2), pc
        return round(pc - p0, 2), pc

    pre_240, _ = _delta(-240, tol=1800)
    pre_60, _ = _delta(-60, tol=1200)
    pre_15, _ = _delta(-15, tol=480)
    pre_5, _ = _delta(-5, tol=240)
    pre_1, _ = _delta(-1, tol=120)
    post_5, _ = _delta(5, tol=240)
    post_15, p15 = _delta(15, tol=480)
    post_30, _ = _delta(30, tol=600)
    post_60, p60 = _delta(60, tol=900)
    post_4h, _ = _delta(240, tol=1200)
    post_15_to_60 = round(p60 - p15, 2) if p15 is not None and p60 is not None else None

    return {
        "anchor_mid": round(p0, 2),
        "pre_240m_usd": pre_240,
        "pre_60m_usd": pre_60,
        "pre_15m_usd": pre_15,
        "pre_5m_usd": pre_5,
        "pre_1m_usd": pre_1,
        "post_5m_usd": post_5,
        "post_15m_usd": post_15,
        "post_30m_usd": post_30,
        "post_60m_usd": post_60,
        "post_15m_to_60m_usd": post_15_to_60,
        "post_4h_usd": post_4h,
    }


def detect_xauusd_optimal_entries(
    bars_m1: list[dict[str, Any]],
    bars_m5: list[dict[str, Any]],
    *,
    tiers: tuple[XauOptimalTierSpec, ...] = XAU_OPTIMAL_TIERS,
) -> list[dict[str, Any]]:
    """Detect 3-tier causal-forward optimal XAUUSD entries across all 4 sessions."""
    if not bars_m1 or not bars_m5:
        return []
    m1_ts = [int(b["t"]) for b in bars_m1]
    raw_hits: list[dict[str, Any]] = []
    tiers_desc = sorted(tiers, key=lambda sp: sp.tier, reverse=True)

    for b5 in bars_m5:
        t0 = int(b5["t"])
        idx0 = bisect_left(m1_ts, t0)
        if idx0 >= len(bars_m1) or abs(m1_ts[idx0] - t0) > 300:
            continue
        entry_mid = float(bars_m1[idx0]["o"])
        best_hit: dict[str, Any] | None = None

        for spec in tiers_desc:
            end_t = t0 + spec.horizon_min * 60
            idx_end = bisect_right(m1_ts, end_t)
            if idx_end <= idx0 + 2:
                continue
            long_mae, long_mfe, long_ok = 0.0, 0.0, False
            short_mae, short_mfe, short_ok = 0.0, 0.0, False

            for j in range(idx0, idx_end):
                fb = bars_m1[j]
                h_diff = float(fb["h"]) - entry_mid
                l_diff = float(fb["l"]) - entry_mid
                if not long_ok:
                    long_mae = max(long_mae, -l_diff)
                    long_mfe = max(long_mfe, h_diff)
                    if long_mae > spec.max_mae_usd:
                        long_mfe = -1.0
                    elif long_mfe >= spec.min_move_usd:
                        long_ok = True
                if not short_ok:
                    short_mae = max(short_mae, h_diff)
                    short_mfe = max(short_mfe, -l_diff)
                    if short_mae > spec.max_mae_usd:
                        short_mfe = -1.0
                    elif short_mfe >= spec.min_move_usd:
                        short_ok = True
                if long_ok or short_ok:
                    break

            if long_ok or short_ok:
                side = "long" if (long_ok and (not short_ok or long_mfe >= short_mfe)) else "short"
                mfe = round(long_mfe if side == "long" else short_mfe, 2)
                mae = round(long_mae if side == "long" else short_mae, 2)
                best_hit = {
                    "t": t0,
                    "iso": b5["iso"],
                    "session": b5["s"],
                    "side": side,
                    "tier": spec.tier,
                    "tier_label": spec.label,
                    "entry_mid": round(entry_mid, 2),
                    "mfe_usd": mfe,
                    "mae_usd": mae,
                }
                break
        if best_hit is not None:
            raw_hits.append(best_hit)

    # Non-maximum suppression: keep strongest hit per (side, 45m cluster)
    raw_hits.sort(key=lambda h: int(h["t"]))
    kept: list[dict[str, Any]] = []
    for hit in raw_hits:
        if (
            kept
            and kept[-1]["side"] == hit["side"]
            and (int(hit["t"]) - int(kept[-1]["t"])) <= 2700
        ):
            if (int(hit["tier"]), float(hit["mfe_usd"])) > (
                int(kept[-1]["tier"]),
                float(kept[-1]["mfe_usd"]),
            ):
                kept[-1] = hit
        else:
            kept.append(hit)
    return kept


def _simulate_xau_exit_spec(
    bars_m1: list[dict[str, Any]],
    ts_idx: list[int],
    entry_bar: dict[str, Any],
    entry_px: float,
    start_idx: int,
    side: str,
    tmpl: XauExitTemplateSpec,
    commission_roundtrip_usd: float,
) -> dict[str, Any]:
    sign = 1.0 if side == "long" else -1.0
    end_t = int(entry_bar["t"]) + tmpl.max_hold_min * 60
    sl_level = entry_px - tmpl.sl_usd if side == "long" else entry_px + tmpl.sl_usd
    tp_level = entry_px + tmpl.tp_usd if side == "long" else entry_px - tmpl.tp_usd
    trail_stop: float | None = None
    peak_fav_usd = 0.0
    mfe_usd = 0.0
    mae_usd = 0.0
    exit_px: float | None = None
    exit_reason = "timeout"
    hold_min = 0

    idx = start_idx
    last_bar: dict[str, Any] | None = None
    while idx < len(bars_m1) and ts_idx[idx] <= end_t:
        fb = bars_m1[idx]
        last_bar = fb
        hold_min = max(1, (ts_idx[idx] - int(entry_bar["t"])) // 60)
        if side == "long":
            low_exit = float(fb["bl"])
            high_exit = float(fb["bh"])
            eff_stop = max(sl_level, trail_stop) if trail_stop is not None else sl_level
            fav_now = high_exit - entry_px
            adv_now = entry_px - low_exit
            mfe_usd = max(mfe_usd, fav_now)
            mae_usd = max(mae_usd, adv_now)
            if low_exit <= eff_stop:
                exit_px = eff_stop
                exit_reason = (
                    "trailing_stop"
                    if (trail_stop is not None and eff_stop == trail_stop)
                    else "stop_loss"
                )
                break
            if high_exit >= tp_level:
                exit_px = tp_level
                exit_reason = "take_profit"
                break
            if fav_now > peak_fav_usd:
                peak_fav_usd = fav_now
            if (
                tmpl.trail_act_usd is not None
                and tmpl.trail_dist_usd is not None
                and peak_fav_usd >= tmpl.trail_act_usd
            ):
                cand_stop = entry_px + peak_fav_usd - tmpl.trail_dist_usd
                trail_stop = cand_stop if trail_stop is None else max(trail_stop, cand_stop)
        else:
            high_exit = float(fb["ah"])
            low_exit = float(fb["al"])
            eff_stop = min(sl_level, trail_stop) if trail_stop is not None else sl_level
            fav_now = entry_px - low_exit
            adv_now = high_exit - entry_px
            mfe_usd = max(mfe_usd, fav_now)
            mae_usd = max(mae_usd, adv_now)
            if high_exit >= eff_stop:
                exit_px = eff_stop
                exit_reason = (
                    "trailing_stop"
                    if (trail_stop is not None and eff_stop == trail_stop)
                    else "stop_loss"
                )
                break
            if low_exit <= tp_level:
                exit_px = tp_level
                exit_reason = "take_profit"
                break
            if fav_now > peak_fav_usd:
                peak_fav_usd = fav_now
            if (
                tmpl.trail_act_usd is not None
                and tmpl.trail_dist_usd is not None
                and peak_fav_usd >= tmpl.trail_act_usd
            ):
                cand_stop = entry_px - peak_fav_usd + tmpl.trail_dist_usd
                trail_stop = cand_stop if trail_stop is None else min(trail_stop, cand_stop)
        idx += 1

    if exit_px is None:
        if last_bar is None:
            return {"available": False, "template": tmpl.name, "reason": "no_future_bars"}
        exit_px = float(last_bar["bc"]) if side == "long" else float(last_bar["ac"])

    gross_usd = (exit_px - entry_px) * sign
    net_usd = gross_usd - commission_roundtrip_usd
    r_net = net_usd / max(0.1, tmpl.sl_usd)
    return {
        "available": True,
        "template": tmpl.name,
        "side": side,
        "sl_usd": tmpl.sl_usd,
        "tp_usd": tmpl.tp_usd,
        # Aliases so EventLens's shared score_decision_net_r works directly on XAUUSD
        "sl_pips": tmpl.sl_usd,
        "mfe_pips": round(mfe_usd, 2),
        "mae_pips": round(mae_usd, 2),
        "gross_usd": round(gross_usd, 2),
        "net_usd": round(net_usd, 2),
        "r_net": round(r_net, 3),
        "mfe_usd": round(mfe_usd, 2),
        "mae_usd": round(mae_usd, 2),
        "exit_reason": exit_reason,
        "hold_min": hold_min,
    }


def simulate_xauusd_exit_templates(
    bars_m1: list[dict[str, Any]],
    entry_ts: int,
    side: str,
    *,
    h1_atr_usd: float = 18.0,
    commission_roundtrip_usd: float = XAUUSD_PEPPERSTONE_SPECS[
        "razor_commission_roundtrip_usd_per_oz"
    ],
    m1_ts: list[int] | None = None,
) -> dict[str, Any]:
    """Simulate all 4 Gold exit templates causally using M1 Bid/Ask & Razor commissions."""
    if side not in ("long", "short"):
        raise ValueError(f"Unsupported side: {side}")
    ts_idx = m1_ts if m1_ts is not None else [int(b["t"]) for b in bars_m1]
    entry_bar = _price_at_timestamp(bars_m1, ts_idx, entry_ts, tolerance_sec=600)
    templates = resolve_xauusd_exit_templates(h1_atr_usd=h1_atr_usd)
    if entry_bar is None:
        return {"available": False, "templates": {}}
    entry_px = float(entry_bar["ac"]) if side == "long" else float(entry_bar["bc"])
    start_idx = bisect_left(ts_idx, int(entry_bar["t"]) + 60)
    results = {
        tmpl.name: _simulate_xau_exit_spec(
            bars_m1,
            ts_idx,
            entry_bar,
            entry_px,
            start_idx,
            side,
            tmpl,
            commission_roundtrip_usd,
        )
        for tmpl in templates
    }
    return {
        "available": True,
        "entry_t": int(entry_bar["t"]),
        "entry_fill": round(entry_px, 2),
        "templates": results,
    }


def compute_xauusd_equity_sizing(
    templates: tuple[XauExitTemplateSpec, ...],
    *,
    current_equity_usd: float = 167.04,
    spread_usd: float = XAUUSD_PEPPERSTONE_SPECS["typical_spread_usd"],
    commission_roundtrip_usd: float = XAUUSD_PEPPERSTONE_SPECS[
        "razor_commission_roundtrip_usd_per_oz"
    ],
    min_lot_oz: float = XAUUSD_PEPPERSTONE_SPECS["min_lot_oz"],
) -> list[dict[str, Any]]:
    """Compute per-trade USD risk at 0.01 lot (1 oz) and minimum safe account equity."""
    friction = round(float(spread_usd) + float(commission_roundtrip_usd), 2)
    rows: list[dict[str, Any]] = []
    for tmpl in templates:
        risk_usd = round((tmpl.sl_usd + friction) * min_lot_oz, 2)
        rows.append(
            {
                "template": tmpl.name,
                "sl_usd": tmpl.sl_usd,
                "tp_usd": tmpl.tp_usd,
                "rr_ratio": round(tmpl.tp_usd / max(0.1, tmpl.sl_usd), 2),
                "friction_usd_per_oz": friction,
                "friction_pct_of_sl": round(friction / max(0.1, tmpl.sl_usd) * 100.0, 2),
                "min_lot_risk_usd": risk_usd,
                "risk_pct_on_current_equity": round(
                    risk_usd / max(1.0, current_equity_usd) * 100.0, 1
                ),
                "min_equity_at_2pct_risk_usd": round(risk_usd / 0.02, 0),
                "min_equity_at_1pct_risk_usd": round(risk_usd / 0.01, 0),
            }
        )
    return rows


def check_xauusd_v5_risk_pass(
    *,
    side: str,
    c1m_usd: float | None,
    c5m_usd: float | None,
    c240m_usd: float | None,
    current_mid: float | None,
    high_15m: float | None,
    low_15m: float | None,
    max_chase_5m_usd: float = XAUUSD_V5_GUARDRAILS["max_chase_5m_usd"],
    max_countertrend_4h_usd: float = XAUUSD_V5_GUARDRAILS["max_countertrend_4h_usd"],
) -> tuple[bool, str]:
    """Apply Gold-calibrated v5 chase_5m (with pullback exemption) and 4h countertrend guardrails."""
    sgn = 1.0 if side == "long" else -1.0
    if c5m_usd is not None:
        same_dir_5m = sgn * float(c5m_usd)
        if same_dir_5m > max_chase_5m_usd:
            pb_ok = False
            if c1m_usd is not None and current_mid is not None:
                pullback_1m = -sgn * float(c1m_usd)
                ext = low_15m if side == "short" else high_15m
                if ext is not None and pullback_1m >= XAUUSD_V5_GUARDRAILS["pullback_1m_min_usd"]:
                    retrace = (
                        float(current_mid) - float(ext)
                        if side == "short"
                        else float(ext) - float(current_mid)
                    )
                    min_ret = max(
                        XAUUSD_V5_GUARDRAILS["pullback_retrace_15m_min_usd"],
                        same_dir_5m * XAUUSD_V5_GUARDRAILS["pullback_retrace_5m_ratio"],
                    )
                    pb_ok = retrace >= min_ret
            if not pb_ok:
                return False, "chase_5m_move_exceeds_limit"
    if c240m_usd is not None:
        counter_4h = -sgn * float(c240m_usd)
        if counter_4h >= max_countertrend_4h_usd:
            return False, "extreme_htf_4h_countertrend_blocked"
    return True, "approved"


def build_xauusd_v5_system_prompt(h1_atr_usd: float = 18.0) -> str:
    """Render Gold-adapted Strategy v5 system prompt for Colab blind OOS Arena."""
    t2 = resolve_xauusd_exit_templates(h1_atr_usd)[1]
    chase_p = XAUUSD_V5_GUARDRAILS["prompt_chase_5m_usd"]
    htf_hard = XAUUSD_V5_GUARDRAILS["max_countertrend_4h_usd"]
    htf_mod = XAUUSD_V5_GUARDRAILS["moderate_countertrend_4h_usd"]
    htf_1h = XAUUSD_V5_GUARDRAILS["moderate_countertrend_1h_cap_usd"]
    return (
        "你是 XAU/USD（现货黄金）日内宏观与地缘事件交易专家（Strategy v5-XAU）。"
        "每次收到一条原始快讯/宏观数据、含 1m/5m/15m/1h/4h 因果涨跌幅（单位：美元/盎司 USD）的实时盘面轨迹，"
        "请严格输出一个合法 JSON 对象（不要 Markdown 代码块）：\n"
        '{"action":"BUY|SELL|HOLD","confidence":0.0-1.0,"catalyst_type":"us_macro_fed|geopolitics_war|gold_metals_flow|energy_inflation|global_cb_macro|noise",'
        '"rationale":"1-2句简体中文，写清核心催化、1h/4h趋势和防追高判断"}\n\n'
        "黄金核心交易逻辑：\n"
        "1. 有效催化：美国就业/通胀/PMI/GDP预期差、美联储官员讲话与美债实际利率变化、中东/霍尔木兹/俄乌/关税等实质地缘避险升级或缓和、"
        "原油供给冲击引发的通胀预期、全球央行购金/流动性大事件。纯盘面回顾或无新信息的泛泛评论输出 HOLD。\n"
        "2. 因果方向：利空美元/降息预期升温/实际利率下行/地缘战争或关税升级 → 偏多黄金 BUY；"
        "强美国数据/鹰派美联储/实际利率飙升/地缘明显缓和停火 → 偏空黄金 SELL。\n"
        f"3. 4h 趋势护栏与防追高（黄金 ATR 标定）：\n"
        f"   - 极端 4h 趋势硬禁逆势：若 `pre_240m_usd <= -{htf_hard}` 严禁逆势 BUY；若 `pre_240m_usd >= +{htf_hard}` 严禁逆势 SELL。\n"
        f"   - 中等 4h 逆势（`{htf_mod} <= |pre_240m_usd| < {htf_hard}`）：仅当遇到强一级意外且 1h 动量未反方向加速（`|pre_60m_usd| < {htf_1h}`）才允许逆势顺催化出手。\n"
        f"   - 防追高纪律：若事件到达时价格已朝计划方向急走 `>= ${chase_p}`（5m），且 1m 未出现明显反抽（`>= $2.5`），严禁市价追单，输出 HOLD。\n"
        f"4. 出场框架（T2_mid_swing 黄金版）：硬止损 `${t2.sl_usd}`、目标止盈 `${t2.tp_usd}`（2:1 R:R）、"
        f"移动锁盈 `+${t2.trail_act_usd}` 激活回撤 `${t2.trail_dist_usd}`、最长持仓 `4h`。"
    )


def build_xauusd_lab_bundle(
    *,
    raw_m1_bars: list[dict[str, Any]],
    eurusd_chart_lab: dict[str, Any],
    spread_usd: float = XAUUSD_PEPPERSTONE_SPECS["typical_spread_usd"],
    current_equity_usd: float = 167.04,
) -> dict[str, Any]:
    """Build complete sanitized XAUUSD Stage A research bundle aligned with EUR/USD baseline."""
    agg = build_xauusd_bars(raw_m1_bars, spread_usd=spread_usd)
    bars_m1 = agg["bars_m1"]
    bars_m5 = agg["bars_m5"]
    bars_m15 = agg["bars_m15"]
    bars_h1 = agg["bars_h1"]
    m1_ts = [int(b["t"]) for b in bars_m1]
    h1_atr = float(agg["volatility_summary"]["h1_med_range_usd"] or 18.0)
    templates = resolve_xauusd_exit_templates(h1_atr_usd=h1_atr)
    markers = detect_xauusd_optimal_entries(bars_m1, bars_m5)
    marker_ts = [int(m["t"]) for m in markers]

    raw_events = eurusd_chart_lab.get("events", [])
    xau_events: list[dict[str, Any]] = []
    excluded_counts: dict[str, int] = {}
    category_stats: dict[str, dict[str, Any]] = {}
    template_oracle_stats: dict[str, list[dict[str, Any]]] = {t.name: [] for t in templates}

    for ev in raw_events:
        t_ev = int(ev.get("t") or 0)
        if not m1_ts or t_ev < m1_ts[0] or t_ev > m1_ts[-1]:
            continue
        title = sanitize_string(str(ev.get("title") or ""))
        snippet = sanitize_string(str(ev.get("snippet") or ""))
        provider = str(ev.get("provider") or "unknown")
        ok, cat, reason = classify_xauusd_catalyst(
            title=title,
            snippet=snippet,
            provider=provider,
            eurusd_filter_reason=ev.get("filter_reason"),
        )
        if not ok:
            excluded_counts[reason] = excluded_counts.get(reason, 0) + 1
            continue

        drifts = compute_xauusd_drifts(bars_m1, m1_ts, t_ev)
        if drifts["anchor_mid"] is None:
            continue
        # 15m high/low strictly at or before t_ev (causal)
        idx_hi = bisect_right(m1_ts, t_ev)
        idx_lo = bisect_left(m1_ts, t_ev - 900)
        win15 = bars_m1[idx_lo:idx_hi]
        h15 = round(max(float(b["h"]) for b in win15), 2) if win15 else None
        l15 = round(min(float(b["l"]) for b in win15), 2) if win15 else None

        sim_long = simulate_xauusd_exit_templates(
            bars_m1, t_ev, "long", h1_atr_usd=h1_atr, m1_ts=m1_ts
        )
        sim_short = simulate_xauusd_exit_templates(
            bars_m1, t_ev, "short", h1_atr_usd=h1_atr, m1_ts=m1_ts
        )

        matched_tier: int | None = None
        if marker_ts:
            pos = bisect_left(marker_ts, t_ev - 300)
            while pos < len(marker_ts) and marker_ts[pos] <= t_ev + 900:
                mt = int(markers[pos].get("tier") or 1)
                matched_tier = mt if matched_tier is None else max(matched_tier, mt)
                pos += 1

        sess = classify_fx_session(datetime.fromtimestamp(t_ev, tz=UTC))
        t2_long = (sim_long.get("templates") or {}).get("T2_mid_swing")
        t2_short = (sim_short.get("templates") or {}).get("T2_mid_swing")
        qual_ok, qual_tier = is_tradable_qualified_setup(
            sess,
            t2_long,
            t2_short,
            matched_tier=matched_tier,
            allowed_sessions=XAUUSD_SESSIONS,
            min_r_net=0.50,
            immediate_move_60m_pips=drifts["post_60m_usd"],
            immediate_move_15m_pips=drifts["post_15m_usd"],
            min_immediate_15m_pips=XAUUSD_V5_GUARDRAILS["min_immediate_15m_usd"],
        )

        # Record oracle best-side R across all 4 exit templates
        best_by_tmpl: dict[str, dict[str, Any]] = {}
        for tmpl in templates:
            tl = (sim_long.get("templates") or {}).get(tmpl.name)
            ts_e = (sim_short.get("templates") or {}).get(tmpl.name)
            rl = float(tl["r_net"]) if tl and tl.get("available") else None
            rs = float(ts_e["r_net"]) if ts_e and ts_e.get("available") else None
            if rl is not None and rs is not None and tl is not None and ts_e is not None:
                best_side = "long" if rl >= rs else "short"
                best_r = max(rl, rs)
                both_neg = rl < 0.0 and rs < 0.0
                best_row = tl if best_side == "long" else ts_e
                best_by_tmpl[tmpl.name] = {
                    "long_r": rl,
                    "short_r": rs,
                    "best_side": best_side,
                    "best_r": best_r,
                    "both_neg": both_neg,
                }
                template_oracle_stats[tmpl.name].append(
                    {
                        "session": sess,
                        "category": cat,
                        "best_r": best_r,
                        "both_neg": both_neg,
                        "best_net_usd": float(best_row["net_usd"]),
                        "hold_min": int(best_row["hold_min"]),
                        "exit_reason": str(best_row["exit_reason"]),
                    }
                )

        pre15 = abs(float(drifts["pre_15m_usd"] or 0.0))
        post15 = abs(float(drifts["post_15m_usd"] or 0.0))
        post60 = abs(float(drifts["post_60m_usd"] or 0.0))
        front_run = bool(pre15 >= 6.0 and pre15 > post15 * 1.25)

        cs = category_stats.setdefault(
            cat,
            {
                "count": 0,
                "qualified_count": 0,
                "front_run_count": 0,
                "abs_post_15m": [],
                "abs_post_60m": [],
                "t2_best_rs": [],
            },
        )
        cs["count"] += 1
        if qual_ok:
            cs["qualified_count"] += 1
        if front_run:
            cs["front_run_count"] += 1
        if drifts["post_15m_usd"] is not None:
            cs["abs_post_15m"].append(post15)
        if drifts["post_60m_usd"] is not None:
            cs["abs_post_60m"].append(post60)
        if "T2_mid_swing" in best_by_tmpl:
            cs["t2_best_rs"].append(best_by_tmpl["T2_mid_swing"]["best_r"])

        xau_events.append(
            {
                "event_uid": str(ev.get("event_uid") or f"ev-{t_ev}"),
                "t": t_ev,
                "iso": str(ev.get("iso") or ""),
                "session": sess,
                "provider": provider,
                "category": cat,
                "filter_reason_xau": reason,
                "eurusd_runtime_state": ev.get("runtime_state"),
                "eurusd_filter_reason": ev.get("filter_reason"),
                "title": title,
                "snippet": snippet[:320],
                "feed_lag_sec": ev.get("feed_lag_sec"),
                "anchor_mid": drifts["anchor_mid"],
                "h15m": h15,
                "l15m": l15,
                "pre_240m_usd": drifts["pre_240m_usd"],
                "pre_60m_usd": drifts["pre_60m_usd"],
                "pre_15m_usd": drifts["pre_15m_usd"],
                "pre_5m_usd": drifts["pre_5m_usd"],
                "pre_1m_usd": drifts["pre_1m_usd"],
                "post_5m_usd": drifts["post_5m_usd"],
                "post_15m_usd": drifts["post_15m_usd"],
                "post_30m_usd": drifts["post_30m_usd"],
                "post_60m_usd": drifts["post_60m_usd"],
                "post_4h_usd": drifts["post_4h_usd"],
                "front_run_flag": front_run,
                "qualified_setup": qual_ok,
                "qualified_tier": qual_tier,
                "t2_sim": {
                    "long": t2_long,
                    "short": t2_short,
                },
                "templates_summary": best_by_tmpl,
            }
        )

    cat_summary: dict[str, dict[str, Any]] = {}
    for cat, st in sorted(category_stats.items(), key=lambda kv: -kv[1]["count"]):
        cat_summary[cat] = {
            "count": st["count"],
            "qualified_count": st["qualified_count"],
            "qualified_pct": round(st["qualified_count"] / max(1, st["count"]) * 100.0, 1),
            "front_run_pct": round(st["front_run_count"] / max(1, st["count"]) * 100.0, 1),
            "avg_abs_post_15m_usd": round(statistics.mean(st["abs_post_15m"]), 2)
            if st["abs_post_15m"]
            else 0.0,
            "avg_abs_post_60m_usd": round(statistics.mean(st["abs_post_60m"]), 2)
            if st["abs_post_60m"]
            else 0.0,
            "avg_t2_oracle_r": round(statistics.mean(st["t2_best_rs"]), 3)
            if st["t2_best_rs"]
            else 0.0,
        }

    tmpl_matrix: list[dict[str, Any]] = []
    for tmpl in templates:
        rows_t = template_oracle_stats[tmpl.name]
        if not rows_t:
            continue
        pos_hits = sum(1 for r in rows_t if r["best_r"] >= 0.5)
        traps = sum(1 for r in rows_t if r["both_neg"])
        tmpl_matrix.append(
            {
                "template": tmpl.name,
                "sl_usd": tmpl.sl_usd,
                "tp_usd": tmpl.tp_usd,
                "trail_act_usd": tmpl.trail_act_usd,
                "trail_dist_usd": tmpl.trail_dist_usd,
                "max_hold_min": tmpl.max_hold_min,
                "events_tested": len(rows_t),
                "tradable_ge_05r_pct": round(pos_hits / len(rows_t) * 100.0, 1),
                "two_way_trap_pct": round(traps / len(rows_t) * 100.0, 1),
                "oracle_mean_r": round(statistics.mean(r["best_r"] for r in rows_t), 3),
                "oracle_mean_usd": round(statistics.mean(r["best_net_usd"] for r in rows_t), 2),
                "avg_hold_min": round(statistics.mean(r["hold_min"] for r in rows_t), 1),
            }
        )

    # Optimal marker distribution by session & tier
    marker_by_session: dict[str, dict[str, int]] = {
        s: {"T1": 0, "T2": 0, "T3": 0, "total": 0} for s in XAUUSD_SESSIONS
    }
    for m in markers:
        s = str(m["session"])
        if s in marker_by_session:
            marker_by_session[s][f"T{m['tier']}"] += 1
            marker_by_session[s]["total"] += 1

    # Chronological 70/30 OOS split on M5 bars (mirrors EUR/USD chart-lab)
    _, _, oos_split_ts = split_chronological_oos(bars_m5, train_ratio=0.70)

    # Compact EUR/USD comparison baseline pulled straight from eurusd_chart_lab
    eur_markers = eurusd_chart_lab.get("algo_markers", [])
    eur_marker_by_sess: dict[str, int] = {s: 0 for s in XAUUSD_SESSIONS}
    for m in eur_markers:
        s = str(m.get("session") or "")
        if s in eur_marker_by_sess:
            eur_marker_by_sess[s] += 1

    eurusd_comparison = {
        "window": eurusd_chart_lab.get("window", {}),
        "session_stats": eurusd_chart_lab.get("session_stats", {}),
        "optimal_markers_by_session": eur_marker_by_sess,
        "optimal_markers_total": len(eur_markers),
        "live_trades": eurusd_chart_lab.get("trades", []),
        "friction_pct_of_sl": round(0.65 / 14.0 * 100.0, 2),
    }

    payload = {
        "schema_version": XAUUSD_LAB_SCHEMA_VERSION,
        "generated_at": datetime.now(UTC).isoformat(),
        "specs": XAUUSD_PEPPERSTONE_SPECS,
        "guardrails_v5_xau": XAUUSD_V5_GUARDRAILS,
        "window": {
            "first_iso": agg["first_iso"],
            "last_iso": agg["last_iso"],
            "m1_bars": len(bars_m1),
            "m5_bars": len(bars_m5),
            "oos_split_ts": oos_split_ts,
        },
        "volatility_summary": agg["volatility_summary"],
        "session_stats": agg["session_stats"],
        "optimal_markers_by_session": marker_by_session,
        "optimal_markers_total": len(markers),
        "exit_templates": [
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
        "exit_template_matrix": tmpl_matrix,
        "equity_sizing": compute_xauusd_equity_sizing(
            templates,
            current_equity_usd=current_equity_usd,
            spread_usd=spread_usd,
        ),
        "category_attribution": cat_summary,
        "excluded_news_counts": excluded_counts,
        "eurusd_baseline": eurusd_comparison,
        "bars": {
            "m1": bars_m1,
            "m5": bars_m5,
            "m15": bars_m15,
            "h1": bars_h1,
        },
        "algo_markers": markers,
        "events": xau_events,
    }
    # Verify strict secret/path sanitization before returning
    sanitize_and_verify_snapshot(
        {k: v for k, v in payload.items() if k != "bars"},
        indent=None,
    )
    return payload


def score_xauusd_arena_decisions(
    *,
    decisions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Score XAUUSD Arena decisions using EventLens Net-R, 15m/article/30m wave dedup & anti-turtle gate."""
    records: list[dict[str, Any]] = []
    api_errors = 0
    for d in decisions:
        raw_action = str(d.get("action") or "HOLD").strip().upper()
        if raw_action == "LONG":
            norm_action = "BUY"
        elif raw_action == "SHORT":
            norm_action = "SELL"
        else:
            norm_action = raw_action

        if norm_action == "API_ERROR":
            api_errors += 1

        raw_side = d.get("side")
        norm_side: str | None = (
            str(raw_side).strip().lower()
            if isinstance(raw_side, str) and raw_side.strip()
            else None
        )
        if norm_side is None:
            if norm_action == "BUY":
                norm_side = "long"
            elif norm_action == "SELL":
                norm_side = "short"

        t2_sim = d.get("t2_sim") or {}
        sc = score_decision_net_r(
            action=norm_action,
            side=norm_side,
            long_eval=t2_sim.get("long"),
            short_eval=t2_sim.get("short"),
            has_qualified_setup=bool(d.get("qualified_setup")),
            setup_tier=d.get("qualified_tier"),
        )
        records.append(
            {
                "t": int(d["t"]),
                "event_id": str(d["event_uid"]),
                "session": str(d.get("session") or "unknown"),
                "category": str(d.get("category") or "unknown"),
                "score": sc["score"],
                "r_net": sc["r_net"],
                "mae_penalty": sc["mae_penalty"],
                "regime": sc["regime"],
                "has_qualified_setup": bool(d.get("qualified_setup")),
                "best_side": sc.get("best_side"),
                "post_5m_pips": d.get("post_5m_usd"),
                "post_15m_pips": d.get("post_15m_usd"),
            }
        )
    deduped = apply_event_cluster_dedup(
        records,
        cluster_window_sec=300,
        dedup_article_revisions=True,
        wave_dedup_window_sec=1800,
    )
    gate = evaluate_anti_turtle_gate(deduped, min_capture_rate=0.40)
    primaries = [r for r in deduped if r.get("cluster_primary") and r.get("score") is not None]
    entries = [r for r in primaries if r.get("regime") == "active_entry"]
    wins = sum(1 for r in entries if float(r.get("r_net") or 0.0) > 0.0)
    total_score = round(sum(float(r["score"]) for r in primaries), 3)
    realized_r = round(sum(float(r.get("r_net") or 0.0) for r in entries), 3)

    by_session: dict[str, dict[str, Any]] = {}
    for sess in XAUUSD_SESSIONS:
        s_rows = [r for r in primaries if r.get("session") == sess]
        s_ent = [r for r in s_rows if r.get("regime") == "active_entry"]
        s_wins = sum(1 for r in s_ent if float(r.get("r_net") or 0.0) > 0.0)
        s_gate = evaluate_anti_turtle_gate(s_rows, min_capture_rate=0.40)
        by_session[sess] = {
            "clusters": len(s_rows),
            "entries": len(s_ent),
            "win_rate_pct": round(s_wins / len(s_ent) * 100.0, 1) if s_ent else None,
            "realized_r": round(sum(float(r.get("r_net") or 0.0) for r in s_ent), 3),
            "net_r_score": round(sum(float(r["score"]) for r in s_rows), 3),
            "capture_rate": s_gate["capture_rate"],
        }

    ok_calls = len(decisions) - api_errors
    return {
        "total_events": len(decisions),
        "ok_calls": ok_calls,
        "api_errors": api_errors,
        "scored_clusters": len(primaries),
        "entries": len(entries),
        "win_rate_pct": round(wins / len(entries) * 100.0, 1) if entries else None,
        "realized_r": realized_r,
        "total_score": total_score,
        "mean_score": round(total_score / len(primaries), 3) if primaries else 0.0,
        "anti_turtle": gate,
        "by_session": by_session,
        "records": deduped,
    }
