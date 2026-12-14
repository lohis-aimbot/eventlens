"""Hard risk gate interface and deterministic policy engine.

Limits are controlled by code and operator configuration, never by the LLM.
"""

import re
from collections.abc import Callable
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from typing import Literal, Protocol, Self
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import Field, model_validator

from ..contracts import (
    AgentDecision,
    Contract,
    Event,
    Identifier,
    InstrumentSpec,
    MarketSnapshot,
    PortfolioSnapshot,
    PriceTrajectorySummary,
    RiskAssessment,
    Thesis,
    canonicalize_instrument,
    get_instrument_spec,
)
from ..quotes import FXSession, QuoteQualityPolicy, classify_fx_session, validate_market_quote
from .portfolio import (
    ExAnteTradeRiskMetrics,
    ExposureChangeKind,
    InstrumentSizingResult,
    classify_exposure_change,
    compute_ex_ante_trade_risk,
    quantize_instrument_volume,
    quantize_risk_budget_quantity_eur,
    quantize_target_quantity_eur,
)

EURUSD_PIP = Decimal("0.0001")
PULLBACK_EXEMPT_MIN_1M_PIPS = Decimal("2.0")
PULLBACK_EXEMPT_MIN_RETRACE_15M_PIPS = Decimal("3.0")
PULLBACK_EXEMPT_RETRACE_5M_RATIO = Decimal("0.35")

_FED_OFFICIAL_SOURCES: frozenset[str] = frozenset({"fed", "fed_news", "federal_reserve"})
_FED_MONETARY_DOC_RE = re.compile(r"monetary\d{8}[a-z]\.htm", re.IGNORECASE)
_FOMC_PREVIEW_OR_WRAP_RE = re.compile(
    r"\b(preview|ahead of (the )?(fed|fomc)|what'?s next|what to expect|session wrap|market wrap|weekly outlook|can the fed|brace for|is it too late)\b",
    re.IGNORECASE,
)
_FOMC_POLICY_RELEASE_RE = re.compile(
    r"(federal reserve issues fomc statement|"
    r"federal open market committee|"
    r"summary of economic projections|"
    r"\bfomc\b.{0,40}\b(statement|rate decision|cuts?|hikes?|raises?|lowers?|holds?|leaves?|unchanged|steady|dot plot|projections?|minutes)\b|"
    r"\bfed\b.{0,30}\b(cuts?|hikes?|raises?|lowers?|holds?|leaves?|keeps?)\b.{0,30}\b(rates?|bps|basis points|unchanged|steady|target range)\b|"
    r"\bpowell\b.{0,35}\b(press conference|presser|opening statement|fomc|rate cut|rate hike|says|signals|rules out)\b)",
    re.IGNORECASE,
)


def is_fomc_or_fed_policy_event(event: Event | None) -> bool:
    """Return True strictly for official Fed/FOMC monetary policy releases or live rate-decision wires.

    Excludes pre-meeting previews, chart-of-the-day articles, and market wraps so that
    `late_ny` session whitelisting never wastes LLM calls or opens trades on afternoon noise.
    """
    if event is None:
        return False
    ev_id = event.event_id.lower()
    src = event.source.lower()
    ref = event.source_reference.lower()
    text = event.raw_text
    if (
        src in _FED_OFFICIAL_SOURCES
        or ev_id.startswith("fed:")
        or ev_id.startswith("bundle:fed:")
        or bool(_FED_MONETARY_DOC_RE.search(ev_id))
        or bool(_FED_MONETARY_DOC_RE.search(ref))
    ):
        if _FED_MONETARY_DOC_RE.search(ev_id) or _FED_MONETARY_DOC_RE.search(ref):
            return True
        if _FOMC_POLICY_RELEASE_RE.search(text) or "monetary" in ref or "fomc" in text.lower():
            return True
        return False

    first_line = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
    if _FOMC_PREVIEW_OR_WRAP_RE.search(first_line):
        return False
    return bool(_FOMC_POLICY_RELEASE_RE.search(text))


def is_fomc_thesis_narrative(
    narrative: str,
    supporting_event_ids: tuple[str, ...] = (),
) -> bool:
    """Return True when an active thesis originated from an FOMC/Fed policy release."""
    for ev_id in supporting_event_ids:
        low = ev_id.lower()
        if (
            low.startswith("fed:")
            or low.startswith("bundle:fed:")
            or _FED_MONETARY_DOC_RE.search(low)
        ):
            return True
    if _FOMC_PREVIEW_OR_WRAP_RE.search(narrative):
        return False
    return bool(_FOMC_POLICY_RELEASE_RE.search(narrative))


def is_pullback_exempt_from_chase_5m(
    traj: PriceTrajectorySummary,
    *,
    side_sign: Decimal,
    same_dir_5m_pips: Decimal,
) -> bool:
    """Return True when price is actively pulling back off the 15m extreme rather than chasing.

    Prevents the rolling 5-minute window from falsely rejecting textbook pullback entries
    (e.g. shorting after a +4.8p 1m bounce that has already retraced +7.8p off the 15m low,
    even though the rolling 5m delta is still negative from an earlier drop).
    """
    if traj.change_1m_pips is None:
        return False
    pullback_1m_pips = -side_sign * traj.change_1m_pips
    if pullback_1m_pips < PULLBACK_EXEMPT_MIN_1M_PIPS:
        return False
    if side_sign < Decimal("0"):
        extreme_px = traj.window_15m_low_mid
        if extreme_px is None:
            return False
        retrace_pips = (traj.current_mid - extreme_px) / EURUSD_PIP
    else:
        extreme_px = traj.window_15m_high_mid
        if extreme_px is None:
            return False
        retrace_pips = (extreme_px - traj.current_mid) / EURUSD_PIP
    min_retrace = max(
        PULLBACK_EXEMPT_MIN_RETRACE_15M_PIPS,
        same_dir_5m_pips * PULLBACK_EXEMPT_RETRACE_5M_RATIO,
    )
    return retrace_pips >= min_retrace


