"""Model-free Qullamaggie exit & Free-Roll Pyramid state machine (Blueprint v3).

Replaces fixed pip SL/TP targets (`14p/25p/+11->6p`) with empirical ATR-scaled initial stops,
`+1.0R` Break-Even arming, causal M15 EMA(10)/EMA(20) trend trailing, optional `0.5x`
Free-Roll Pyramid scaling (only when `qty >= 2 * volume_step` and base leg is at BE),
and hard NY 16:50 daily flattening.
"""

from __future__ import annotations

from datetime import UTC, datetime, time
from decimal import ROUND_DOWN, Decimal
from typing import Literal, Self
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from ..contracts import Contract, Identifier, Timestamp

_NY_TZ = ZoneInfo("America/New_York")

QullamaggieExitMode = Literal["QM_Full10E", "QM_Split10E", "QM_Full20E_Pyr"]
QullamaggieAction = Literal[
    "hold",
    "move_stop_to_be",
    "partial_close_and_be",
    "pyramid_add_and_be",
    "close_stop_loss",
    "close_m15_ema_trail",
    "close_daily_flatten",
    "close_max_holding",
]


class QullamaggieExitPolicy(Contract):
    """Deterministic Qullamaggie exit configuration for single- and multi-asset legs."""

    mode: QullamaggieExitMode = "QM_Full10E"
    atr_stop_multiplier: Decimal = Field(default=Decimal("1.5"), gt=0, le=5)
    min_cost_stop_multiplier: Decimal = Field(default=Decimal("3.0"), gt=0, le=20)
    min_stop_distance_price: Decimal | None = Field(default=None, gt=0)
    max_stop_distance_price: Decimal | None = Field(default=None, gt=0)
    be_trigger_r: Decimal = Field(default=Decimal("1.0"), gt=0, le=5)
    be_buffer_r: Decimal = Field(default=Decimal("0.05"), ge=0, le=0.5)
    split_take_fraction: Decimal = Field(default=Decimal("0.5"), gt=0, lt=1)
    ema_period: int = Field(default=10, ge=5, le=50)
    pyramid_enabled: bool = False
    pyramid_fraction: Decimal = Field(default=Decimal("0.5"), gt=0, le=1)
    pyramid_trigger_r: Decimal = Field(default=Decimal("1.0"), gt=0, le=5)
    pyramid_stop_atr_multiplier: Decimal = Field(default=Decimal("1.0"), gt=0, le=5)
    daily_flatten_timezone: str = "America/New_York"
    daily_flatten_hour: int = Field(default=16, ge=0, le=23)
    daily_flatten_minute: int = Field(default=50, ge=0, le=59)
    max_holding_seconds: int = Field(default=28800, gt=0)

    @model_validator(mode="after")
    def _validate_bounds(self) -> Self:
        if (
            self.min_stop_distance_price is not None
            and self.max_stop_distance_price is not None
            and self.min_stop_distance_price > self.max_stop_distance_price
        ):
            raise ValueError("min_stop_distance_price cannot exceed max_stop_distance_price")
        return self

    @classmethod
    def eurusd_split_10e(cls) -> QullamaggieExitPolicy:
        """EUR/USD Milestone 1 empirical default: 1.5x ATR SL clamped to [8p, 18p] + QM_Split10E."""
        return cls(
            mode="QM_Split10E",
            atr_stop_multiplier=Decimal("1.5"),
            min_stop_distance_price=Decimal("0.0008"),
            max_stop_distance_price=Decimal("0.0018"),
            ema_period=10,
            pyramid_enabled=False,
        )

    @classmethod
    def phase1_full_10e(cls) -> QullamaggieExitPolicy:
        """Phase 1 ($35..$220) multi-asset exit: 1.5x ATR SL, +1R BE, M15 EMA(10) trail, no pyramid."""
        return cls(
            mode="QM_Full10E",
            atr_stop_multiplier=Decimal("1.5"),
            ema_period=10,
            pyramid_enabled=False,
        )

    @classmethod
    def phase2_full_20e_pyr(cls) -> QullamaggieExitPolicy:
        """Phase 2+ (>= $220) orthogonal exit: +1R BE, 0.5x Free-Roll Pyramid, M15 EMA(20) trail."""
        return cls(
            mode="QM_Full20E_Pyr",
            atr_stop_multiplier=Decimal("1.5"),
            ema_period=20,
            pyramid_enabled=True,
            pyramid_fraction=Decimal("0.5"),
        )


