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

XAUUSD_LAB_SCHEMA_VERSION = "xauusd-lab-v2"
XAUUSD_LAB_BUILD = "xauusd-lab-v2.0"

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
XAUUSD_CATALYST_GROUPS: tuple[str, ...] = ("us_macro_fed", "geopolitics_gold_flow")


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
    "watchline_ttl_min": 45.0,
    "watchline_min_retrace_usd": 3.5,
    "watchline_max_retrace_usd": 8.0,
    "watchline_retrace_5m_ratio": 0.40,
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
        "technical_or_non_macro_category",
    }
)

_TECH_OR_NOISE_RE = re.compile(
    r"("
    r"technical|chart of the day|charting|moving average|100-day|200-day|200-hour|key level|key ma|"
    r"wrap|kickstart|what are the main events|economic and event calendar|weekly outlook|market outlook|"
    r"close higher|closes higher|close lower|closes lower|settles at|can buyers|can sellers|"
    r"rebound pauses|extends gains|extends losses|begins to find|finds some footing|holds near|"
    r"caught between|breaks below|breakout|what next\?|what to watch|what i'?m watching|here'?s what|"
    r"weigh on gold|preview:|why markets|what really drives|reader questions|financial literacy|learn |"
    r"says saxo|hsbc flags|goldman|morgan stanley|jpmorgan|bank of america|citigroup|ubs |deutsche bank|analysts|"
    r"nvidia|apple|tesla|microsoft|meta|amazon|google|alphabet|netflix|walmart|boeing|disney|spacex|musk|buffet|"
    r"dow |nasdaq|s&p 500|dax |ibex|us stocks|stock futures|bitcoin|ethereum|solana|xrp|dogecoin|altcoin|crypto|coinbase|"
    r"eur/usd|eurusd|gbp/usd|gbpusd|usd/jpy|usdjpy|aud/usd|audusd|usd/cad|usdcad|nzd/usd|nzdusd|usd/chf|usdchf|indian rupee|"
    r"eurozone|ecb|lagarde|lane|schnabel|de cos|knot|nagel|cipollone|german|germany|france|french|spain|spanish|italy|italian|"
    r"swiss|switzerland|snb|boe|bailey|uk |britain|british|boj|ueda|japan|japanese|tokyo|rba|australia|aussie|boc|canada|canadian|"
    r"outdoor recreation|multinational enterprises|gdp by county|personal income by county|"
    r"underserved communities|future of ai|tokenized markets|opening remarks|tentative schedule|productivity puzzles|"
    r"natural gas storage|eia weekly|crude oil inventories|private inventory survey|blames the election|"
    r"out of public view|icymi:|warsh'?s 2018|travel has gone|digital euro|oil remains supported|oil is caught|oil extends"
    r")",
    re.IGNORECASE,
)

# Track A: Pure US Hard Macro Releases, Fed Monetary Policy & US Treasury Auctions
_US_MACRO_FED_RE = re.compile(
    r"("
    r"\b(?:us|u\.s\.|usa)\s+(?:\w+\s+){0,3}(?:cpi|pce|ppi|gdp|pmi|ism|retail sales|nonfarm|non-farm|nfp|payroll|adp|"
    r"jobless|initial claims|jolts|job openings|durable goods|consumer confidence|michigan|philly fed|empire state|"
    r"housing starts|building permits|new home sales|existing home sales|pending home sales|trade balance|"
    r"industrial production|factory orders|business inventories|treasury sells|treasury auctions?|budget)\b|"
    r"\b(?:core cpi|core pce|us initial jobless claims|us weekly initial|us november|us october|us september|us q3|us q4|"
    r"adp national employment|ism manufacturing|ism services|s&p global us|november usa final|nahb housing|dallas fed)\b|"
    r"\b(?:fomc|minutes of the federal open market|discount rate meetings|"
    r"fed'?s\s+(?:powell|waller|williams|goolsbee|jefferson|bostic|kashkari|bowman|cook|barr|daly|hammack|musalem|schmid|miran|warsh)|"
    r"powell\b|treasury sells \$|high yield of [0-9]|bessent\b)\b"
    r")",
    re.IGNORECASE,
)