def trading_day_window(
    ts: datetime,
    *,
    tz_name: str = "America/New_York",
    close_hour: int = 16,
    close_minute: int = 55,
    rollover_hour: int = 17,
    rollover_minute: int = 0,
) -> tuple[str, datetime, datetime, datetime]:
    """Return (session_day_iso, session_start_utc, daily_close_cutoff_utc, session_rollover_utc)."""
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("Trading day calculation requires timezone-aware timestamp")
    zone = ZoneInfo(tz_name)
    local_dt = ts.astimezone(zone)
    rollover_t = time(rollover_hour, rollover_minute)
    if local_dt.time() >= rollover_t:
        session_date = local_dt.date() + timedelta(days=1)
    else:
        session_date = local_dt.date()
    prev_date = session_date - timedelta(days=1)
    start_local = datetime.combine(prev_date, rollover_t, tzinfo=zone)
    close_local = datetime.combine(session_date, time(close_hour, close_minute), tzinfo=zone)
    end_local = datetime.combine(session_date, rollover_t, tzinfo=zone)
    if close_local > end_local:
        close_local -= timedelta(days=1)
    return (
        session_date.isoformat(),
        start_local.astimezone(UTC),
        close_local.astimezone(UTC),
        end_local.astimezone(UTC),
    )


def is_in_daily_close_window(
    ts: datetime,
    *,
    tz_name: str = "America/New_York",
    close_hour: int = 16,
    close_minute: int = 55,
    rollover_hour: int = 17,
    rollover_minute: int = 0,
) -> bool:
    """True when current timestamp is at or after the session daily close cutoff before rollover."""
    _, _, close_utc, rollover_utc = trading_day_window(
        ts,
        tz_name=tz_name,
        close_hour=close_hour,
        close_minute=close_minute,
        rollover_hour=rollover_hour,
        rollover_minute=rollover_minute,
    )
    ts_utc = ts.astimezone(UTC)
    return close_utc <= ts_utc < rollover_utc


def is_in_pre_close_entry_cutoff(
    ts: datetime,
    *,
    tz_name: str = "America/New_York",
    close_hour: int = 16,
    close_minute: int = 55,
    rollover_hour: int = 17,
    rollover_minute: int = 0,
    entry_cutoff_minutes_before_close: int = 0,
) -> bool:
    """True during the pre-close buffer before NY daily close where new risk-increasing entries are paused."""
    if entry_cutoff_minutes_before_close <= 0:
        return False
    _, _, close_utc, rollover_utc = trading_day_window(
        ts,
        tz_name=tz_name,
        close_hour=close_hour,
        close_minute=close_minute,
        rollover_hour=rollover_hour,
        rollover_minute=rollover_minute,
    )
    cutoff_start_utc = close_utc - timedelta(minutes=entry_cutoff_minutes_before_close)
    ts_utc = ts.astimezone(UTC)
    return cutoff_start_utc <= ts_utc < rollover_utc


class HardRiskEngine(Protocol):
    async def assess(
        self, decision: AgentDecision, current: PortfolioSnapshot, market: MarketSnapshot
    ) -> RiskAssessment:
        """Fail closed on missing/stale inputs, limit breaches or kill-switch activation.

        Enforce gross/net/per-asset exposure, loss limits, liquidity/spread,
        instrument eligibility and request rate independently of model rationale.
        Initial policy is approve/reject only; do not silently rewrite target exposure.
        Risk policy, quote freshness and account state must be checked again at dispatch.
        """
        ...