def compute_dynamic_initial_stop(
    *,
    side: Literal["buy", "sell"],
    entry_price: Decimal,
    pre_atr14: Decimal,
    round_trip_cost_price: Decimal,
    policy: QullamaggieExitPolicy,
) -> tuple[Decimal, Decimal]:
    """Return `(stop_loss_price, initial_risk_distance_price)` using causal pre-entry ATR14."""
    if entry_price <= Decimal("0") or pre_atr14 <= Decimal("0"):
        raise ValueError("entry_price and pre_atr14 must be positive")
    raw_dist = max(
        policy.atr_stop_multiplier * pre_atr14,
        policy.min_cost_stop_multiplier * max(round_trip_cost_price, Decimal("0")),
    )
    if policy.min_stop_distance_price is not None:
        raw_dist = max(raw_dist, policy.min_stop_distance_price)
    if policy.max_stop_distance_price is not None:
        raw_dist = min(raw_dist, policy.max_stop_distance_price)
    sl_price = entry_price - raw_dist if side == "buy" else entry_price + raw_dist
    if sl_price <= Decimal("0"):
        raise ValueError("Computed stop_loss_price must remain positive")
    return sl_price, raw_dist


class QullamaggiePositionState(Contract):
    """Tracked per-symbol state for the Qullamaggie exit & pyramid state machine."""

    instrument: Identifier
    side: Literal["buy", "sell"]
    entry_price: Decimal = Field(gt=0)
    initial_stop_price: Decimal = Field(gt=0)
    active_stop_price: Decimal = Field(gt=0)
    initial_risk_distance: Decimal = Field(gt=0)
    open_quantity: Decimal = Field(gt=0)
    volume_step: Decimal = Field(gt=0)
    opened_at: Timestamp
    be_armed: bool = False
    partial_taken: bool = False
    pyramid_added: bool = False
    last_m15_bar_end: Timestamp | None = None


class QullamaggieExitDecision(Contract):
    action: QullamaggieAction
    reason: str
    new_stop_price: Decimal | None = None
    close_quantity: Decimal | None = None
    pyramid_add_quantity: Decimal | None = None
    pyramid_stop_price: Decimal | None = None
    next_state: QullamaggiePositionState


def _is_daily_flatten_due(
    now: datetime,
    *,
    tz_name: str,
    hour: int,
    minute: int,
) -> bool:
    local_dt = now.astimezone(ZoneInfo(tz_name))
    return local_dt.time() >= time(hour, minute) and local_dt.time() < time(17, 0)


def _floor_to_step(raw_qty: Decimal, step: Decimal) -> Decimal:
    if raw_qty <= Decimal("0") or step <= Decimal("0"):
        return Decimal("0")
    steps = (raw_qty / step).to_integral_value(rounding=ROUND_DOWN)
    return steps * step