# Track B: Hard Geopolitics / War / Tariffs & Central Bank / Physical Gold Flows
_HARD_GEO_GOLD_RE = re.compile(
    r"("
    r"\b(?:iran|iranian|irgc|hormuz|israel|israeli|gaza|hezbollah|houthi|yemen|red sea|ukraine|russia|russian|putin|zelensky|nato)\b"
    r".*\b(?:strike|strikes|airstrike|missile|attack|attacks|blockade|sank|mine|war|warship|ceasefire|peace|deal|talks|nuclear|sanction|sanctions|seize|escalat|retaliat|ultimatum|troops)\b|"
    r"\b(?:strike|strikes|airstrike|missile|attack|blockade|ceasefire|peace|sanction|sanctions)\b"
    r".*\b(?:iran|irgc|hormuz|israel|gaza|ukraine|russia|middle east|gulf|tanker|supertanker)\b|"
    r"\b(?:trump|white house|china|beijing|ustr|commerce department)\b"
    r".*\b(?:tariff|tariffs|trade war|retaliat|embargo|sanction|sanctions|deal with iran|iran)\b|"
    r"\b(?:central bank|pboc|rbi|imf|world gold council|comex|shanghai gold|spdr|gld)\b"
    r".*\b(?:gold|bullion|tonnes?|reserves?|buying|brings.*home)\b|"
    r"\bgold\b.*\b(?:etf|index fund buying|central bank|reserves?|tonnes?|margin hike|margin requirement|comex|shanghai)\b"
    r")",
    re.IGNORECASE,
)


def classify_xauusd_catalyst(
    *,
    title: str,
    snippet: str = "",
    provider: str = "",
    eurusd_filter_reason: str | None = None,
) -> tuple[bool, str, str]:
    """Classify whether a raw news item is a strictly pure Gold-native hard catalyst.

    Excludes 100% of European / non-US central banks, FX crosses, session wraps,
    technical charts, previews, and analyst commentary. Returns only:
    - ``us_macro_fed``: US hard macro data, Fed policy, US Treasury auctions
    - ``geopolitics_gold_flow``: Hard war/tariff shocks & physical/central-bank gold flows
    """
    prov = str(provider or "").strip().lower()
    if prov in ("ecb", "forexfactory", "wallstreetcn"):
        return False, "excluded", f"non_gold_or_backfill_provider:{prov}"

    fr = str(eurusd_filter_reason or "").strip()
    if fr in _EXCLUDED_FILTER_REASONS or fr.startswith(("baseline_", "bundled_into:")):
        return False, "excluded", fr or "excluded"

    clean_title = title.strip()
    if not clean_title:
        return False, "excluded", "empty_text"
    if _TECH_OR_NOISE_RE.search(clean_title):
        return False, "noise", "non_gold_wrap_opinion_or_europe_noise"

    if prov == "fed":
        if re.search(
            r"\b(fomc|minutes|monetary policy|economy|inflation|rate|employment|outlook)\b",
            clean_title,
            re.IGNORECASE,
        ):
            return True, "us_macro_fed", "official_fed_policy"
        return False, "noise", "fed_non_policy_speech"

    if prov == "us_bea":
        if re.search(
            r"\b(gdp|gross domestic product|pce|personal income and outlays|trade)\b",
            clean_title,
            re.IGNORECASE,
        ):
            return True, "us_macro_fed", "official_us_bea_macro"
        return False, "noise", "lagged_or_non_macro_bea"

    if _US_MACRO_FED_RE.search(clean_title):
        return True, "us_macro_fed", "us_hard_macro_or_fed_catalyst"

    if _HARD_GEO_GOLD_RE.search(clean_title):
        return True, "geopolitics_gold_flow", "hard_geopolitics_or_gold_flow_catalyst"

    return False, "noise", "no_pure_gold_hard_catalyst"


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