class RiskPolicy(Contract):
    policy_version: Identifier = "hard-risk-v2"
    allowed_instruments: tuple[Identifier, ...] = ("EUR/USD",)
    base_currency: Identifier = "USD"
    leverage: Decimal = Field(default=Decimal("1"), gt=0, le=1000)
    min_volume_eur: Decimal = Field(default=Decimal("1"), gt=0)
    max_volume_eur: Decimal = Field(default=Decimal("10000000"), gt=0)
    volume_step_eur: Decimal = Field(default=Decimal("1"), gt=0)
    max_position_weight: Decimal = Field(default=Decimal("0.25"), gt=0, le=1)
    max_gross_weight: Decimal = Field(default=Decimal("0.25"), gt=0, le=1)
    min_equity_usd: Decimal = Field(default=Decimal("9500"), gt=0)
    max_daily_loss_usd: Decimal = Field(default=Decimal("200"), gt=0)
    max_quote_age_ms: int = Field(default=2000, gt=0)
    max_spread_pips: Decimal = Field(default=Decimal("2.0"), gt=0)
    allow_zero_spread: bool = False
    allow_commission_bearing_zero_spread: bool = False
    require_verified_quote_provenance: bool = False
    assessment_ttl_seconds: int = Field(default=30, gt=0)
    trading_timezone: str = "America/New_York"
    daily_close_hour: int = Field(default=16, ge=0, le=23)
    daily_close_minute: int = Field(default=55, ge=0, le=59)
    rollover_hour: int = Field(default=17, ge=0, le=23)
    rollover_minute: int = Field(default=0, ge=0, le=59)
    entry_cutoff_minutes_before_close: int = Field(default=0, ge=0, le=360)
    kill_switch_active: bool = False
    block_unverified_decision_evidence: bool = True
    require_verified_decision_evidence: bool = False
    block_ambiguous_macro_semantics: bool = True
    max_macro_schedule_lag_seconds: float | None = Field(default=600.0, gt=0)
    max_observer_poll_gap_seconds: float | None = Field(default=None, gt=0)
    max_risk_per_trade_pct: Decimal | None = Field(default=None, gt=0, le=1)
    ex_ante_stop_loss_pips: Decimal | None = Field(default=None, gt=0)
    max_margin_utilization_pct: Decimal | None = Field(default=None, gt=0, le=1)
    estimated_slippage_bps: Decimal = Field(default=Decimal("0.25"), ge=0)
    estimated_commission_round_trip_per_million_usd: Decimal = Field(default=Decimal("6.0"), ge=0)
    estimated_fixed_fee_usd: Decimal = Field(default=Decimal("0"), ge=0)
    cap_quantity_by_risk_budget: bool = False
    allowed_entry_sessions: tuple[str, ...] | None = None
    allow_late_ny_fomc_events: bool = True
    max_same_direction_chase_5m_pips: Decimal | None = Field(default=None, gt=0)
    max_countertrend_htf_4h_pips: Decimal | None = Field(default=None, gt=0)

    def is_entry_session_allowed(
        self,
        ts: datetime,
        *,
        event: Event | None = None,
        thesis_origin_is_fomc: bool = False,
    ) -> tuple[bool, FXSession]:
        """Single source of truth for FX entry session gating across runtime pre-filter and risk gate.

        Allows `late_ny` entries exclusively for live Fed/FOMC monetary policy releases (and pullback
        reviews linked to an active FOMC thesis) when `allow_late_ny_fomc_events=True`. Pre-close
        cutoff (`14:55 America/New_York`) still applies independently.
        """
        fx_sess = classify_fx_session(ts)
        if self.allowed_entry_sessions is None:
            return True, fx_sess
        if fx_sess in self.allowed_entry_sessions:
            return True, fx_sess
        if (
            self.allow_late_ny_fomc_events
            and fx_sess == "late_ny"
            and (thesis_origin_is_fomc or is_fomc_or_fed_policy_event(event))
        ):
            return True, fx_sess
        return False, fx_sess

    @classmethod
    def pepperstone_razor_200(
        cls,
        *,
        kill_switch_active: bool = False,
        max_quote_age_ms: int = 2000,
        allow_commission_bearing_zero_spread: bool = True,
        max_risk_per_trade_pct: Decimal | None = None,
        ex_ante_stop_loss_pips: Decimal | None = None,
        max_margin_utilization_pct: Decimal | None = None,
        cap_quantity_by_risk_budget: bool = False,
        entry_cutoff_minutes_before_close: int = 120,
        allowed_entry_sessions: tuple[str, ...] | None = ("london", "overlap"),
        allow_late_ny_fomc_events: bool = True,
        max_same_direction_chase_5m_pips: Decimal | None = Decimal("4.0"),
        max_countertrend_htf_4h_pips: Decimal | None = Decimal("30.0"),
    ) -> "RiskPolicy":
        """Pepperstone Razor $200 USD Demo account standard: 200x leverage, 0.01..100 lots, controlled risk."""
        return cls(
            policy_version="pepperstone-razor-200-v1",
            leverage=Decimal("200"),
            min_volume_eur=Decimal("1000"),
            max_volume_eur=Decimal("10000000"),
            volume_step_eur=Decimal("1000"),
            max_position_weight=Decimal("0.25"),
            max_gross_weight=Decimal("0.25"),
            min_equity_usd=Decimal("140.00"),
            max_daily_loss_usd=Decimal("8.00"),
            max_quote_age_ms=max_quote_age_ms,
            max_spread_pips=Decimal("2.0"),
            allow_commission_bearing_zero_spread=allow_commission_bearing_zero_spread,
            kill_switch_active=kill_switch_active,
            max_risk_per_trade_pct=max_risk_per_trade_pct,
            ex_ante_stop_loss_pips=ex_ante_stop_loss_pips,
            max_margin_utilization_pct=max_margin_utilization_pct,
            cap_quantity_by_risk_budget=cap_quantity_by_risk_budget,
            entry_cutoff_minutes_before_close=entry_cutoff_minutes_before_close,
            allowed_entry_sessions=allowed_entry_sessions,
            allow_late_ny_fomc_events=allow_late_ny_fomc_events,
            max_same_direction_chase_5m_pips=max_same_direction_chase_5m_pips,
            max_countertrend_htf_4h_pips=max_countertrend_htf_4h_pips,
        )

    @classmethod
    def pepperstone_razor_200_guarded(
        cls,
        *,
        kill_switch_active: bool = False,
        max_quote_age_ms: int = 2000,
        max_risk_per_trade_pct: Decimal = Decimal("0.02"),
        ex_ante_stop_loss_pips: Decimal = Decimal("14.0"),
        max_margin_utilization_pct: Decimal = Decimal("0.25"),
        cap_quantity_by_risk_budget: bool = True,
        entry_cutoff_minutes_before_close: int = 120,
        allowed_entry_sessions: tuple[str, ...] | None = ("london", "overlap"),
        allow_late_ny_fomc_events: bool = True,
        max_same_direction_chase_5m_pips: Decimal | None = Decimal("4.0"),
        max_countertrend_htf_4h_pips: Decimal | None = Decimal("30.0"),
    ) -> "RiskPolicy":
        """Pepperstone Razor $200 USD Demo profile with explicit q-dependent ex-ante risk-budget sizing."""
        return cls.pepperstone_razor_200(
            kill_switch_active=kill_switch_active,
            max_quote_age_ms=max_quote_age_ms,
            max_risk_per_trade_pct=max_risk_per_trade_pct,
            ex_ante_stop_loss_pips=ex_ante_stop_loss_pips,
            max_margin_utilization_pct=max_margin_utilization_pct,
            cap_quantity_by_risk_budget=cap_quantity_by_risk_budget,
            entry_cutoff_minutes_before_close=entry_cutoff_minutes_before_close,
            allowed_entry_sessions=allowed_entry_sessions,
            allow_late_ny_fomc_events=allow_late_ny_fomc_events,
            max_same_direction_chase_5m_pips=max_same_direction_chase_5m_pips,
            max_countertrend_htf_4h_pips=max_countertrend_htf_4h_pips,
        )

    def ex_ante_trade_risk(
        self,
        *,
        quantity_eur: Decimal,
        current_equity: Decimal,
        mid_price: Decimal,
        spread_pips: Decimal = Decimal("0"),
        stop_loss_pips: Decimal | None = None,
    ) -> ExAnteTradeRiskMetrics:
        eff_stop = (
            stop_loss_pips
            if stop_loss_pips is not None
            else (self.ex_ante_stop_loss_pips or Decimal("0"))
        )
        budget = (
            current_equity * self.max_risk_per_trade_pct
            if self.max_risk_per_trade_pct is not None and current_equity > Decimal("0")
            else None
        )
        return compute_ex_ante_trade_risk(
            quantity_eur=quantity_eur,
            current_equity=current_equity,
            mid_price=mid_price,
            leverage=self.leverage,
            stop_loss_pips=eff_stop,
            spread_pips=spread_pips,
            estimated_slippage_bps=self.estimated_slippage_bps,
            estimated_commission_round_trip_per_million_usd=self.estimated_commission_round_trip_per_million_usd,
            fixed_fees_usd=self.estimated_fixed_fee_usd,
            risk_budget_usd=budget,
        )

    def quantize_target_quantity_eur(
        self,
        current_equity: Decimal,
        mid_price: Decimal,
        target_weight: Decimal,
        *,
        spread_pips: Decimal = Decimal("0"),
    ) -> Decimal:
        base_qty = quantize_target_quantity_eur(
            current_equity,
            mid_price,
            target_weight,
            leverage=self.leverage,
            volume_step_eur=self.volume_step_eur,
            min_volume_eur=self.min_volume_eur,
            max_volume_eur=self.max_volume_eur,
            max_position_weight=self.max_position_weight,
        )
        if (
            not self.cap_quantity_by_risk_budget
            or base_qty == Decimal("0")
            or self.max_risk_per_trade_pct is None
            or self.ex_ante_stop_loss_pips is None
        ):
            return base_qty
        budget_qty = quantize_risk_budget_quantity_eur(
            current_equity=current_equity,
            mid_price=mid_price,
            risk_budget_usd=current_equity * self.max_risk_per_trade_pct,
            stop_loss_pips=self.ex_ante_stop_loss_pips,
            direction_sign=1 if target_weight > Decimal("0") else -1,
            leverage=self.leverage,
            volume_step_eur=self.volume_step_eur,
            min_volume_eur=self.min_volume_eur,
            max_volume_eur=self.max_volume_eur,
            max_position_weight=self.max_position_weight,
            max_margin_utilization_pct=self.max_margin_utilization_pct,
            spread_pips=spread_pips,
            estimated_slippage_bps=self.estimated_slippage_bps,
            estimated_commission_round_trip_per_million_usd=self.estimated_commission_round_trip_per_million_usd,
            fixed_fees_usd=self.estimated_fixed_fee_usd,
        )
        if abs(budget_qty) < abs(base_qty):
            return budget_qty
        return base_qty

    def classify_exposure_change(
        self,
        current_qty: Decimal,
        current_equity: Decimal,
        mid_price: Decimal | None,
        target_weight: Decimal,
    ) -> ExposureChangeKind:
        return classify_exposure_change(
            current_qty,
            current_equity,
            mid_price,
            target_weight,
            leverage=self.leverage,
            volume_step_eur=self.volume_step_eur,
            min_volume_eur=self.min_volume_eur,
            max_volume_eur=self.max_volume_eur,
            max_position_weight=self.max_position_weight,
        )

    def quote_quality_policy(self, instrument: str = "EUR/USD") -> QuoteQualityPolicy:
        return QuoteQualityPolicy(
            instrument=instrument,
            max_quote_age_ms=self.max_quote_age_ms,
            max_spread_pips=self.max_spread_pips,
            allow_zero_spread=self.allow_zero_spread,
            allow_commission_bearing_zero_spread=self.allow_commission_bearing_zero_spread,
            require_verified_provenance=self.require_verified_quote_provenance,
        )