def evaluate_qullamaggie_step(
    state: QullamaggiePositionState,
    *,
    now: datetime,
    mark_price: Decimal,
    round_trip_cost_price: Decimal,
    policy: QullamaggieExitPolicy,
    completed_m15_close: Decimal | None = None,
    completed_m15_ema: Decimal | None = None,
    completed_m15_bar_end: datetime | None = None,
    current_atr14: Decimal | None = None,
) -> QullamaggieExitDecision:
    """Evaluate one deterministic tick/bar step for an open position under Qullamaggie rules."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("Timezone-aware `now` timestamp is required")
    now_utc = now.astimezone(UTC)

    # 1. Hard NY 16:50 daily flatten and max holding horizon always win before trailing logic.
    if _is_daily_flatten_due(
        now_utc,
        tz_name=policy.daily_flatten_timezone,
        hour=policy.daily_flatten_hour,
        minute=policy.daily_flatten_minute,
    ):
        return QullamaggieExitDecision(
            action="close_daily_flatten",
            reason="qullamaggie_daily_flatten_ny_1650",
            close_quantity=state.open_quantity,
            next_state=state,
        )

    if (now_utc - state.opened_at).total_seconds() >= float(policy.max_holding_seconds):
        return QullamaggieExitDecision(
            action="close_max_holding",
            reason="qullamaggie_max_holding_horizon",
            close_quantity=state.open_quantity,
            next_state=state,
        )

    # 2. Hard stop-loss check (initial SL or armed Break-Even stop).
    hit_sl = (
        mark_price <= state.active_stop_price
        if state.side == "buy"
        else mark_price >= state.active_stop_price
    )
    if hit_sl:
        return QullamaggieExitDecision(
            action="close_stop_loss",
            reason="qullamaggie_be_stop_hit" if state.be_armed else "qullamaggie_initial_stop_hit",
            close_quantity=state.open_quantity,
            next_state=state,
        )

    favorable_dist = (
        mark_price - state.entry_price if state.side == "buy" else state.entry_price - mark_price
    )
    favorable_r = favorable_dist / state.initial_risk_distance

    # 3. +1.0R Break-Even arming (+ optional Split partial profit or Phase 2 0.5x Free-Roll Pyramid).
    if not state.be_armed and favorable_r >= policy.be_trigger_r:
        be_offset = max(round_trip_cost_price, state.initial_risk_distance * policy.be_buffer_r)
        be_stop = (
            state.entry_price + be_offset if state.side == "buy" else state.entry_price - be_offset
        )
        # Ensure BE stop strictly improves protection vs initial stop.
        if state.side == "buy":
            be_stop = max(be_stop, state.active_stop_price)
        else:
            be_stop = min(be_stop, state.active_stop_price)

        if policy.mode == "QM_Split10E" and not state.partial_taken:
            half_qty = _floor_to_step(
                state.open_quantity * policy.split_take_fraction,
                state.volume_step,
            )
            rem_qty = state.open_quantity - half_qty
            if half_qty >= state.volume_step and rem_qty >= state.volume_step:
                updated = state.model_copy(
                    update={
                        "active_stop_price": be_stop,
                        "open_quantity": rem_qty,
                        "be_armed": True,
                        "partial_taken": True,
                    }
                )
                return QullamaggieExitDecision(
                    action="partial_close_and_be",
                    reason="qullamaggie_split_1r_partial_and_be",
                    new_stop_price=be_stop,
                    close_quantity=half_qty,
                    next_state=updated,
                )

        if (
            policy.mode == "QM_Full20E_Pyr"
            and policy.pyramid_enabled
            and not state.pyramid_added
            and favorable_r >= policy.pyramid_trigger_r
            and state.open_quantity >= (Decimal("2") * state.volume_step)
        ):
            pyr_qty = _floor_to_step(
                state.open_quantity * policy.pyramid_fraction,
                state.volume_step,
            )
            if pyr_qty >= state.volume_step:
                pyr_dist = (
                    policy.pyramid_stop_atr_multiplier * current_atr14
                    if current_atr14 is not None and current_atr14 > Decimal("0")
                    else state.initial_risk_distance
                )
                pyr_sl = mark_price - pyr_dist if state.side == "buy" else mark_price + pyr_dist
                updated = state.model_copy(
                    update={
                        "active_stop_price": be_stop,
                        "open_quantity": state.open_quantity + pyr_qty,
                        "be_armed": True,
                        "pyramid_added": True,
                    }
                )
                return QullamaggieExitDecision(
                    action="pyramid_add_and_be",
                    reason="qullamaggie_free_roll_pyramid_at_1r",
                    new_stop_price=be_stop,
                    pyramid_add_quantity=pyr_qty,
                    pyramid_stop_price=pyr_sl,
                    next_state=updated,
                )

        updated = state.model_copy(update={"active_stop_price": be_stop, "be_armed": True})
        return QullamaggieExitDecision(
            action="move_stop_to_be",
            reason="qullamaggie_be_armed_at_1r",
            new_stop_price=be_stop,
            next_state=updated,
        )

    # 4. Causal completed M15 bar close beyond EMA(10)/EMA(20) exit once BE is armed.
    if (
        state.be_armed
        and completed_m15_close is not None
        and completed_m15_ema is not None
        and completed_m15_bar_end is not None
    ):
        bar_end_utc = completed_m15_bar_end.astimezone(UTC)
        is_new_closed_bar = bar_end_utc <= now_utc and (
            state.last_m15_bar_end is None or bar_end_utc > state.last_m15_bar_end
        )
        if is_new_closed_bar:
            broken = (
                completed_m15_close < completed_m15_ema
                if state.side == "buy"
                else completed_m15_close > completed_m15_ema
            )
            updated = state.model_copy(update={"last_m15_bar_end": bar_end_utc})
            if broken:
                return QullamaggieExitDecision(
                    action="close_m15_ema_trail",
                    reason=f"qullamaggie_m15_ema{policy.ema_period}_close_break",
                    close_quantity=state.open_quantity,
                    next_state=updated,
                )
            return QullamaggieExitDecision(
                action="hold",
                reason="qullamaggie_m15_ema_intact",
                next_state=updated,
            )

    return QullamaggieExitDecision(action="hold", reason="qullamaggie_hold", next_state=state)
