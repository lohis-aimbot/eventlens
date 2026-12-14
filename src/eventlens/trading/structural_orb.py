"""Track B: Deterministic intraday NY 09:30-09:45 15m-ORB engine for XAU/USD (zero LLM latency).

Empirical 2-year Pepperstone champion (`2025-01` -> `2026-12`, 319 trades, 165/yr, +73.9R PF 1.40
in Phase 2 `QM_Full20E_Pyr` / +41.1R PF 1.27 in `QM_Full10E`, orthogonal to Track A macro with
daily-R correlation `r = -0.004 .. -0.034`).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, time
from decimal import Decimal
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import Field

from ..contracts import (
    Contract,
    Identifier,
    InstrumentSpec,
    Timestamp,
    get_instrument_spec,
)
from ..quotes import CausalBar, compute_wilder_atr, last_completed_h1_ema, utc
from .qullamaggie import QullamaggieExitPolicy, compute_dynamic_initial_stop

_NY_TZ = ZoneInfo("America/New_York")


class OrbPolicy(Contract):
    """Configuration for the DST-aware NY 09:30-09:45 15m Opening Range Breakout engine."""

    instrument: Identifier = "XAU/USD"
    timezone: str = "America/New_York"
    box_start_hour: int = Field(default=9, ge=0, le=23)
    box_start_minute: int = Field(default=30, ge=0, le=59)
    box_end_hour: int = Field(default=9, ge=0, le=23)
    box_end_minute: int = Field(default=45, ge=0, le=59)
    breakout_deadline_hour: int = Field(default=10, ge=0, le=23)
    breakout_deadline_minute: int = Field(default=30, ge=0, le=59)
    atr_period: int = Field(default=14, ge=5, le=50)
    h1_ema_period: int = Field(default=20, ge=5, le=100)
    min_box_cost_multiplier: Decimal = Field(default=Decimal("2.0"), gt=0, le=20)
    max_box_atr_multiplier: Decimal = Field(default=Decimal("3.5"), gt=0, le=10)
    min_box_m5_bars: int = Field(default=3, ge=1, le=6)


class OrbBox(Contract):
    ny_date: str
    instrument: Identifier
    box_start_utc: Timestamp
    box_end_utc: Timestamp
    box_high: Decimal = Field(gt=0)
    box_low: Decimal = Field(gt=0)
    box_range: Decimal = Field(ge=0)
    pre_atr14: Decimal = Field(gt=0)
    valid: bool
    reject_reason: str | None = None


class OrbSignal(Contract):
    """Deterministic Track B breakout signal ready for `PortfolioHardRiskEngine` sizing."""

    engine: Literal["3b_NY_15mORB"] = "3b_NY_15mORB"
    ny_date: str
    instrument: Identifier
    broker_symbol: Identifier
    side: Literal["buy", "sell"]
    signal_at: Timestamp
    trigger_close: Decimal = Field(gt=0)
    box_high: Decimal = Field(gt=0)
    box_low: Decimal = Field(gt=0)
    box_range: Decimal = Field(ge=0)
    pre_atr14: Decimal = Field(gt=0)
    h1_ema20: Decimal = Field(gt=0)
    stop_loss_price: Decimal = Field(gt=0)
    initial_risk_distance: Decimal = Field(gt=0)


class NY15mOrbEngine:
    """Strictly causal Track B NY 15m-ORB detector with one-signal-per-day deduplication."""

    def __init__(
        self,
        policy: OrbPolicy = OrbPolicy(),
        *,
        exit_policy: QullamaggieExitPolicy | None = None,
        spec: InstrumentSpec | None = None,
    ) -> None:
        self.policy = OrbPolicy.model_validate_json(policy.model_dump_json())
        self.exit_policy = exit_policy or QullamaggieExitPolicy.phase2_full_20e_pyr()
        resolved = spec or get_instrument_spec(self.policy.instrument)
        if resolved is None:
            raise ValueError(f"Unknown ORB instrument: {self.policy.instrument}")
        self.spec = resolved
        self._fired_ny_dates: set[str] = set()

    def _window_bounds_utc(self, as_of: datetime) -> tuple[str, datetime, datetime, datetime]:
        tz = ZoneInfo(self.policy.timezone)
        ny_now = utc(as_of).astimezone(tz)
        d = ny_now.date()
        box_start = datetime.combine(
            d, time(self.policy.box_start_hour, self.policy.box_start_minute), tzinfo=tz
        ).astimezone(UTC)
        box_end = datetime.combine(
            d, time(self.policy.box_end_hour, self.policy.box_end_minute), tzinfo=tz
        ).astimezone(UTC)
        deadline = datetime.combine(
            d,
            time(self.policy.breakout_deadline_hour, self.policy.breakout_deadline_minute),
            tzinfo=tz,
        ).astimezone(UTC)
        return d.isoformat(), box_start, box_end, deadline

    def build_box(
        self,
        m5_bars: Sequence[CausalBar],
        *,
        as_of: datetime,
    ) -> OrbBox | None:
        """Build the completed 09:30-09:45 NY 15m ORB box strictly from bars with `bar_end <= as_of`."""
        as_of_utc = utc(as_of)
        ny_date, box_start_utc, box_end_utc, _ = self._window_bounds_utc(as_of_utc)
        if as_of_utc < box_end_utc:
            return None

        causal_m5 = sorted(
            (b for b in m5_bars if b.bar_end <= as_of_utc and b.timeframe_seconds == 300),
            key=lambda b: b.bar_end,
        )
        pre_bars = [b for b in causal_m5 if b.bar_end <= box_start_utc]
        pre_atr14 = compute_wilder_atr(pre_bars, period=self.policy.atr_period)
        if pre_atr14 is None or pre_atr14 <= Decimal("0"):
            return None

        box_bars = [
            b for b in causal_m5 if b.bar_start >= box_start_utc and b.bar_end <= box_end_utc
        ]
        if len(box_bars) < self.policy.min_box_m5_bars:
            return None

        box_high = max(b.high for b in box_bars)
        box_low = min(b.low for b in box_bars)
        box_range = box_high - box_low
        min_range = self.policy.min_box_cost_multiplier * self.spec.round_trip_cost_price
        max_range = self.policy.max_box_atr_multiplier * pre_atr14

        valid = True
        reject_reason: str | None = None
        if box_range < min_range:
            valid = False
            reject_reason = "orb_box_too_narrow_vs_cost"
        elif box_range > max_range:
            valid = False
            reject_reason = "orb_box_too_wide_vs_atr"

        return OrbBox(
            ny_date=ny_date,
            instrument=self.spec.canonical_symbol,
            box_start_utc=box_start_utc,
            box_end_utc=box_end_utc,
            box_high=box_high,
            box_low=box_low,
            box_range=box_range,
            pre_atr14=pre_atr14,
            valid=valid,
            reject_reason=reject_reason,
        )

    def evaluate(
        self,
        *,
        m5_bars: Sequence[CausalBar],
        h1_bars: Sequence[CausalBar],
        as_of: datetime,
        mark_fired: bool = True,
    ) -> OrbSignal | None:
        """Evaluate strictly completed M5/H1 bars at `as_of` and emit at most one ORB signal/day."""
        as_of_utc = utc(as_of)
        ny_date, _, box_end_utc, deadline_utc = self._window_bounds_utc(as_of_utc)
        if ny_date in self._fired_ny_dates:
            return None
        if as_of_utc < box_end_utc:
            return None

        box = self.build_box(m5_bars, as_of=as_of_utc)
        if box is None or not box.valid:
            return None

        watch_bars = sorted(
            (
                b
                for b in m5_bars
                if b.timeframe_seconds == 300
                and b.bar_start >= box_end_utc
                and b.bar_end <= min(as_of_utc, deadline_utc)
            ),
            key=lambda b: b.bar_end,
        )
        for bar in watch_bars:
            h1_ema20 = last_completed_h1_ema(
                h1_bars,
                cutoff=bar.bar_end,
                period=self.policy.h1_ema_period,
            )
            if h1_ema20 is None:
                continue
            side: Literal["buy", "sell"] | None = None
            if bar.close > box.box_high and bar.close > h1_ema20:
                side = "buy"
            elif bar.close < box.box_low and bar.close < h1_ema20:
                side = "sell"
            if side is None:
                continue

            sl_price, risk_dist = compute_dynamic_initial_stop(
                side=side,
                entry_price=bar.close,
                pre_atr14=box.pre_atr14,
                round_trip_cost_price=self.spec.round_trip_cost_price,
                policy=self.exit_policy,
            )
            if mark_fired:
                self._fired_ny_dates.add(ny_date)
            return OrbSignal(
                ny_date=ny_date,
                instrument=self.spec.canonical_symbol,
                broker_symbol=self.spec.broker_symbol,
                side=side,
                signal_at=bar.bar_end,
                trigger_close=bar.close,
                box_high=box.box_high,
                box_low=box.box_low,
                box_range=box.box_range,
                pre_atr14=box.pre_atr14,
                h1_ema20=h1_ema20,
                stop_loss_price=sl_price,
                initial_risk_distance=risk_dist,
            )
        return None
