"""Track A: Deterministic Multi-Asset Macro Router (EUR/USD, USD/JPY, NAS100).

Translates a single Gemini 4 macro event evaluation (USD/EUR catalyst direction + conviction)
into orthogonal Phase 1 trade setups with `-35%` pullback watchlines and dynamic `1.5x ATR14`
stops, while strictly obeying `CapitalLadderStatus.unlocked_instruments`.
"""

from __future__ import annotations

from collections.abc import Mapping
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import Field

from ..contracts import (
    Contract,
    Identifier,
    canonicalize_instrument,
    get_instrument_spec,
)
from ..quotes import CausalBar
from .qullamaggie import QullamaggieExitPolicy, compute_dynamic_initial_stop
from .risk import CapitalLadderStatus


class MacroAssetTape(Contract):
    """Causal pre-ATR and initial 5m shock bar observation for one asset after a macro release."""

    instrument: Identifier
    pre_atr14: Decimal = Field(gt=0)
    shock_bar: CausalBar


class MacroRoutedCandidate(Contract):
    """Routed multi-asset Track A setup ready for watchline tracking and PortfolioHardRiskEngine."""

    engine: Literal["1_Macro_PB35", "1b_Macro_Gem4", "2_Macro_5mORB"]
    instrument: Identifier
    broker_symbol: Identifier
    side: Literal["buy", "sell"]
    pullback_watch_price: Decimal = Field(gt=0)
    orb_breakout_price: Decimal | None = Field(default=None, gt=0)
    stop_loss_price: Decimal = Field(gt=0)
    initial_risk_distance: Decimal = Field(gt=0)
    tape_impulse_atr: Decimal = Field(ge=0)
    rationale: str


def _round_price(val: Decimal, digits: int) -> Decimal:
    q = Decimal("1").scaleb(-digits)
    return val.quantize(q, rounding=ROUND_HALF_UP)


def route_macro_catalyst(
    *,
    eurusd_direction: Literal["buy", "sell"],
    ladder: CapitalLadderStatus,
    tapes: Mapping[str, MacroAssetTape],
    pullback_retrace_ratio: Decimal = Decimal("0.35"),
    min_fx_impulse_atr: Decimal = Decimal("1.0"),
    min_nas_impulse_atr: Decimal = Decimal("1.2"),
    exit_policy: QullamaggieExitPolicy | None = None,
) -> tuple[MacroRoutedCandidate, ...]:
    """Map an approved Gemini 4 EUR/USD macro signal into orthogonal unlocked Phase 1 setups.

    Directional mapping:
      - `EUR/USD`: identical to `eurusd_direction` (`buy` = USD bearish, `sell` = USD bullish).
      - `USD/JPY`: strictly inverse to `eurusd_direction` (USD bullish -> `buy` USD/JPY).
      - `NAS100`: follows the initial 5m macro tape impulse when `|close - open| >= 1.2 * pre_atr14`,
        since equity indices react nonlinearly to growth vs inflation surprises.
    """
    eff_policy = exit_policy or (
        QullamaggieExitPolicy.phase2_full_20e_pyr()
        if ladder.pyramid_enabled
        else QullamaggieExitPolicy.phase1_full_10e()
    )
    unlocked = {canonicalize_instrument(sym) for sym in ladder.unlocked_instruments}
    norm_tapes = {canonicalize_instrument(k): v for k, v in tapes.items()}
    routed: list[MacroRoutedCandidate] = []

    for canon in ("EUR/USD", "USD/JPY", "NAS100"):
        if canon not in unlocked:
            continue
        tape = norm_tapes.get(canon)
        spec = get_instrument_spec(canon)
        if tape is None or spec is None:
            continue

        bar = tape.shock_bar
        move = bar.close - bar.open
        abs_move = abs(move)
        impulse_atr = abs_move / tape.pre_atr14

        if canon == "EUR/USD":
            side: Literal["buy", "sell"] = eurusd_direction
            tape_agrees = (side == "buy" and move > Decimal("0")) or (
                side == "sell" and move < Decimal("0")
            )
            if not tape_agrees or impulse_atr < min_fx_impulse_atr:
                continue
            engine: Literal["1_Macro_PB35", "1b_Macro_Gem4", "2_Macro_5mORB"] = "1b_Macro_Gem4"
            asset_policy = QullamaggieExitPolicy.eurusd_split_10e()
            rationale = f"EUR/USD Gemini 4 + {impulse_atr:.2f}x ATR shock tape agreement"
        elif canon == "USD/JPY":
            side = "sell" if eurusd_direction == "buy" else "buy"
            tape_agrees = (side == "buy" and move > Decimal("0")) or (
                side == "sell" and move < Decimal("0")
            )
            if not tape_agrees or impulse_atr < min_fx_impulse_atr:
                continue
            engine = "1_Macro_PB35"
            asset_policy = eff_policy
            rationale = (
                f"USD/JPY inverse-USD macro alignment + {impulse_atr:.2f}x ATR tape confirmation"
            )
        else:  # NAS100
            if move == Decimal("0") or impulse_atr < min_nas_impulse_atr:
                continue
            side = "buy" if move > Decimal("0") else "sell"
            engine = "2_Macro_5mORB"
            asset_policy = eff_policy
            rationale = (
                f"NAS100 Tier-1 macro shock tape ({impulse_atr:.2f}x ATR >= {min_nas_impulse_atr}x)"
            )

        bar_range = max(bar.high - bar.low, abs_move)
        if side == "buy":
            raw_pb = bar.close - (bar_range * pullback_retrace_ratio)
            orb_px: Decimal | None = (
                _round_price(bar.high, spec.digits) if canon == "NAS100" else None
            )
        else:
            raw_pb = bar.close + (bar_range * pullback_retrace_ratio)
            orb_px = _round_price(bar.low, spec.digits) if canon == "NAS100" else None

        watch_px = _round_price(raw_pb, spec.digits)
        sl_px, risk_dist = compute_dynamic_initial_stop(
            side=side,
            entry_price=watch_px,
            pre_atr14=tape.pre_atr14,
            round_trip_cost_price=spec.round_trip_cost_price,
            policy=asset_policy,
        )
        routed.append(
            MacroRoutedCandidate(
                engine=engine,
                instrument=spec.canonical_symbol,
                broker_symbol=spec.broker_symbol,
                side=side,
                pullback_watch_price=watch_px,
                orb_breakout_price=orb_px,
                stop_loss_price=_round_price(sl_px, spec.digits),
                initial_risk_distance=risk_dist,
                tape_impulse_atr=impulse_atr.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP),
                rationale=rationale,
            )
        )

    return tuple(routed)