class DeterministicHardRiskEngine:
    """Approve or reject a proposed target portfolio without rewriting model exposure."""

    def __init__(
        self,
        policy: RiskPolicy = RiskPolicy(),
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.policy = RiskPolicy.model_validate_json(policy.model_dump_json())
        self.clock = clock

    async def assess(
        self,
        decision: AgentDecision,
        current: PortfolioSnapshot,
        market: MarketSnapshot,
        *,
        prior_theses: tuple[Thesis, ...] = (),
        source_stale_reason: str | None = None,
        event: Event | None = None,
    ) -> RiskAssessment:
        decision = AgentDecision.model_validate_json(decision.model_dump_json())
        current = PortfolioSnapshot.model_validate_json(current.model_dump_json())
        market = MarketSnapshot.model_validate_json(market.model_dump_json())
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("Hard risk clock must be timezone-aware")
        checked_at = now.astimezone(UTC)
        reasons: list[str] = []

        target = decision.target
        if target is None:
            reasons.append("missing_target_portfolio")
            return self._build_assessment(
                decision_id=decision.decision_id,
                target_id="none",
                snapshot_id=current.snapshot_id,
                checked_at=checked_at,
                reasons=reasons,
            )

        if checked_at < decision.completed_at or checked_at >= decision.valid_until:
            reasons.append("decision_expired")

        if (
            decision.based_on_snapshot_id != current.snapshot_id
            or target.based_on_snapshot_id != current.snapshot_id
        ):
            reasons.append("snapshot_mismatch")

        if current.pending_order_ids:
            reasons.append("pending_orders_outstanding")

        if current.base_currency != self.policy.base_currency:
            reasons.append("unsupported_base_currency")

        allowed = set(self.policy.allowed_instruments)
        held_by_instrument = {
            held.instrument: held.quantity for held in current.positions if held.quantity != 0
        }
        target_by_instrument = {pos.instrument: pos for pos in target.positions}
        for held_inst in held_by_instrument:
            if held_inst not in target_by_instrument:
                reasons.append("omitted_held_instrument")
                break

        gross_weight = Decimal("0")
        effective_theses: dict[str, Thesis] = {t.thesis_id: t for t in prior_theses}
        for change in decision.thesis_changes:
            effective_theses[change.thesis.thesis_id] = change.thesis

        quotes_by_instrument = {q.instrument: q for q in market.quotes}
        increases_risk = False
        has_reversal = False
        approved_eurusd_qty: Decimal | None = None

        for pos in target.positions:
            gross_weight += abs(pos.weight)
            if pos.instrument not in allowed:
                reasons.append("ineligible_instrument")
            if abs(pos.weight) > self.policy.max_position_weight:
                reasons.append("per_asset_weight_limit_exceeded")

            quote_check = validate_market_quote(
                market,
                as_of=checked_at,
                policy=self.policy.quote_quality_policy(pos.instrument),
            )
            if not quote_check.valid:
                reasons.append(quote_check.reason)

            quote = quotes_by_instrument.get(pos.instrument)
            mid_price = (quote.bid + quote.ask) / Decimal("2") if quote is not None else None
            current_qty = held_by_instrument.get(pos.instrument, Decimal("0"))
            change_kind = self.policy.classify_exposure_change(
                current_qty, current.equity, mid_price, pos.weight
            )
            if change_kind in ("risk_increasing", "reversal_risk_increasing"):
                increases_risk = True
            if change_kind == "reversal_risk_increasing":
                has_reversal = True

            if pos.instrument == "EUR/USD" and pos.weight == Decimal("0"):
                approved_eurusd_qty = Decimal("0")

            if (
                pos.weight != Decimal("0")
                and mid_price is not None
                and mid_price > Decimal("0")
                and current.equity > Decimal("0")
            ):
                spread_pips = (
                    (quote.ask - quote.bid) / EURUSD_PIP
                    if quote is not None and quote.ask >= quote.bid
                    else Decimal("0")
                )
                desired_qty = self.policy.quantize_target_quantity_eur(
                    current.equity, mid_price, pos.weight, spread_pips=spread_pips
                )
                if pos.instrument == "EUR/USD":
                    approved_eurusd_qty = desired_qty
                if abs(desired_qty) < self.policy.min_volume_eur:
                    reasons.append("below_minimum_trade_volume")
                elif abs(desired_qty) > self.policy.max_volume_eur:
                    reasons.append("exceeds_maximum_trade_volume")
                elif change_kind in ("risk_increasing", "reversal_risk_increasing"):
                    ex_ante = self.policy.ex_ante_trade_risk(
                        quantity_eur=desired_qty,
                        current_equity=current.equity,
                        mid_price=mid_price,
                        spread_pips=spread_pips,
                    )
                    if not ex_ante.within_risk_budget:
                        reasons.append("ex_ante_stop_risk_exceeds_budget")
                    if (
                        self.policy.max_margin_utilization_pct is not None
                        and ex_ante.margin_utilization_pct > self.policy.max_margin_utilization_pct
                    ):
                        reasons.append("margin_utilization_exceeds_limit")

            if pos.weight == Decimal("0") and current_qty == Decimal("0"):
                reasons.append("close_target_without_open_position")

            for tid in pos.thesis_ids:
                thesis = effective_theses.get(tid)
                if thesis is None or pos.instrument not in thesis.instruments:
                    reasons.append("missing_active_thesis_backing")
                    break
                if pos.weight != Decimal("0") and (
                    thesis.status != "active" or thesis.review_at <= checked_at
                ):
                    reasons.append("missing_active_thesis_backing")
                    break

        if not target.positions:
            reasons.append("empty_target_positions")

        # Risk-increasing actions (open, add, or reversal) are blocked by kill switch,
        # daily loss limits, minimum equity floor, unreliable position valuation,
        # pending protective exits, and daily close cutoff window.
        # Purely risk-reducing actions (CLOSE or partial reduction) remain permitted.
        if increases_risk:
            if self.policy.block_unverified_decision_evidence:
                if decision.evidence_verification_status in (
                    "contradicted_price_direction",
                    "missing_short_window_coverage",
                    "unverified_numeric_claim",
                ):
                    reasons.append(
                        f"unverified_decision_evidence:{decision.evidence_verification_status}"
                    )
                elif (
                    self.policy.require_verified_decision_evidence
                    and decision.evidence_verification_status != "verified"
                ):
                    reasons.append(
                        f"unverified_decision_evidence:{decision.evidence_verification_status}"
                    )
            if event is not None and event.source_type != "internal_review":
                if (
                    self.policy.block_ambiguous_macro_semantics
                    and event.macro_semantics is not None
                    and event.macro_semantics.surprise_status == "ambiguous"
                ):
                    reasons.append(
                        f"ambiguous_macro_semantics:{event.macro_semantics.semantics_status}"
                    )
                sched_lag = event.schedule_lag_seconds
                pub_lag = event.publication_lag_seconds
                if event.is_delayed_catchup:
                    reasons.append("delayed_event_catchup_blocks_new_risk")
                elif (
                    self.policy.max_macro_schedule_lag_seconds is not None
                    and sched_lag is not None
                    and sched_lag > self.policy.max_macro_schedule_lag_seconds
                ):
                    reasons.append("delayed_event_catchup_blocks_new_risk")
                elif (
                    self.policy.max_observer_poll_gap_seconds is not None
                    and event.poll_gap_seconds is not None
                    and event.poll_gap_seconds > self.policy.max_observer_poll_gap_seconds
                    and (
                        (
                            pub_lag is not None
                            and pub_lag > self.policy.max_observer_poll_gap_seconds
                        )
                        or (
                            sched_lag is not None
                            and sched_lag > self.policy.max_observer_poll_gap_seconds
                        )
                    )
                ):
                    reasons.append("delayed_event_catchup_blocks_new_risk")
            if source_stale_reason is not None:
                reasons.append(f"stale_or_degraded_source_blocks_new_risk:{source_stale_reason}")
            if self.policy.kill_switch_active:
                reasons.append(
                    "reversal_blocked_by_kill_switch" if has_reversal else "kill_switch_active"
                )
            if held_by_instrument and not current.valuation_valid:
                reasons.append("unreliable_position_valuation")
            if not current.daily_baseline_valid:
                reasons.append("daily_baseline_unconfirmed")
            if current.pending_exit_reason is not None:
                reasons.append("protective_exit_pending")
            if (
                current.daily_loss_limit_triggered
                or current.daily_pnl_usd <= -self.policy.max_daily_loss_usd
            ):
                reasons.append(
                    "reversal_blocked_by_daily_loss_limit"
                    if has_reversal
                    else "daily_loss_limit_exceeded"
                )
            if current.equity < self.policy.min_equity_usd:
                reasons.append("equity_below_minimum_floor")
            if is_in_daily_close_window(
                checked_at,
                tz_name=self.policy.trading_timezone,
                close_hour=self.policy.daily_close_hour,
                close_minute=self.policy.daily_close_minute,
                rollover_hour=self.policy.rollover_hour,
                rollover_minute=self.policy.rollover_minute,
            ):
                reasons.append("daily_close_cutoff_active")
            elif is_in_pre_close_entry_cutoff(
                checked_at,
                tz_name=self.policy.trading_timezone,
                close_hour=self.policy.daily_close_hour,
                close_minute=self.policy.daily_close_minute,
                rollover_hour=self.policy.rollover_hour,
                rollover_minute=self.policy.rollover_minute,
                entry_cutoff_minutes_before_close=self.policy.entry_cutoff_minutes_before_close,
            ):
                reasons.append("pre_close_entry_cutoff_active")
            if self.policy.allowed_entry_sessions is not None:
                thesis_is_fomc = False
                if event is not None and event.source_type == "internal_review":
                    for pos in target.positions:
                        if pos.weight == Decimal("0"):
                            continue
                        for tid in pos.thesis_ids:
                            th = effective_theses.get(tid)
                            if th is not None and is_fomc_thesis_narrative(
                                th.narrative, th.supporting_event_ids
                            ):
                                thesis_is_fomc = True
                                break
                        if thesis_is_fomc:
                            break
                sess_allowed, fx_sess = self.policy.is_entry_session_allowed(
                    checked_at,
                    event=event,
                    thesis_origin_is_fomc=thesis_is_fomc,
                )
                if not sess_allowed:
                    reasons.append(f"entry_blocked_outside_allowed_session:{fx_sess}")
            eur_pos = next(
                (
                    p
                    for p in target.positions
                    if p.instrument == "EUR/USD" and p.weight != Decimal("0")
                ),
                None,
            )
            traj = market.price_trajectory
            if eur_pos is not None and traj is not None:
                side_sign = Decimal("1") if eur_pos.weight > Decimal("0") else Decimal("-1")
                if (
                    self.policy.max_same_direction_chase_5m_pips is not None
                    and traj.change_5m_pips is not None
                ):
                    same_dir_5m = side_sign * traj.change_5m_pips
                    if same_dir_5m > self.policy.max_same_direction_chase_5m_pips and not (
                        is_pullback_exempt_from_chase_5m(
                            traj,
                            side_sign=side_sign,
                            same_dir_5m_pips=same_dir_5m,
                        )
                    ):
                        reasons.append("chase_5m_move_exceeds_limit")
                if (
                    self.policy.max_countertrend_htf_4h_pips is not None
                    and traj.change_240m_pips is not None
                ):
                    if (
                        eur_pos.weight > Decimal("0")
                        and traj.change_240m_pips <= -self.policy.max_countertrend_htf_4h_pips
                    ) or (
                        eur_pos.weight < Decimal("0")
                        and traj.change_240m_pips >= self.policy.max_countertrend_htf_4h_pips
                    ):
                        reasons.append("extreme_htf_4h_countertrend_blocked")

        if gross_weight > self.policy.max_gross_weight:
            reasons.append("gross_weight_limit_exceeded")

        deduped = list(dict.fromkeys(reasons))
        return self._build_assessment(
            decision_id=decision.decision_id,
            target_id=target.target_id,
            snapshot_id=current.snapshot_id,
            checked_at=checked_at,
            reasons=deduped,
            approved_quantity_eur=approved_eurusd_qty if len(deduped) == 0 else None,
        )

    def _build_assessment(
        self,
        *,
        decision_id: str,
        target_id: str,
        snapshot_id: str,
        checked_at: datetime,
        reasons: list[str],
        approved_quantity_eur: Decimal | None = None,
    ) -> RiskAssessment:
        approved = len(reasons) == 0
        return RiskAssessment(
            assessment_id=str(uuid4()),
            decision_id=decision_id,
            target_id=target_id,
            checked_snapshot_id=snapshot_id,
            policy_version=self.policy.policy_version,
            checked_at=checked_at,
            valid_until=checked_at + timedelta(seconds=self.policy.assessment_ttl_seconds),
            outcome="approve" if approved else "reject",
            reasons=("all_hard_risk_checks_passed",) if approved else tuple(reasons),
            approved_quantity_eur=approved_quantity_eur if approved else None,
        )


CapitalLadderPhase = Literal["halted", "phase1", "phase2", "phase3", "phase3_taper"]


class CapitalLadderStatus(Contract):
    """Evaluated Blueprint v3 3-Phase Capital Ladder state for a given account equity."""

    equity_usd: Decimal
    phase: CapitalLadderPhase
    risk_per_trade_pct: Decimal = Field(ge=0, le=Decimal("0.05"))
    unlocked_instruments: tuple[Identifier, ...] = ()
    xauusd_unlocked: bool = False
    pyramid_enabled: bool = False
    exit_mode: Literal["QM_Full10E", "QM_Split10E", "QM_Full20E_Pyr"] = "QM_Full10E"
    distance_to_phase2_usd: Decimal = Field(ge=0)
    distance_to_phase3_usd: Decimal = Field(ge=0)


class CapitalLadderPolicy(Contract):
    """Blueprint v3 3-Phase small-account Capital Ladder ($125 Live / $160 Demo -> $220 -> $600+).

    Hard caps are strictly enforced at construction: per-trade risk cannot exceed 5.0%
    (empirical 2yr MC proved 8% lowers terminal equity while jumping bust risk to 19.5%).
    """

    policy_version: Identifier = "capital-ladder-v3"
    min_equity_usd: Decimal = Field(default=Decimal("35.00"), gt=0)
    phase2_unlock_equity_usd: Decimal = Field(default=Decimal("220.00"), gt=0)
    phase3_equity_usd: Decimal = Field(default=Decimal("600.00"), gt=0)
    phase3_taper_equity_usd: Decimal = Field(default=Decimal("1500.00"), gt=0)
    phase1_risk_pct: Decimal = Field(default=Decimal("0.05"), gt=0, le=Decimal("0.05"))
    phase2_risk_pct: Decimal = Field(default=Decimal("0.05"), gt=0, le=Decimal("0.05"))
    phase3_risk_pct: Decimal = Field(default=Decimal("0.04"), gt=0, le=Decimal("0.05"))
    phase3_taper_risk_pct: Decimal = Field(default=Decimal("0.025"), gt=0, le=Decimal("0.05"))
    max_simultaneous_risk_pct: Decimal = Field(default=Decimal("0.12"), gt=0, le=Decimal("0.20"))
    max_margin_utilization_pct: Decimal = Field(default=Decimal("0.70"), gt=0, le=Decimal("0.85"))
    max_daily_loss_pct: Decimal = Field(default=Decimal("0.12"), gt=0, le=Decimal("0.25"))
    max_open_positions_per_symbol: int = Field(default=1, ge=1, le=2)
    phase1_instruments: tuple[Identifier, ...] = ("EUR/USD", "NAS100", "USD/JPY")
    phase2_instruments: tuple[Identifier, ...] = ("EUR/USD", "NAS100", "USD/JPY", "XAU/USD")
    require_demo_only: bool = True
    allow_late_ny_fomc_events: bool = True
    allowed_macro_sessions: tuple[str, ...] = ("london", "overlap")
    entry_cutoff_minutes_before_close: int = Field(default=120, ge=0, le=360)
    trading_timezone: str = "America/New_York"
    daily_close_hour: int = Field(default=16, ge=0, le=23)
    daily_close_minute: int = Field(default=55, ge=0, le=59)
    rollover_hour: int = Field(default=17, ge=0, le=23)
    rollover_minute: int = Field(default=0, ge=0, le=59)
    max_quote_age_ms: int = Field(default=5000, gt=0)
    allow_commission_bearing_zero_spread: bool = True
    kill_switch_active: bool = False

    @model_validator(mode="after")
    def _validate_thresholds(self) -> Self:
        if not (
            self.min_equity_usd
            < self.phase2_unlock_equity_usd
            < self.phase3_equity_usd
            < self.phase3_taper_equity_usd
        ):
            raise ValueError("Capital ladder equity thresholds must be strictly increasing")
        return self

    def evaluate_tier(self, equity_usd: Decimal) -> CapitalLadderStatus:
        """Deterministically resolve active Capital Ladder phase, risk fraction, and asset unlocks."""
        dist_p2 = max(Decimal("0"), self.phase2_unlock_equity_usd - equity_usd)
        dist_p3 = max(Decimal("0"), self.phase3_equity_usd - equity_usd)
        if equity_usd < self.min_equity_usd:
            return CapitalLadderStatus(
                equity_usd=equity_usd,
                phase="halted",
                risk_per_trade_pct=Decimal("0"),
                unlocked_instruments=(),
                xauusd_unlocked=False,
                pyramid_enabled=False,
                exit_mode="QM_Full10E",
                distance_to_phase2_usd=dist_p2,
                distance_to_phase3_usd=dist_p3,
            )
        if equity_usd < self.phase2_unlock_equity_usd:
            return CapitalLadderStatus(
                equity_usd=equity_usd,
                phase="phase1",
                risk_per_trade_pct=self.phase1_risk_pct,
                unlocked_instruments=self.phase1_instruments,
                xauusd_unlocked=False,
                pyramid_enabled=False,
                exit_mode="QM_Full10E",
                distance_to_phase2_usd=dist_p2,
                distance_to_phase3_usd=dist_p3,
            )
        if equity_usd < self.phase3_equity_usd:
            return CapitalLadderStatus(
                equity_usd=equity_usd,
                phase="phase2",
                risk_per_trade_pct=self.phase2_risk_pct,
                unlocked_instruments=self.phase2_instruments,
                xauusd_unlocked="XAU/USD" in self.phase2_instruments,
                pyramid_enabled=True,
                exit_mode="QM_Full20E_Pyr",
                distance_to_phase2_usd=Decimal("0"),
                distance_to_phase3_usd=dist_p3,
            )
        if equity_usd < self.phase3_taper_equity_usd:
            return CapitalLadderStatus(
                equity_usd=equity_usd,
                phase="phase3",
                risk_per_trade_pct=self.phase3_risk_pct,
                unlocked_instruments=self.phase2_instruments,
                xauusd_unlocked="XAU/USD" in self.phase2_instruments,
                pyramid_enabled=True,
                exit_mode="QM_Full20E_Pyr",
                distance_to_phase2_usd=Decimal("0"),
                distance_to_phase3_usd=Decimal("0"),
            )
        return CapitalLadderStatus(
            equity_usd=equity_usd,
            phase="phase3_taper",
            risk_per_trade_pct=self.phase3_taper_risk_pct,
            unlocked_instruments=self.phase2_instruments,
            xauusd_unlocked="XAU/USD" in self.phase2_instruments,
            pyramid_enabled=True,
            exit_mode="QM_Full20E_Pyr",
            distance_to_phase2_usd=Decimal("0"),
            distance_to_phase3_usd=Decimal("0"),
        )


class PortfolioRiskAssessment(Contract):
    """Deterministic multi-asset hard risk decision produced by `PortfolioHardRiskEngine`."""

    assessment_id: Identifier
    instrument: Identifier
    broker_symbol: Identifier
    side: Literal["buy", "sell"]
    checked_at: datetime
    outcome: Literal["approve", "reject"]
    reasons: tuple[str, ...] = Field(min_length=1)
    ladder: CapitalLadderStatus
    sizing: InstrumentSizingResult | None = None
    approved_quantity: Decimal | None = None


class PortfolioHardRiskEngine:
    """Blueprint v3 multi-asset hard risk gate enforcing Demo lock, Capital Ladder, and Margin-Clamp."""

    def __init__(
        self,
        policy: CapitalLadderPolicy = CapitalLadderPolicy(),
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self.policy = CapitalLadderPolicy.model_validate_json(policy.model_dump_json())
        self.clock = clock

    def assess_entry(
        self,
        *,
        instrument: str,
        side: Literal["buy", "sell"],
        stop_loss_price: Decimal,
        portfolio: PortfolioSnapshot,
        market: MarketSnapshot,
        free_margin_usd: Decimal,
        open_risk_usd: Decimal = Decimal("0"),
        is_live_account: bool = False,
        track: Literal["macro", "structural_orb"] = "macro",
        event: Event | None = None,
        thesis_origin_is_fomc: bool = False,
        spec_override: InstrumentSpec | None = None,
    ) -> PortfolioRiskAssessment:
        """Fail-closed multi-asset risk check and Margin-Clamp sizing for a proposed new entry."""
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("PortfolioHardRiskEngine clock must be timezone-aware")
        checked_at = now.astimezone(UTC)
        canon = canonicalize_instrument(instrument)
        spec = spec_override or get_instrument_spec(canon)
        ladder = self.policy.evaluate_tier(portfolio.equity)
        reasons: list[str] = []

        if self.policy.require_demo_only and is_live_account:
            reasons.append("live_account_forbidden")
        if self.policy.kill_switch_active:
            reasons.append("kill_switch_active")
        if spec is None:
            reasons.append(f"unsupported_instrument:{canon}")
            return PortfolioRiskAssessment(
                assessment_id=str(uuid4()),
                instrument=canon,
                broker_symbol=canon.replace("/", ""),
                side=side,
                checked_at=checked_at,
                outcome="reject",
                reasons=tuple(dict.fromkeys(reasons)),
                ladder=ladder,
            )

        if ladder.phase == "halted":
            reasons.append("equity_below_minimum_floor")
        elif canon not in ladder.unlocked_instruments:
            reasons.append(f"capital_ladder_instrument_locked:{ladder.phase}:{canon}")

        if portfolio.pending_order_ids:
            reasons.append("pending_orders_outstanding")
        if not portfolio.daily_baseline_valid:
            reasons.append("daily_baseline_unconfirmed")
        if portfolio.pending_exit_reason is not None:
            reasons.append("protective_exit_pending")
        max_daily_loss_usd = (
            portfolio.daily_baseline_equity_usd or portfolio.equity
        ) * self.policy.max_daily_loss_pct
        if portfolio.daily_loss_limit_triggered or portfolio.daily_pnl_usd <= -max_daily_loss_usd:
            reasons.append("daily_loss_limit_exceeded")

        open_same_symbol = sum(
            1
            for p in portfolio.positions
            if canonicalize_instrument(p.instrument) == canon and p.quantity != Decimal("0")
        )
        if open_same_symbol >= self.policy.max_open_positions_per_symbol:
            reasons.append("max_open_positions_per_symbol_reached")

        if is_in_daily_close_window(
            checked_at,
            tz_name=self.policy.trading_timezone,
            close_hour=self.policy.daily_close_hour,
            close_minute=self.policy.daily_close_minute,
            rollover_hour=self.policy.rollover_hour,
            rollover_minute=self.policy.rollover_minute,
        ):
            reasons.append("daily_close_cutoff_active")
        elif is_in_pre_close_entry_cutoff(
            checked_at,
            tz_name=self.policy.trading_timezone,
            close_hour=self.policy.daily_close_hour,
            close_minute=self.policy.daily_close_minute,
            rollover_hour=self.policy.rollover_hour,
            rollover_minute=self.policy.rollover_minute,
            entry_cutoff_minutes_before_close=self.policy.entry_cutoff_minutes_before_close,
        ):
            reasons.append("pre_close_entry_cutoff_active")

        if track == "macro":
            fx_sess = classify_fx_session(checked_at)
            sess_ok = fx_sess in self.policy.allowed_macro_sessions or (
                self.policy.allow_late_ny_fomc_events
                and fx_sess == "late_ny"
                and (thesis_origin_is_fomc or is_fomc_or_fed_policy_event(event))
            )
            if not sess_ok:
                reasons.append(f"entry_blocked_outside_allowed_session:{fx_sess}")

        qc = validate_market_quote(
            market,
            as_of=checked_at,
            policy=QuoteQualityPolicy(
                instrument=canon,
                max_quote_age_ms=self.policy.max_quote_age_ms,
                max_spread_pips=spec.max_spread_pips,
                allow_commission_bearing_zero_spread=self.policy.allow_commission_bearing_zero_spread,
            ),
        )
        if not qc.valid or qc.quote is None:
            reasons.append(qc.reason)
            return PortfolioRiskAssessment(
                assessment_id=str(uuid4()),
                instrument=canon,
                broker_symbol=spec.broker_symbol,
                side=side,
                checked_at=checked_at,
                outcome="reject",
                reasons=tuple(dict.fromkeys(reasons)),
                ladder=ladder,
            )

        entry_px = qc.quote.ask if side == "buy" else qc.quote.bid
        if (side == "buy" and stop_loss_price >= entry_px) or (
            side == "sell" and stop_loss_price <= entry_px
        ):
            reasons.append("invalid_stop_loss_side")

        max_portfolio_risk_usd = portfolio.equity * self.policy.max_simultaneous_risk_pct
        remaining_risk_usd = max(
            Decimal("0"), max_portfolio_risk_usd - max(open_risk_usd, Decimal("0"))
        )
        if remaining_risk_usd <= Decimal("0"):
            reasons.append("portfolio_simultaneous_risk_cap_exceeded")

        sizing: InstrumentSizingResult | None = None
        if not reasons:
            sizing = quantize_instrument_volume(
                spec,
                side=side,
                equity_usd=portfolio.equity,
                free_margin_usd=free_margin_usd,
                entry_price=entry_px,
                stop_loss_price=stop_loss_price,
                risk_pct=ladder.risk_per_trade_pct,
                max_margin_utilization_pct=self.policy.max_margin_utilization_pct,
                remaining_portfolio_risk_usd=remaining_risk_usd,
            )
            if sizing.quantity < spec.min_volume:
                reasons.append(sizing.skipped_reason or "below_min_volume_for_risk_budget")

        deduped = tuple(dict.fromkeys(reasons))
        approved = len(deduped) == 0 and sizing is not None and sizing.quantity >= spec.min_volume
        return PortfolioRiskAssessment(
            assessment_id=str(uuid4()),
            instrument=canon,
            broker_symbol=spec.broker_symbol,
            side=side,
            checked_at=checked_at,
            outcome="approve" if approved else "reject",
            reasons=("all_portfolio_risk_checks_passed",) if approved else deduped,
            ladder=ladder,
            sizing=sizing,
            approved_quantity=sizing.signed_quantity if approved and sizing is not None else None,
        )
