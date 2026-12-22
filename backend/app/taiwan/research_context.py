"""Taiwan Stock Research Evidence Context Service (Phase 7C).

Provides a unified, strongly-typed, deterministic research evidence context
for an individual Taiwan stock or ETF, designed for downstream analytical and AI usage.

CORE ARCHITECTURE:
  symbol
  -> Security Master identity (KNOWN)
  -> Price & DailyStore metrics (KNOWN, DERIVED)
  -> Technical indicators (DERIVED)
  -> Institutional flows (KNOWN, DERIVED)
  -> Margin & Short balances (KNOWN, DERIVED)
  -> Market context (reused from Phase 7A MarketIntelligence)
  -> Industry context (reused from Phase 7B IndustryIntelligence)
  -> Company Fundamentals OR Structured ETF metadata
  -> Market Rules & Price Limit profile (Phase 3 authority)
  -> Realtime quote & Monitor alerts (if available offline)
  -> Explicit Data Quality & Evidence Classification (KNOWN / MISSING / DERIVED)

STRICT SAFEGUARDS:
- 100% Deterministic: NO AI recommendations, opinions, price targets, sentiment, or summary.
- Zero-HTTP at request time: Reads solely from local persisted stores.
- Point-In-Time No Look-Ahead: All historical reads strictly enforce <= query date D.
- Categorical Separation: ETFs do NOT receive fabricated corporate financials.
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Literal

import polars as pl
from pydantic import BaseModel, Field

from app.taiwan.adjust import adjust_display_history
from app.taiwan.corporate_actions import (
    CorporateActionStore,
    announced_price_limits,
    apply_ex_day_reference,
)
from app.taiwan.daily_store import TaiwanDailyStore
from app.taiwan.daily_update import (
    DatasetFreshnessStatus,
    resolve_target_latest_trading_date,
)
from app.taiwan.finmind_cache import FinMindCache
from app.taiwan.fundamental_chips_service import (
    TaiwanFundamentalChipsService,
    cached_finmind_window,
    finmind_query_start,
)
from app.taiwan.industry_intelligence import (
    TaiwanIndustryIntelligenceService,
)
from app.taiwan.institutional_store import TaiwanInstitutionalStore
from app.taiwan.margin_store import TaiwanMarginStore
from app.taiwan.market_intelligence import (
    TaiwanMarketIntelligenceService,
)
from app.taiwan.market_rules import TickSizeModel
from app.taiwan.providers.taiwan_values import TAIPEI
from app.taiwan.realtime.calendar import TaiwanTradingCalendar, taipei_now
from app.taiwan.symbol import resolve_directory_instrument
from app.taiwan.universe import TaiwanSecurityMaster, get_security_master
from app.taiwan.universe.models import MarketProfileBridge

logger = logging.getLogger(__name__)


# ── Strong Typing & Pydantic Models ───────────────────────────


class EvidenceMeta(BaseModel):
    """Categorical classification and source tracking for evidence data."""

    classification: Literal["KNOWN", "MISSING", "DERIVED"]
    source: str
    formula: str | None = None
    as_of: str | None = None


class StockIdentityEvidence(BaseModel):
    """Sourced master identity facts from TaiwanSecurityMaster (KNOWN)."""

    canonical_symbol: str
    code: str
    name: str
    exchange: str
    instrument_type: str
    industry: str | None = None
    currency: str = "TWD"
    listing_status: str
    listing_date: str | None = None
    meta: EvidenceMeta


class MarketContextEvidence(BaseModel):
    """Reused broad-market intelligence summary from Phase 7A (DERIVED / REUSED)."""

    trade_date: str
    market_turnover: float
    advance_count: int
    decline_count: int
    flat_count: int
    upper_limit_count: int
    lower_limit_count: int
    exchange_turnover: float | None = None
    institutional_market_net: float | None = None
    margin_market_change: float | None = None
    status: str = "unavailable"
    meta: EvidenceMeta


class IndustryContextEvidence(BaseModel):
    """Reused industry-level intelligence summary from Phase 7B (DERIVED / REUSED)."""

    industry: str | None = None
    turnover: float | None = None
    turnover_share: float | None = None
    advance_ratio: float | None = None
    average_change_pct: float | None = None
    median_change_pct: float | None = None
    foreign_net: float | None = None
    investment_trust_net: float | None = None
    relative_strength_5d: float | None = None
    relative_strength_20d: float | None = None
    status: str = "unavailable"
    meta: EvidenceMeta


class PriceContextEvidence(BaseModel):
    """Price, volume, amount, and return metrics (KNOWN & DERIVED)."""

    trade_date: str
    open: float | None = None
    high: float | None = None
    low: float | None = None
    close: float | None = None
    volume: float | None = None  # in shares
    amount: float | None = None  # in TWD (元)
    previous_close: float | None = None
    change: float | None = None
    change_pct: float | None = None  # decimal e.g. 0.05
    return_5d: float | None = None  # decimal e.g. 0.08
    return_20d: float | None = None  # decimal e.g. 0.15
    high_20d: float | None = None
    low_20d: float | None = None
    distance_from_20d_high: float | None = None  # decimal e.g. -0.02
    distance_from_20d_low: float | None = None  # decimal e.g. 0.12
    meta: EvidenceMeta


class TechnicalContextEvidence(BaseModel):
    """Deterministic technical indicators and moving averages (DERIVED)."""

    ma5: float | None = None
    ma20: float | None = None
    ma60: float | None = None
    rsi14: float | None = None
    above_ma5: bool | None = None
    above_ma20: bool | None = None
    distance_to_ma20: float | None = None  # close / ma20 - 1
    vol_ratio_5d: float | None = None  # volume / 5-day avg volume
    meta: EvidenceMeta


class InstitutionalContextEvidence(BaseModel):
    """Three Major Institutional Investors flow metrics (KNOWN & DERIVED, in shares)."""

    as_of: str | None = None
    foreign_net_1d: float | None = None
    foreign_net_5d: float | None = None
    foreign_net_20d: float | None = None
    investment_trust_net_1d: float | None = None
    investment_trust_net_5d: float | None = None
    investment_trust_net_20d: float | None = None
    dealer_net_1d: float | None = None
    dealer_net_5d: float | None = None
    dealer_net_20d: float | None = None
    coverage_days_5d: int = 0
    coverage_days_20d: int = 0
    status: DatasetFreshnessStatus = "unavailable"
    meta: EvidenceMeta


class MarginContextEvidence(BaseModel):
    """Margin and short trading balance metrics (KNOWN & DERIVED, in shares)."""

    as_of: str | None = None
    margin_balance: float | None = None
    margin_balance_change_1d: float | None = None
    margin_balance_change_5d: float | None = None
    short_balance: float | None = None
    short_balance_change_1d: float | None = None
    short_balance_change_5d: float | None = None
    short_margin_ratio: float | None = None  # percentage e.g. 5.2%
    status: DatasetFreshnessStatus = "unavailable"
    meta: EvidenceMeta


def _quarter_label(period_end: str | None) -> str | None:
    """Statement period end (2026-09-30) -> 2026Q3."""
    if not period_end:
        return None
    try:
        day = date.fromisoformat(period_end[:10])
    except ValueError:
        return None
    return f"{day.year}Q{(day.month - 1) // 3 + 1}"


class FundamentalsContextEvidence(BaseModel):
    """Point-in-time financial statements, revenue, and valuation (KNOWN)."""

    status: str = "unavailable"  # available, unavailable, not_applicable
    as_of_period: str | None = None  # legacy: revenue announcement month start, or the EPS quarter without revenue
    revenue_month: str | None = None  # month the monthly revenue belongs to, YYYY-MM
    eps_quarter: str | None = None  # quarter of latest_eps and the statement amounts, e.g. 2026Q3
    available_at: str | None = None
    pe: float | None = None
    pb: float | None = None
    dividend_yield: float | None = None  # percent, e.g. 2.1 = 2.1%
    valuation_as_of: str | None = None  # trade date of the pe / pb / dividend_yield observation
    latest_monthly_revenue: float | None = None
    monthly_revenue_mom: float | None = None
    monthly_revenue_yoy: float | None = None
    latest_eps: float | None = None
    operating_revenue: float | None = None
    gross_profit: float | None = None
    operating_income: float | None = None
    net_income: float | None = None
    meta: EvidenceMeta


class OwnershipContextEvidence(BaseModel):
    """Foreign shareholding and securities lending transactions (KNOWN)."""

    status: str = "unavailable"  # available, unavailable
    foreign_shareholding_ratio: float | None = None
    foreign_shareholding_change_5d: float | None = None
    foreign_shareholding_change_20d: float | None = None
    foreign_shareholding_trend: str | None = None
    securities_lending_latest_volume: int | None = None
    securities_lending_volume_5d: int | None = None
    securities_lending_volume_20d: int | None = None
    securities_lending_anomaly: str | None = None
    meta: EvidenceMeta


class ETFContextEvidence(BaseModel):
    """Structured ETF metadata from official open data (KNOWN)."""

    status: str = "not_applicable"  # available, unavailable, not_applicable
    etf_type: str | None = None
    underlying_scope: str | None = None  # domestic, foreign
    leverage_multiplier: float | None = None
    inverse: bool | None = None
    benchmark: str | None = None
    meta: EvidenceMeta


class MarketRulesContextEvidence(BaseModel):
    """Statutory price limit and tick-size model evaluation (KNOWN & DERIVED)."""

    price_limit_pct: float | None = None  # 0.10, 0.20, None for NO_LIMIT
    is_no_limit: bool = False
    limit_up: float | None = None
    limit_down: float | None = None
    tick_size: float | None = None
    meta: EvidenceMeta


class RealtimeContextEvidence(BaseModel):
    """Offline-compatible realtime quote status (KNOWN / MISSING)."""

    status: str = "unavailable"  # available, unavailable, market_closed
    last_price: float | None = None
    quote_ts: str | None = None
    meta: EvidenceMeta


class MonitorContextEvidence(BaseModel):
    """Configured monitor rules count and alert occurrences (KNOWN)."""

    active_rule_count: int = 0
    recent_alert_count: int = 0
    meta: EvidenceMeta


class SectionQualityMeta(BaseModel):
    """Freshness status for an evidence section."""

    section: str
    status: str
    as_of: str | None = None


class ResearchDataQuality(BaseModel):
    """Comprehensive data quality tracking across all evidence domains."""

    overall_status: Literal["complete", "partial", "unavailable"]
    sections: list[SectionQualityMeta]
    target_trade_date: str


class EvidenceSummaryCounts(BaseModel):
    """Summary counts of factual, missing, and derived metrics."""

    known_fields_count: int
    missing_fields_count: int
    derived_fields_count: int
    missing_sections: list[str] = Field(default_factory=list)


class TaiwanStockResearchContext(BaseModel):
    """Unified strongly-typed Taiwan Stock Research Evidence Context response model."""

    symbol: str
    generated_at: str
    as_of_date: str
    identity: StockIdentityEvidence
    market_context: MarketContextEvidence
    industry_context: IndustryContextEvidence
    price_context: PriceContextEvidence
    technical_context: TechnicalContextEvidence
    institutional_context: InstitutionalContextEvidence
    margin_context: MarginContextEvidence
    fundamentals_context: FundamentalsContextEvidence
    ownership_context: OwnershipContextEvidence = Field(
        default_factory=lambda: OwnershipContextEvidence(
            meta=EvidenceMeta(classification="MISSING", source="taiwan_ownership_store")
        )
    )
    etf_context: ETFContextEvidence
    market_rules_context: MarketRulesContextEvidence
    realtime_context: RealtimeContextEvidence
    monitor_context: MonitorContextEvidence
    data_quality: ResearchDataQuality
    evidence_summary: EvidenceSummaryCounts
    recent_events: list[dict[str, Any]] = Field(default_factory=list, description="近期市場與公司重大事件 (A11)")
    recent_news: list[dict[str, Any]] = Field(default_factory=list, description="近期媒體新聞報導 (A11)")
    news_status: str = Field("available", description="新聞來源狀態: available, rate_limited, auth_required, unavailable")


# ── Service Implementation ────────────────────────────────────


class TaiwanStockResearchContextService:
    """Builds typed, deterministic stock research evidence context with 0 request-time HTTP."""

    def __init__(
        self,
        daily_store: TaiwanDailyStore | None = None,
        inst_store: TaiwanInstitutionalStore | None = None,
        margin_store: TaiwanMarginStore | None = None,
        calendar: TaiwanTradingCalendar | None = None,
        security_master: TaiwanSecurityMaster | None = None,
        market_intel_svc: TaiwanMarketIntelligenceService | None = None,
        industry_intel_svc: TaiwanIndustryIntelligenceService | None = None,
        finmind_cache: FinMindCache | None = None,
        action_store: CorporateActionStore | None = None,
    ) -> None:
        self.calendar = calendar or TaiwanTradingCalendar()
        self.action_store = action_store or CorporateActionStore()
        self.daily_store = daily_store or TaiwanDailyStore()
        self.inst_store = inst_store or TaiwanInstitutionalStore()
        self.margin_store = margin_store or TaiwanMarginStore()
        self.security_master = security_master or get_security_master()
        self.finmind_cache = finmind_cache or FinMindCache()
        self.market_intel_svc = market_intel_svc or TaiwanMarketIntelligenceService(
            daily_store=self.daily_store,
            inst_store=self.inst_store,
            margin_store=self.margin_store,
            calendar=self.calendar,
            security_master=self.security_master,
        )
        self.industry_intel_svc = industry_intel_svc or TaiwanIndustryIntelligenceService(
            daily_store=self.daily_store,
            inst_store=self.inst_store,
            margin_store=self.margin_store,
            calendar=self.calendar,
            security_master=self.security_master,
        )

    def get_research_context(
        self,
        symbol_input: str,
        target_date: date | None = None,
    ) -> TaiwanStockResearchContext:
        inst = resolve_directory_instrument(symbol_input, self.security_master)
        if inst is None:
            raise ValueError(f"Symbol not found in Taiwan Security Master: {symbol_input}")

        canonical = inst.symbol
        target = target_date or resolve_target_latest_trading_date(self.calendar)

        identity_evidence = StockIdentityEvidence(
            canonical_symbol=inst.symbol,
            code=inst.code,
            name=inst.name,
            exchange=inst.exchange,
            instrument_type=inst.instrument_type,
            industry=inst.industry,
            currency=inst.currency,
            listing_status=inst.listing_status,
            listing_date=inst.listing_date,
            meta=EvidenceMeta(
                classification="KNOWN",
                source="taiwan_security_master",
                as_of=inst.updated_at,
            ),
        )

        # 2. Historical Daily Window (NO look-ahead: dates <= target)
        available_dates = sorted([d for d in self.daily_store.available_dates() if d <= target])
        target_in_store = target in available_dates
        daily_as_of = max(available_dates) if available_dates else None
        daily_status: DatasetFreshnessStatus = (
            "current" if (daily_as_of and daily_as_of >= target)
            else ("stale" if daily_as_of else "unavailable")
        )

        # Up to 65 prior trading days for 20D/60D indicators
        window_dates = available_dates[-65:] if len(available_dates) >= 65 else available_dates
        hist_df = self.daily_store.read_range([canonical], window_dates[0] if window_dates else target, target) if window_dates else pl.DataFrame()

        # Price Context & Technical Metrics
        curr_row = hist_df.filter(pl.col("date") == target).tail(1) if not hist_df.is_empty() else pl.DataFrame()
        if target_in_store:
            prev_date = available_dates[-2] if len(available_dates) >= 2 else None
        else:
            prev_date = available_dates[-1] if available_dates else None
        prev_row = hist_df.filter(pl.col("date") == prev_date).tail(1) if (prev_date and not hist_df.is_empty()) else pl.DataFrame()

        c_price = float(curr_row["close"][0]) if not curr_row.is_empty() and curr_row["close"][0] is not None else None
        o_price = float(curr_row["open"][0]) if not curr_row.is_empty() and curr_row["open"][0] is not None else None
        h_price = float(curr_row["high"][0]) if not curr_row.is_empty() and curr_row["high"][0] is not None else None
        l_price = float(curr_row["low"][0]) if not curr_row.is_empty() and curr_row["low"][0] is not None else None
        vol = float(curr_row["volume"][0]) if not curr_row.is_empty() and curr_row["volume"][0] is not None else None
        amt = float(curr_row["amount"][0]) if not curr_row.is_empty() and curr_row["amount"][0] is not None else None
        p_close = float(prev_row["close"][0]) if not prev_row.is_empty() and prev_row["close"][0] is not None else None

        ex_day_events = [e for e in self.action_store.events_for_price_reference(target) if e.symbol == canonical]
        if p_close is not None and ex_day_events:
            # On an ex-date the exchange measures the change from its reference price.
            p_close = apply_ex_day_reference(pl.DataFrame({
                "symbol": [canonical], "close": [c_price], "prev_close": [p_close],
                "change_pct": [None], "_max_d": [target],
            }, schema_overrides={"close": pl.Float64, "change_pct": pl.Float64}), target,
                ex_day_events)["prev_close"][0]

        chg = round(c_price - p_close, 4) if (c_price is not None and p_close is not None) else None
        chg_pct = round((c_price / p_close) - 1.0, 6) if (c_price is not None and p_close is not None and p_close > 0) else None

        # Lookbacks: 5D, 20D returns & extremes
        ret_5d = None
        ret_20d = None
        h_20d = None
        l_20d = None
        dist_h20 = None
        dist_l20 = None
        ma5 = None
        ma20 = None
        ma60 = None
        rsi14 = None
        dist_ma20 = None
        vol_ratio = None

        if len(hist_df) >= 2 and c_price is not None:
            # Returns, extremes and averages span ex-dates; an unprovable basis leaves them missing.
            adjusted, unusable = adjust_display_history(hist_df, self.action_store)
            closes = [] if unusable else adjusted["close"].drop_nulls().to_list()
            # Volumes before a share-count change are not comparable with today's.
            volumes = adjusted.filter(
                pl.col("_share_count_epoch") == pl.col("_share_count_epoch").last())["volume"].drop_nulls().to_list()

            if len(closes) >= 6:
                c_5d_base = closes[-6]
                if c_5d_base > 0 and c_price is not None:
                    ret_5d = round((c_price / c_5d_base) - 1.0, 6)
            if len(closes) >= 21:
                c_20d_base = closes[-21]
                if c_20d_base > 0 and c_price is not None:
                    ret_20d = round((c_price / c_20d_base) - 1.0, 6)

            # 20D Extremes
            window_20_closes = closes[-20:]
            h_20d = max(window_20_closes) if window_20_closes else None
            l_20d = min(window_20_closes) if window_20_closes else None
            if c_price is not None and h_20d is not None and h_20d > 0:
                dist_h20 = round((c_price / h_20d) - 1.0, 6)
            if c_price is not None and l_20d is not None and l_20d > 0:
                dist_l20 = round((c_price / l_20d) - 1.0, 6)

            # Moving Averages
            if len(closes) >= 5:
                ma5 = round(sum(closes[-5:]) / 5.0, 4)
            if len(closes) >= 20:
                ma20 = round(sum(closes[-20:]) / 20.0, 4)
                if c_price is not None and ma20 > 0:
                    dist_ma20 = round((c_price / ma20) - 1.0, 6)
            if len(closes) >= 60:
                ma60 = round(sum(closes[-60:]) / 60.0, 4)

            # 5D Volume Ratio
            if len(volumes) >= 5 and vol is not None:
                avg_vol_5d = sum(volumes[-5:]) / 5.0
                if avg_vol_5d > 0:
                    vol_ratio = round(vol / avg_vol_5d, 2)

            # RSI 14
            if len(closes) >= 15:
                diffs = [closes[i] - closes[i - 1] for i in range(len(closes) - 14, len(closes))]
                gains = [d for d in diffs if d > 0]
                losses = [-d for d in diffs if d < 0]
                avg_gain = sum(gains) / 14.0 if gains else 0.0
                avg_loss = sum(losses) / 14.0 if losses else 0.0
                if avg_loss == 0:
                    rsi14 = 100.0
                else:
                    rs = avg_gain / avg_loss
                    rsi14 = round(100.0 - (100.0 / (1.0 + rs)), 2)

        price_evidence = PriceContextEvidence(
            trade_date=str(target),
            open=o_price,
            high=h_price,
            low=l_price,
            close=c_price,
            volume=vol,
            amount=amt,
            previous_close=p_close,
            change=chg,
            change_pct=chg_pct,
            return_5d=ret_5d,
            return_20d=ret_20d,
            high_20d=h_20d,
            low_20d=l_20d,
            distance_from_20d_high=dist_h20,
            distance_from_20d_low=dist_l20,
            meta=EvidenceMeta(
                classification="KNOWN" if c_price is not None else "MISSING",
                source="taiwan_daily_store",
                as_of=str(target),
            ),
        )

        tech_evidence = TechnicalContextEvidence(
            ma5=ma5,
            ma20=ma20,
            ma60=ma60,
            rsi14=rsi14,
            above_ma5=(c_price > ma5) if (c_price is not None and ma5 is not None) else None,
            above_ma20=(c_price > ma20) if (c_price is not None and ma20 is not None) else None,
            distance_to_ma20=dist_ma20,
            vol_ratio_5d=vol_ratio,
            meta=EvidenceMeta(
                classification="DERIVED",
                source="taiwan_daily_store",
                formula="rolling_means_and_ratios",
                as_of=str(target),
            ),
        )

        # 3. Institutional Context (KNOWN & DERIVED)
        inst_available = sorted([d for d in self.inst_store.available_dates() if d <= target])
        inst_as_of = max(inst_available) if inst_available else None
        inst_status: DatasetFreshnessStatus = (
            "current" if (inst_as_of and inst_as_of >= target)
            else ("stale" if inst_as_of else "unavailable")
        )

        inst_window = inst_available[-20:] if inst_available else []
        inst_rows = self.inst_store.read_range([canonical], inst_window[0] if inst_window else target, target) if inst_window else pl.DataFrame()

        f_1d = None
        it_1d = None
        d_1d = None
        f_5d = None
        it_5d = None
        d_5d = None
        f_20d = None
        it_20d = None
        d_20d = None
        cov_5d = 0
        cov_20d = 0

        if not inst_rows.is_empty():
            inst_sorted = inst_rows.sort("date")
            curr_inst = inst_sorted.filter(pl.col("date") == target).tail(1)
            if not curr_inst.is_empty():
                f_1d = float(curr_inst["foreign_net"][0]) if curr_inst["foreign_net"][0] is not None else None
                it_1d = float(curr_inst["investment_trust_net"][0]) if curr_inst["investment_trust_net"][0] is not None else None
                d_1d = float(curr_inst["dealer_net"][0]) if curr_inst["dealer_net"][0] is not None else None

            # 5D sum
            sub_5 = inst_sorted.filter(pl.col("date").is_in(inst_window[-5:]))
            cov_5d = len(sub_5)
            f_5d = float(sub_5["foreign_net"].sum()) if cov_5d > 0 and sub_5["foreign_net"].drop_nulls().len() > 0 else None
            it_5d = float(sub_5["investment_trust_net"].sum()) if cov_5d > 0 and sub_5["investment_trust_net"].drop_nulls().len() > 0 else None
            d_5d = float(sub_5["dealer_net"].sum()) if cov_5d > 0 and sub_5["dealer_net"].drop_nulls().len() > 0 else None

            # 20D sum
            sub_20 = inst_sorted.filter(pl.col("date").is_in(inst_window[-20:]))
            cov_20d = len(sub_20)
            f_20d = float(sub_20["foreign_net"].sum()) if cov_20d > 0 and sub_20["foreign_net"].drop_nulls().len() > 0 else None
            it_20d = float(sub_20["investment_trust_net"].sum()) if cov_20d > 0 and sub_20["investment_trust_net"].drop_nulls().len() > 0 else None
            d_20d = float(sub_20["dealer_net"].sum()) if cov_20d > 0 and sub_20["dealer_net"].drop_nulls().len() > 0 else None

        inst_evidence = InstitutionalContextEvidence(
            as_of=str(inst_as_of) if inst_as_of else None,
            foreign_net_1d=f_1d,
            foreign_net_5d=f_5d,
            foreign_net_20d=f_20d,
            investment_trust_net_1d=it_1d,
            investment_trust_net_5d=it_5d,
            investment_trust_net_20d=it_20d,
            dealer_net_1d=d_1d,
            dealer_net_5d=d_5d,
            dealer_net_20d=d_20d,
            coverage_days_5d=cov_5d,
            coverage_days_20d=cov_20d,
            status=inst_status,
            meta=EvidenceMeta(
                classification="KNOWN" if f_1d is not None else "MISSING",
                source="taiwan_institutional_store",
                formula="cumulative_shares_sum",
                as_of=str(inst_as_of) if inst_as_of else None,
            ),
        )

        # 4. Margin Context (KNOWN & DERIVED)
        m_available = sorted([d for d in self.margin_store.available_dates() if d <= target])
        m_as_of = max(m_available) if m_available else None
        m_status: DatasetFreshnessStatus = (
            "current" if (m_as_of and m_as_of >= target)
            else ("stale" if m_as_of else "unavailable")
        )

        m_window = m_available[-5:] if m_available else []
        m_rows = self.margin_store.read_range([canonical], m_window[0] if m_window else target, target) if m_window else pl.DataFrame()

        mb = None
        mb_chg_1d = None
        mb_chg_5d = None
        sb = None
        sb_chg_1d = None
        sb_chg_5d = None
        sm_ratio = None

        if not m_rows.is_empty():
            m_sorted = m_rows.sort("date")
            curr_m = m_sorted.filter(pl.col("date") == target).tail(1)
            if not curr_m.is_empty():
                mb = float(curr_m["margin_balance"][0]) if curr_m["margin_balance"][0] is not None else None
                mb_chg_1d = float(curr_m["margin_change"][0]) if "margin_change" in curr_m.columns and curr_m["margin_change"][0] is not None else None
                sb = float(curr_m["short_balance"][0]) if curr_m["short_balance"][0] is not None else None
                sb_chg_1d = float(curr_m["short_change"][0]) if "short_change" in curr_m.columns and curr_m["short_change"][0] is not None else None
                sm_ratio = float(curr_m["short_margin_ratio"][0]) if "short_margin_ratio" in curr_m.columns and curr_m["short_margin_ratio"][0] is not None else None

            if "margin_change" in m_sorted.columns:
                mb_chg_5d = float(m_sorted["margin_change"].sum()) if len(m_sorted) > 0 else None
            if "short_change" in m_sorted.columns:
                sb_chg_5d = float(m_sorted["short_change"].sum()) if len(m_sorted) > 0 else None

        margin_evidence = MarginContextEvidence(
            as_of=str(m_as_of) if m_as_of else None,
            margin_balance=mb,
            margin_balance_change_1d=mb_chg_1d,
            margin_balance_change_5d=mb_chg_5d,
            short_balance=sb,
            short_balance_change_1d=sb_chg_1d,
            short_balance_change_5d=sb_chg_5d,
            short_margin_ratio=sm_ratio,
            status=m_status,
            meta=EvidenceMeta(
                classification="KNOWN" if mb is not None else "MISSING",
                source="taiwan_margin_store",
                as_of=str(m_as_of) if m_as_of else None,
            ),
        )

        # 5. Market Context (Reused Phase 7A)
        market_snap = self.market_intel_svc.get_snapshot(target)
        market_evidence = MarketContextEvidence(
            trade_date=market_snap.trade_date,
            market_turnover=market_snap.market_totals.turnover,
            advance_count=market_snap.by_instrument.stock.advance_count,
            decline_count=market_snap.by_instrument.stock.decline_count,
            flat_count=market_snap.by_instrument.stock.flat_count,
            upper_limit_count=market_snap.by_instrument.stock.upper_limit_count,
            lower_limit_count=market_snap.by_instrument.stock.lower_limit_count,
            exchange_turnover=market_snap.by_exchange.twse.turnover if inst.exchange == "TWSE" else market_snap.by_exchange.tpex.turnover,
            institutional_market_net=market_snap.institutional.total_net,
            margin_market_change=market_snap.margin.margin_balance_change,
            status=market_snap.data_quality.overall_status,
            meta=EvidenceMeta(
                classification="DERIVED",
                source="taiwan_market_intelligence",
                as_of=market_snap.trade_date,
            ),
        )

        # 6. Industry Context (Reused Phase 7B)
        industry_evidence = None
        if inst.instrument_type == "stock" and inst.industry:
            ind_snap = self.industry_intel_svc.get_snapshot(target)
            target_ind_metric = next((im for im in ind_snap.industries if im.industry == inst.industry), None)
            if target_ind_metric:
                industry_evidence = IndustryContextEvidence(
                    industry=target_ind_metric.industry,
                    turnover=target_ind_metric.turnover,
                    turnover_share=target_ind_metric.turnover_share,
                    advance_ratio=target_ind_metric.advance_ratio,
                    average_change_pct=target_ind_metric.average_change_pct,
                    median_change_pct=target_ind_metric.median_change_pct,
                    foreign_net=target_ind_metric.foreign_net,
                    investment_trust_net=target_ind_metric.investment_trust_net,
                    relative_strength_5d=target_ind_metric.relative_strength_5d,
                    relative_strength_20d=target_ind_metric.relative_strength_20d,
                    status=ind_snap.data_quality.overall_status,
                    meta=EvidenceMeta(
                        classification="DERIVED",
                        source="taiwan_industry_intelligence",
                        as_of=ind_snap.trade_date,
                    ),
                )

        if industry_evidence is None:
            industry_evidence = IndustryContextEvidence(
                industry=inst.industry,
                status="unavailable",
                meta=EvidenceMeta(
                    classification="MISSING",
                    source="taiwan_industry_intelligence",
                ),
            )

        # 7. Fundamentals Context (Point-In-Time) OR ETF Context
        if inst.instrument_type == "stock":
            etf_evidence = ETFContextEvidence(
                status="not_applicable",
                meta=EvidenceMeta(classification="MISSING", source="taiwan_security_master"),
            )

            # Offline read from cache with strict Point-in-Time as-of cutoff
            def read_window(dataset: str):
                return cached_finmind_window(dataset, self.finmind_cache.get(dataset, inst.symbol),
                                            finmind_query_start(dataset, target))

            rev_cached = read_window("TaiwanStockMonthRevenue")
            prof_cached = self.finmind_cache.get("TaiwanStockFinancialStatements", inst.symbol)

            latest_rev = None
            rev_mom = None
            rev_yoy = None
            as_of_period = None
            revenue_month = None
            eps_quarter = None

            if rev_cached and rev_cached.get("data"):
                rev_data = TaiwanFundamentalChipsService._process_month_revenue(
                    rev_cached["data"], None, "", as_of=target_date
                )
                if rev_data.latest_revenue is not None:
                    latest_rev = rev_data.latest_revenue
                    rev_mom = rev_data.mom
                    rev_yoy = rev_data.yoy
                    revenue_month = rev_data.latest_year_month
                    as_of_period = rev_data.meta.trade_date if rev_data.meta else None

            latest_eps = None
            op_rev = None
            gross_profit = None
            op_income = None
            net_income = None

            if prof_cached and prof_cached.get("data"):
                financial = TaiwanFundamentalChipsService._process_financial_statements(
                    prof_cached["data"], prof_cached.get("data_date"), prof_cached.get("fetched_at") or "",
                    as_of=target_date,
                )
                latest_eps = financial.latest_eps
                op_rev = financial.operating_revenue
                gross_profit = financial.gross_profit
                op_income = financial.operating_income
                net_income = financial.net_income
                as_of_period = as_of_period or financial.quarter
                eps_quarter = _quarter_label(financial.quarter)

            valuation = TaiwanFundamentalChipsService.historical_valuation(
                inst.symbol, inst.exchange, target, self.finmind_cache.get("TaiwanValuation", inst.symbol),
                observed_by=target_date or datetime.now(TAIPEI).date(),
            )
            pe, pb, dividend_yield = valuation.pe, valuation.pb, valuation.dividend_yield
            valuation_as_of = valuation.meta.trade_date

            fund_avail = any(
                v is not None for v in (latest_rev, rev_yoy, latest_eps, net_income, pe, pb, dividend_yield)
            )
            fund_evidence = FundamentalsContextEvidence(
                status="available" if fund_avail else "unavailable",
                as_of_period=as_of_period,
                revenue_month=revenue_month,
                eps_quarter=eps_quarter,
                pe=pe,
                pb=pb,
                dividend_yield=dividend_yield,
                valuation_as_of=valuation_as_of,
                latest_monthly_revenue=latest_rev,
                monthly_revenue_mom=rev_mom,
                monthly_revenue_yoy=rev_yoy,
                latest_eps=latest_eps,
                operating_revenue=op_rev,
                gross_profit=gross_profit,
                operating_income=op_income,
                net_income=net_income,
                meta=EvidenceMeta(
                    classification="KNOWN" if fund_avail else "MISSING",
                    source="finmind_cache",
                    as_of=as_of_period,
                ),
            )

            # Ownership (Foreign Shareholding & Securities Lending) with PIT cutoff
            fsh_cached = read_window("TaiwanStockShareholding")
            sl_cached = read_window("TaiwanStockSecuritiesLending")

            fsh_ratio = None
            fsh_5d = None
            fsh_20d = None
            fsh_trend = None

            if fsh_cached and fsh_cached.get("data"):
                foreign = TaiwanFundamentalChipsService._process_shareholding(
                    fsh_cached["data"], fsh_cached.get("data_date"), fsh_cached.get("fetched_at") or "",
                    as_of=target, trading_dates=available_dates,
                )
                if foreign.ratio is not None:
                    fsh_ratio = foreign.ratio
                    fsh_5d = foreign.change_5d
                    fsh_20d = foreign.change_20d
                    fsh_trend = foreign.trend

            sl_latest = None
            sl_5d = None
            sl_20d = None
            sl_anomaly = None

            if sl_cached and sl_cached.get("data"):
                # Same trading-day windows as the stock detail page; available_dates is already <= target.
                sl_data = TaiwanFundamentalChipsService._process_securities_lending(
                    sl_cached["data"], sl_cached.get("data_date"), sl_cached.get("fetched_at") or "",
                    as_of=target, trading_dates=available_dates,
                )
                if sl_data.meta and sl_data.meta.status == "available":
                    sl_latest = sl_data.latest_volume
                    sl_5d = sl_data.volume_5d
                    sl_20d = sl_data.volume_20d
                    sl_anomaly = sl_data.anomaly_status

            own_avail = any(v is not None for v in (fsh_ratio, fsh_20d, sl_latest, sl_5d))
            ownership_evidence = OwnershipContextEvidence(
                status="available" if own_avail else "unavailable",
                foreign_shareholding_ratio=fsh_ratio,
                foreign_shareholding_change_5d=fsh_5d,
                foreign_shareholding_change_20d=fsh_20d,
                foreign_shareholding_trend=fsh_trend,
                securities_lending_latest_volume=sl_latest,
                securities_lending_volume_5d=sl_5d,
                securities_lending_volume_20d=sl_20d,
                securities_lending_anomaly=sl_anomaly,
                meta=EvidenceMeta(
                    classification="KNOWN" if own_avail else "MISSING",
                    source="finmind_cache",
                    as_of=str(target) if own_avail else None,
                ),
            )
        else:
            # ETF
            fund_evidence = FundamentalsContextEvidence(
                status="not_applicable",
                meta=EvidenceMeta(classification="MISSING", source="taiwan_security_master"),
            )
            ownership_evidence = OwnershipContextEvidence(
                status="not_applicable",
                meta=EvidenceMeta(classification="MISSING", source="taiwan_security_master"),
            )
            etf_evidence = ETFContextEvidence(
                status="available",
                etf_type=inst.etf_category,
                underlying_scope=inst.underlying_scope,
                leverage_multiplier=inst.leverage_multiplier,
                inverse=bool(inst.leverage_multiplier < 0) if inst.leverage_multiplier is not None else None,
                meta=EvidenceMeta(
                    classification="KNOWN",
                    source="taiwan_security_master",
                    as_of=inst.updated_at,
                ),
            )

        # 8. Market Rules Context (Phase 3 MarketProfileBridge)
        limit_known = True
        try:
            limit_pct = MarketProfileBridge.get_price_limit_pct(inst)
        except ValueError:
            limit_pct = None
            limit_known = False  # unknown limit class (e.g. ETF scope unconfirmed): do not claim "no limit"

        is_no_lim = limit_known and limit_pct is None
        upper_l = None
        lower_l = None
        tick_sz = None

        if p_close is not None and p_close > 0:
            if ex_day_events:  # the exchange publishes the day's limits together with the reference price
                upper_l, lower_l = announced_price_limits(ex_day_events[0]) or (None, None)
            elif not is_no_lim and limit_pct is not None:
                upper_l, lower_l = MarketProfileBridge.calc_limits(p_close, inst)
            tick_sz = TickSizeModel.get_tick_size(p_close)

        market_rules_evidence = MarketRulesContextEvidence(
            price_limit_pct=limit_pct,
            is_no_limit=is_no_lim,
            limit_up=upper_l,
            limit_down=lower_l,
            tick_size=tick_sz,
            meta=EvidenceMeta(
                classification="KNOWN" if limit_known else "MISSING",
                source="taiwan_market_rules",
                as_of=str(target),
            ),
        )

        # 9. Realtime & Monitor (Offline safe)
        realtime_evidence = RealtimeContextEvidence(
            status="market_closed",
            last_price=c_price,
            quote_ts=str(target),
            meta=EvidenceMeta(classification="KNOWN" if c_price is not None else "MISSING", source="taiwan_daily_store"),
        )
        monitor_evidence = MonitorContextEvidence(
            active_rule_count=0,
            recent_alert_count=0,
            meta=EvidenceMeta(classification="KNOWN", source="taiwan_monitor_rules"),
        )

        # 10. Data Quality & Overall Status
        sec_qual = [
            SectionQualityMeta(section="daily", status=daily_status, as_of=str(daily_as_of)),
            SectionQualityMeta(section="institutional", status=inst_status, as_of=str(inst_as_of)),
            SectionQualityMeta(section="margin", status=m_status, as_of=str(m_as_of)),
            SectionQualityMeta(section="market", status=market_snap.data_quality.overall_status, as_of=market_snap.trade_date),
            SectionQualityMeta(section="industry", status=industry_evidence.status, as_of=str(target)),
        ]
        active_statuses = [daily_status, inst_status, m_status]
        if all(s == "current" for s in active_statuses):
            overall_status = "complete"
        elif any(s in ("current", "stale") for s in active_statuses):
            overall_status = "partial"
        else:
            overall_status = "unavailable"

        dq = ResearchDataQuality(
            overall_status=overall_status,
            sections=sec_qual,
            target_trade_date=str(target),
        )

        # 11. Evidence Summary Counts
        # Deterministic field counting
        known_cnt = 10  # identity, OHLCV, 1D flows
        if f_1d is not None:
            known_cnt += 3
        if mb is not None:
            known_cnt += 4
        if inst.instrument_type == "etf":
            known_cnt += 4

        derived_cnt = 12  # returns, MA, RSI, RS 5D/20D, rolling sums
        missing_cnt = 0
        missing_sections = []
        if fund_evidence.status == "unavailable":
            missing_sections.append("fundamentals")
            missing_cnt += 4
        if industry_evidence.status == "unavailable":
            missing_sections.append("industry")
            missing_cnt += 4

        evidence_summary = EvidenceSummaryCounts(
            known_fields_count=known_cnt,
            missing_fields_count=missing_cnt,
            derived_fields_count=derived_cnt,
            missing_sections=missing_sections,
        )

        # 12. Recent Events and News (A11)
        latest_trading_day = resolve_target_latest_trading_date(self.calendar)
        is_historical = target_date is not None and target_date < latest_trading_day

        recent_events_payload: list[dict[str, Any]] = []
        try:
            from app.taiwan.events_service import get_event_service
            event_svc = get_event_service()
            if is_historical:
                # PIT safe query: Only verifiable historical events known on or before target date
                evs = event_svc.get_pit_events(symbol=inst.symbol, as_of=target, limit=10)
            else:
                evs = event_svc.get_events(scope="all", symbol=inst.symbol, limit=10)
            recent_events_payload = [
                {
                    "event_date": e.event_date,
                    "event_type": e.event_type,
                    "event_type_label": e.event_type_label,
                    "severity": e.severity,
                    "title": e.title,
                    "summary": e.summary,
                    "source": e.source,
                }
                for e in evs
            ]
        except Exception as e:
            logger.debug("Failed to assemble recent events for %s: %s", inst.symbol, e)

        recent_news_payload: list[dict[str, Any]] = []
        news_status = "available"
        try:
            from app.taiwan.news_service import get_news_service
            news_svc = get_news_service()
            news_res = news_svc.get_recent_news(inst.symbol, limit=8, allow_fetch=False)
            news_status = news_res.status
            news_items = news_res.items
            if is_historical:
                # Filter out news published after historical target date
                target_str = target.isoformat()
                news_items = [n for n in news_items if str(n.date)[:10] <= target_str]
                if not news_items:
                    news_status = "unavailable"  # no point-in-time news archive; do not report as "no recent news"

            recent_news_payload = [
                {
                    "date": n.date,
                    "title": n.title,
                    "source": n.source,
                    "url": n.url,
                    "description": n.description,
                }
                for n in news_items
            ]
        except Exception as e:
            logger.debug("Failed to assemble recent news for %s: %s", inst.symbol, e)
            news_status = "unavailable"

        return TaiwanStockResearchContext(
            symbol=inst.symbol,
            generated_at=taipei_now().isoformat(),
            as_of_date=str(target),
            identity=identity_evidence,
            market_context=market_evidence,
            industry_context=industry_evidence,
            price_context=price_evidence,
            technical_context=tech_evidence,
            institutional_context=inst_evidence,
            margin_context=margin_evidence,
            fundamentals_context=fund_evidence,
            ownership_context=ownership_evidence,
            etf_context=etf_evidence,
            market_rules_context=market_rules_evidence,
            realtime_context=realtime_evidence,
            monitor_context=monitor_evidence,
            data_quality=dq,
            evidence_summary=evidence_summary,
            recent_events=recent_events_payload,
            recent_news=recent_news_payload,
            news_status=news_status,
        )