def simulate_xauusd_watchline_entry(
    bars_m1: list[dict[str, Any]],
    entry_ts: int,
    side: str,
    *,
    pre_5m_usd: float | None = None,
    h1_atr_usd: float = 18.0,
    max_wait_min: int = int(XAUUSD_V5_GUARDRAILS["watchline_ttl_min"]),
    commission_roundtrip_usd: float = XAUUSD_PEPPERSTONE_SPECS[
        "razor_commission_roundtrip_usd_per_oz"
    ],
    m1_ts: list[int] | None = None,
) -> dict[str, Any]:
    """Causally simulate a 45m pullback Watchline limit entry followed by T2_mid_swing exit."""
    if side not in ("long", "short"):
        raise ValueError(f"Unsupported side: {side}")
    ts_idx = m1_ts if m1_ts is not None else [int(b["t"]) for b in bars_m1]
    entry_bar = _price_at_timestamp(bars_m1, ts_idx, entry_ts, tolerance_sec=600)
    if entry_bar is None:
        return {"available": False, "filled": False, "reason": "no_entry_bar"}

    sgn = 1.0 if side == "long" else -1.0
    same_dir_5m = max(0.0, sgn * float(pre_5m_usd or 0.0))
    retrace_usd = round(
        max(
            XAUUSD_V5_GUARDRAILS["watchline_min_retrace_usd"],
            min(
                XAUUSD_V5_GUARDRAILS["watchline_max_retrace_usd"],
                same_dir_5m * XAUUSD_V5_GUARDRAILS["watchline_retrace_5m_ratio"],
            ),
        ),
        2,
    )
    anchor_px = float(entry_bar["ac"]) if side == "long" else float(entry_bar["bc"])
    limit_px = (
        round(anchor_px - retrace_usd, 2) if side == "long" else round(anchor_px + retrace_usd, 2)
    )

    entry_t = int(entry_bar["t"])
    deadline_t = entry_t + max(1, int(max_wait_min)) * 60
    scan_idx = bisect_left(ts_idx, entry_t + 60)
    fill_idx: int | None = None
    while scan_idx < len(bars_m1) and ts_idx[scan_idx] <= deadline_t:
        fb = bars_m1[scan_idx]
        if side == "long" and float(fb["al"]) <= limit_px:
            fill_idx = scan_idx
            break
        if side == "short" and float(fb["bh"]) >= limit_px:
            fill_idx = scan_idx
            break
        scan_idx += 1

    if fill_idx is None:
        return {
            "available": True,
            "filled": False,
            "side": side,
            "limit_px": limit_px,
            "retrace_usd": retrace_usd,
            "wait_min": max_wait_min,
            "reason": "watchline_expired_45m",
        }

    fill_bar = bars_m1[fill_idx]
    fill_t = int(fill_bar["t"])
    t2_tmpl = resolve_xauusd_exit_templates(h1_atr_usd=h1_atr_usd)[1]
    sim = _simulate_xau_exit_spec(
        bars_m1,
        ts_idx,
        fill_bar,
        limit_px,
        fill_idx + 1,
        side,
        t2_tmpl,
        commission_roundtrip_usd,
    )
    if not sim.get("available"):
        return {
            "available": False,
            "filled": False,
            "side": side,
            "limit_px": limit_px,
            "retrace_usd": retrace_usd,
            "reason": "no_future_bars_after_fill",
        }
    return {
        **sim,
        "filled": True,
        "entry_channel": "watchline_45m",
        "limit_px": limit_px,
        "retrace_usd": retrace_usd,
        "fill_t": fill_t,
        "wait_min": max(1, int((fill_t - entry_t) // 60)),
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
    """Render strictly pure Gold-native Strategy v5-XAU v2 system prompt for Colab Arena."""
    t2 = resolve_xauusd_exit_templates(h1_atr_usd)[1]
    chase_p = XAUUSD_V5_GUARDRAILS["max_chase_5m_usd"]
    htf_hard = XAUUSD_V5_GUARDRAILS["max_countertrend_4h_usd"]
    htf_mod = XAUUSD_V5_GUARDRAILS["moderate_countertrend_4h_usd"]
    htf_1h = XAUUSD_V5_GUARDRAILS["moderate_countertrend_1h_cap_usd"]
    return (
        "你是 XAU/USD（现货黄金）日内一手硬催化交易专家（Strategy v5-XAU v2 · 纯黄金原生版）。"
        "输入已过滤所有欧洲/非美央行和盘后综述噪音，只保留美国宏观/实际利率、硬地缘冲突与央行/ETF黄金资金流，"
        "同时附带 1m/5m/15m/1h/4h 因果涨跌幅（单位：美元/盎司 USD）。"
        "请严格输出一个合法 JSON 对象（不要 Markdown 代码块）：\n"
        '{"action":"BUY|SELL|HOLD","confidence":0.0-1.0,"catalyst_type":"us_macro_fed|geopolitics_gold_flow|noise",'
        '"rationale":"1-2句简体中文，写清核心催化预期差、实际利率/避险逻辑、1h/4h趋势位置"}\n\n'
        "黄金核心因果纪律（只打纯黄金逻辑）：\n"
        "1. 利多黄金 BUY：美国宏观硬数据明显弱于预期（失业/初请走高、PMI/ISM/GDP/通胀低于预期）、美联储释放鸽派降息或担忧经济信号、"
        "美债拍卖需求强劲压低收益率、中东/霍尔木兹/俄乌突发军事打击或重大升级、实质关税冲突爆发、央行大额增持/运回黄金或大额 ETF 买盘。\n"
        "2. 利空黄金 SELL：美国硬数据显著强于预期（强就业/强GDP/强ISM/热通胀推高实际利率）、美联储官员鹰派表态支持加息或维持高利率、"
        "美债拍卖遇冷推高实际收益率、中东/俄乌突发实质停火或外交缓和协议。\n"
        "3. 必须输出 HOLD 的情况：数据基本符合预期（无实质预期差）、无新信息增量、或已经走完极端趋势后缺乏新催化剂的二次旧闻。\n"
        f"4. 4h 趋势护栏与双轨防追高（黄金 ATR 标定）：\n"
        f"   - 极端 4h 趋势硬禁逆势：若 `pre_240m_usd <= -{htf_hard}` 严禁逆势 BUY；若 `pre_240m_usd >= +{htf_hard}` 严禁逆势 SELL。\n"
        f"   - 中等 4h 逆势（`{htf_mod} <= |pre_240m_usd| < {htf_hard}`）：仅当遇到明确一级意外且 1h 未反向加速（`|pre_60m_usd| < {htf_1h}`）才允许逆势顺催化出手。\n"
        f"   - 5m 急走与 Watchline 分流：若遇到明确的一级美国硬数据意外或重大地缘突发，即使 `|pre_5m_usd| >= ${chase_p}`，"
        f"也请直接给出真实因果方向 BUY/SELL（不要只因 5m 已急走就改报 HOLD）——下游风控引擎会在纯市价轨自动拦截追高，并在 Watchline 轨自动转为 45 分钟回踩限价挂单。\n"
        f"5. 出场框架（T2_mid_swing 黄金版）：硬止损 `${t2.sl_usd}`、目标止盈 `${t2.tp_usd}`（2:1 R:R）、"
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
        wl_long = simulate_xauusd_watchline_entry(
            bars_m1,
            t_ev,
            "long",
            pre_5m_usd=drifts["pre_5m_usd"],
            h1_atr_usd=h1_atr,
            m1_ts=m1_ts,
        )
        wl_short = simulate_xauusd_watchline_entry(
            bars_m1,
            t_ev,
            "short",
            pre_5m_usd=drifts["pre_5m_usd"],
            h1_atr_usd=h1_atr,
            m1_ts=m1_ts,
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
                "t2_watchline_sim": {
                    "long": wl_long,
                    "short": wl_short,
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


def _summarize_bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ent = [r for r in rows if r.get("regime") == "active_entry"]
    wins = sum(1 for r in ent if float(r.get("r_net") or 0.0) > 0.0)
    wl_ent = sum(1 for r in ent if r.get("entry_channel") == "watchline_45m")
    gate = evaluate_anti_turtle_gate(rows, min_capture_rate=0.40)
    return {
        "clusters": len(rows),
        "entries": len(ent),
        "watchline_entries": wl_ent,
        "win_rate_pct": round(wins / len(ent) * 100.0, 1) if ent else None,
        "realized_r": round(sum(float(r.get("r_net") or 0.0) for r in ent), 3),
        "net_r_score": round(sum(float(r["score"]) for r in rows), 3),
        "capture_rate": gate["capture_rate"],
    }


def score_xauusd_arena_decisions(
    *,
    decisions: list[dict[str, Any]],
    oos_split_ts: int | None = None,
) -> dict[str, Any]:
    """Score XAUUSD Arena decisions with session, catalyst-group, and period sub-leaderboards."""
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
        long_eval = t2_sim.get("long")
        short_eval = t2_sim.get("short")
        eval_override = d.get("entry_eval_override")
        if isinstance(eval_override, dict) and norm_action in ("BUY", "SELL"):
            if norm_side == "long":
                long_eval = eval_override
            elif norm_side == "short":
                short_eval = eval_override

        sc = score_decision_net_r(
            action=norm_action,
            side=norm_side,
            long_eval=long_eval,
            short_eval=short_eval,
            has_qualified_setup=bool(d.get("qualified_setup")),
            setup_tier=d.get("qualified_tier"),
        )
        t_ev = int(d["t"])
        period = (
            ("post_thanksgiving" if t_ev >= oos_split_ts else "first_half_us_data")
            if oos_split_ts is not None
            else "full_window"
        )
        records.append(
            {
                "t": t_ev,
                "event_id": str(d["event_uid"]),
                "session": str(d.get("session") or "unknown"),
                "category": str(d.get("category") or "unknown"),
                "period": period,
                "entry_channel": str(d.get("entry_channel") or "market"),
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
    wl_entries = sum(1 for r in entries if r.get("entry_channel") == "watchline_45m")
    wins = sum(1 for r in entries if float(r.get("r_net") or 0.0) > 0.0)
    total_score = round(sum(float(r["score"]) for r in primaries), 3)
    realized_r = round(sum(float(r.get("r_net") or 0.0) for r in entries), 3)

    by_session: dict[str, dict[str, Any]] = {
        sess: _summarize_bucket([r for r in primaries if r.get("session") == sess])
        for sess in XAUUSD_SESSIONS
    }
    by_catalyst_group: dict[str, dict[str, Any]] = {
        grp: _summarize_bucket([r for r in primaries if r.get("category") == grp])
        for grp in XAUUSD_CATALYST_GROUPS
    }
    period_keys = (
        ("first_half_us_data", "post_thanksgiving")
        if oos_split_ts is not None
        else ("full_window",)
    )
    by_period: dict[str, dict[str, Any]] = {
        pk: _summarize_bucket([r for r in primaries if r.get("period") == pk]) for pk in period_keys
    }

    ok_calls = len(decisions) - api_errors
    return {
        "total_events": len(decisions),
        "ok_calls": ok_calls,
        "api_errors": api_errors,
        "scored_clusters": len(primaries),
        "entries": len(entries),
        "watchline_entries": wl_entries,
        "win_rate_pct": round(wins / len(entries) * 100.0, 1) if entries else None,
        "realized_r": realized_r,
        "total_score": total_score,
        "mean_score": round(total_score / len(primaries), 3) if primaries else 0.0,
        "anti_turtle": gate,
        "by_session": by_session,
        "by_catalyst_group": by_catalyst_group,
        "by_period": by_period,
        "records": deduped,
    }


def evaluate_xauusd_dual_track(
    *,
    raw_decisions: list[dict[str, Any]],
    oos_split_ts: int | None = None,
) -> dict[str, Any]:
    """Evaluate raw LLM decisions on both Track 1 (Market-Only) and Track 2 (Market + 45m Watchline)."""
    market_decs: list[dict[str, Any]] = []
    watchline_decs: list[dict[str, Any]] = []
    decision_rows: list[dict[str, Any]] = []
    wl_triggered = 0
    wl_filled = 0
    wl_expired = 0

    for item in raw_decisions:
        raw_act = str(item.get("raw_action") or item.get("action") or "HOLD").strip().upper()
        if raw_act == "LONG":
            raw_act = "BUY"
        elif raw_act == "SHORT":
            raw_act = "SELL"
        elif raw_act not in ("BUY", "SELL", "API_ERROR"):
            raw_act = "HOLD"

        mkt_act, mkt_side, mkt_note = "HOLD", None, "hold"
        wl_act, wl_side, wl_note, wl_chan = "HOLD", None, "hold", "none"
        wl_override: dict[str, Any] | None = None
        wl_limit_px: float | None = None
        wl_wait_min: int | None = None

        if raw_act == "API_ERROR":
            mkt_act, mkt_note = "API_ERROR", str(item.get("error") or "api_error")
            wl_act, wl_note = "API_ERROR", mkt_note
        elif raw_act in ("BUY", "SELL"):
            cand_side = "long" if raw_act == "BUY" else "short"
            ok_risk, rsn_risk = check_xauusd_v5_risk_pass(
                side=cand_side,
                c1m_usd=item.get("pre_1m_usd"),
                c5m_usd=item.get("pre_5m_usd"),
                c240m_usd=item.get("pre_240m_usd"),
                current_mid=item.get("anchor_mid"),
                high_15m=item.get("h15m"),
                low_15m=item.get("l15m"),
            )
            if ok_risk:
                mkt_act, mkt_side, mkt_note = raw_act, cand_side, "approved"
                wl_act, wl_side, wl_note, wl_chan = raw_act, cand_side, "approved", "market"
            elif rsn_risk == "chase_5m_move_exceeds_limit":
                mkt_act, mkt_side, mkt_note = "HOLD", None, f"risk_rejected:{rsn_risk}"
                wl_triggered += 1
                wl_sim = (item.get("t2_watchline_sim") or {}).get(cand_side) or {}
                wl_limit_px = (
                    float(wl_sim["limit_px"]) if wl_sim.get("limit_px") is not None else None
                )
                wl_wait_min = (
                    int(wl_sim["wait_min"]) if wl_sim.get("wait_min") is not None else None
                )
                if wl_sim.get("filled") and wl_sim.get("available"):
                    wl_filled += 1
                    wl_act, wl_side = raw_act, cand_side
                    wl_note, wl_chan = "watchline_45m_filled", "watchline_45m"
                    wl_override = wl_sim
                else:
                    wl_expired += 1
                    wl_act, wl_side = "HOLD", None
                    wl_note, wl_chan = str(wl_sim.get("reason") or "watchline_expired_45m"), "none"
            else:
                mkt_act, mkt_side, mkt_note = "HOLD", None, f"risk_rejected:{rsn_risk}"
                wl_act, wl_side, wl_note, wl_chan = (
                    "HOLD",
                    None,
                    f"risk_rejected:{rsn_risk}",
                    "none",
                )

        market_decs.append(
            {
                **item,
                "action": mkt_act,
                "side": mkt_side,
                "risk_note": mkt_note,
                "entry_channel": "market" if mkt_act in ("BUY", "SELL") else "none",
            }
        )
        watchline_decs.append(
            {
                **item,
                "action": wl_act,
                "side": wl_side,
                "risk_note": wl_note,
                "entry_channel": wl_chan,
                "entry_eval_override": wl_override,
            }
        )

        t2_mkt = ((item.get("t2_sim") or {}).get(mkt_side) or {}) if mkt_side else {}
        t2_wl = (
            wl_override
            if wl_override is not None
            else (((item.get("t2_sim") or {}).get(wl_side) or {}) if wl_side else {})
        )
        t_ev = int(item["t"])
        period = (
            ("post_thanksgiving" if t_ev >= oos_split_ts else "first_half_us_data")
            if oos_split_ts is not None
            else "full_window"
        )
        decision_rows.append(
            {
                "iso": str(item.get("iso") or ""),
                "session": str(item.get("session") or ""),
                "category": str(item.get("category") or ""),
                "period": period,
                "provider": str(item.get("provider") or ""),
                "title": str(item.get("title") or ""),
                "qualified_setup": bool(item.get("qualified_setup")),
                "pre_5m_usd": item.get("pre_5m_usd"),
                "pre_60m_usd": item.get("pre_60m_usd"),
                "pre_240m_usd": item.get("pre_240m_usd"),
                "post_15m_usd": item.get("post_15m_usd"),
                "post_60m_usd": item.get("post_60m_usd"),
                "raw_action": raw_act,
                "confidence": item.get("confidence"),
                "market_action": mkt_act,
                "market_risk_note": mkt_note,
                "market_r_net": t2_mkt.get("r_net"),
                "market_net_usd": t2_mkt.get("net_usd"),
                "market_exit_reason": t2_mkt.get("exit_reason"),
                "watchline_action": wl_act,
                "watchline_channel": wl_chan,
                "watchline_risk_note": wl_note,
                "watchline_limit_px": wl_limit_px,
                "watchline_wait_min": wl_wait_min,
                "watchline_r_net": t2_wl.get("r_net"),
                "watchline_net_usd": t2_wl.get("net_usd"),
                "watchline_exit_reason": t2_wl.get("exit_reason"),
                "latency_ms": item.get("latency_ms"),
                "rationale": str(item.get("rationale") or ""),
            }
        )

    mkt_scored = score_xauusd_arena_decisions(decisions=market_decs, oos_split_ts=oos_split_ts)
    wl_scored = score_xauusd_arena_decisions(decisions=watchline_decs, oos_split_ts=oos_split_ts)
    wl_scored["watchline_stats"] = {
        "triggered_by_chase_5m": wl_triggered,
        "filled_within_45m": wl_filled,
        "expired_45m": wl_expired,
    }
    return {
        "market_only": mkt_scored,
        "market_plus_watchline": wl_scored,
        "decision_rows": decision_rows,
    }
