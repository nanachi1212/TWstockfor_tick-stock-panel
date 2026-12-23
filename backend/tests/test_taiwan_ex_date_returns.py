"""Returns, breadth and diagnostics must not read an ex-date as a price move."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import polars as pl
import pytest

from app.taiwan.abnormal_diagnostics import TaiwanAbnormalDiagnosticsService
from app.taiwan.corporate_actions import CorporateActionEvent, event_market_open
from app.taiwan.industry_intelligence import TaiwanIndustryIntelligenceService
from app.taiwan.research_context import TaiwanStockResearchContextService
from tests.test_taiwan_abnormal_diagnostics import _build_mock_sm

DAYS = [date(2026, 8, 3) + timedelta(days=i) for i in range(40) if (date(2026, 8, 3) + timedelta(days=i)).weekday() < 5]
TARGET = DAYS[-1]
EX, FLAT = "1111.TWSE", "2222.TWSE"


def split(day: date, *, status: str = "verified", kind: str = "stock_dividend", factor: float = 0.5):
    return CorporateActionEvent(
        symbol=EX, exchange="TWSE", effective_date=day, effective_at=event_market_open(day),
        event_type=kind, previous_close=100.0, reference_price=100 * factor,
        factor=factor if status == "verified" else None, cash_dividend=None,
        free_share_ratio=1.0 if kind == "stock_dividend" else None, reduction_ratio=None,
        source="TWT49U", source_url="u", retrieved_at=event_market_open(day), status=status,
        raw_fields=f'{{"除權息參考價": "{100 * factor}", "漲停價格": "55.0", "跌停價格": "45.0"}}')


class Daily:
    """EX halves on ``ex``, exactly as its shares double, then gains 1%."""

    def __init__(self, ex: date) -> None:
        self.frame = pl.concat([
            pl.DataFrame({"symbol": [symbol] * len(DAYS), "date": DAYS, **{
                c: [(50.5 if d >= ex else 100.0) if symbol == EX else 100.0 for d in DAYS]
                for c in ("open", "high", "low", "close")},
                "volume": [2000.0 if d >= ex and symbol == EX else 1000.0 for d in DAYS],
                "amount": [1e5] * len(DAYS), "source": ["official"] * len(DAYS)})
            for symbol in (EX, FLAT)])

    def available_dates(self):
        return DAYS

    def partial_dates(self):
        return set()

    def read_range(self, symbols, start, end):
        return self.frame.filter(pl.col("symbol").is_in(symbols) & pl.col("date").is_between(start, end))


def actions(*events):
    return SimpleNamespace(observed_events=lambda: events, events_for_price_reference=lambda day: tuple(
        e for e in events if e.effective_date == day))


def empty_store():
    store = MagicMock()
    store.available_dates.return_value = []
    store.read_range.return_value = pl.DataFrame()
    return store


def services(ex: date, *events):
    shared = {"daily_store": Daily(ex), "inst_store": empty_store(), "margin_store": empty_store(),
              "security_master": _build_mock_sm([(EX, "除權", "食品工業"), (FLAT, "持平", "食品工業")]),
              "action_store": actions(*events)}
    industry = TaiwanIndustryIntelligenceService(**shared)
    market = MagicMock()
    market.get_snapshot.return_value.market_totals = market.get_snapshot.return_value.by_instrument.stock = SimpleNamespace(
        advance_count=1, decline_count=1, flat_count=0, turnover=1.0)
    market.get_snapshot.return_value.trade_date = str(TARGET)
    market.get_snapshot.return_value.data_quality.overall_status = "complete"
    return industry, TaiwanAbnormalDiagnosticsService(**shared, market_intel_svc=market, industry_intel_svc=industry)


@pytest.mark.parametrize("ex", [TARGET, DAYS[-3]])
def test_industry_returns_and_breadth_use_the_reference_price(ex):
    industry, _ = services(ex, split(ex))
    [row] = industry.get_snapshot(TARGET).industries
    assert row.average_return_5d == pytest.approx(0.005)
    assert (row.advance_count, row.decline_count) == ((1, 0) if ex == TARGET else (0, 0))


def test_industry_leaves_out_a_symbol_with_an_unproven_event():
    industry, _ = services(TARGET, split(TARGET, status="data_insufficient"))
    [row] = industry.get_snapshot(TARGET).industries
    assert row.average_return_5d == 0.0 and (row.advance_count, row.decline_count) == (0, 0)


@pytest.mark.parametrize("ex", [TARGET, DAYS[-3]])
def test_diagnostics_do_not_report_an_ex_date_as_a_crash_or_a_volume_spike(ex):
    _, diagnostics = services(ex, split(ex))
    [item] = [i for i in diagnostics.get_diagnostics(TARGET, include_all=True).items if i.symbol == EX]
    assert item.signals == []
    assert item.change_pct == pytest.approx(0.01 if ex == TARGET else 0.0)
    _, unknown = services(ex)  # the same bars without the event still show the gap
    [item] = [i for i in unknown.get_diagnostics(TARGET, include_all=True).items if i.symbol == EX]
    assert "RELATIVE_STRENGTH_OUTLIER" in {s.type for s in item.signals}


def context(*events, ex: date = TARGET):
    industry, _ = services(ex, *events)
    master = MagicMock()
    master.get_instrument.return_value = SimpleNamespace(
        symbol=EX, code="1111", name="除權", exchange="TWSE", instrument_type="stock", industry="食品工業",
        currency="TWD", listing_status="active", listing_date="2020-01-01", updated_at=str(TARGET),
        leverage_multiplier=1.0)
    master.to_dataframe.return_value = industry.security_master.to_dataframe()
    return TaiwanStockResearchContextService(
        daily_store=Daily(ex), inst_store=empty_store(), margin_store=empty_store(), security_master=master,
        industry_intel_svc=industry, action_store=actions(*events)).get_research_context(EX, TARGET)


@pytest.mark.parametrize("ex", [TARGET, DAYS[-3]])
def test_research_context_returns_span_an_ex_date(ex):
    result = context(split(ex), ex=ex)
    price, technical = result.price_context, result.technical_context
    assert (price.close, price.previous_close) == (50.5, 50.0 if ex == TARGET else 50.5)
    assert price.return_5d == pytest.approx(0.01) and price.return_20d == pytest.approx(0.01)
    assert technical.above_ma20 is True and technical.rsi14 == 100.0
    assert technical.vol_ratio_5d is None  # fewer than five sessions on today's share count
    if ex == TARGET:
        assert (result.market_rules_context.limit_up, result.market_rules_context.limit_down) == (55.0, 45.0)


def test_research_context_withholds_an_unproven_basis():
    result = context(split(TARGET, status="data_insufficient"))
    price, technical = result.price_context, result.technical_context
    assert price.close == 50.5 and price.previous_close is None and price.change_pct is None
    assert price.return_5d is None and technical.ma20 is None and technical.rsi14 is None


def test_cash_dividend_keeps_the_volume_ratio():
    event = replace(split(TARGET), event_type="cash_dividend", free_share_ratio=None)
    assert context(event).technical_context.vol_ratio_5d is not None
