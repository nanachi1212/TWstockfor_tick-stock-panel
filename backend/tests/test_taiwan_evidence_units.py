"""Numbers handed to the AI carry a converted value and a stated unit."""

from __future__ import annotations

from datetime import date

import pytest

from app.taiwan.ai_research import build_evidence_registry
from app.taiwan.daily_brief_models import (
    CandidateFactBrief,
    DeterministicDailyBrief,
    EventFactBrief,
    MarketFactBrief,
    NewsFactBrief,
    PortfolioFactBrief,
    WatchlistFactBrief,
    WatchlistFactItem,
)
from app.taiwan.daily_brief_service import _prompt_facts
from app.taiwan.evidence_units import (
    shares_to_lots,
    signal_values_for_ai,
    technical_panel_for_ai,
    twd_text,
)
from app.taiwan.research_context import (
    EvidenceMeta,
    FundamentalsContextEvidence,
    IndustryContextEvidence,
    InstitutionalContextEvidence,
    MarginContextEvidence,
    MarketContextEvidence,
    OwnershipContextEvidence,
    TaiwanStockResearchContextService,
    _quarter_label,
)

META = EvidenceMeta(classification="KNOWN", source="test")

# Every sent field that holds a share count or an amount of money; a new one must be added to a units note.
SHARE_WORDS = ("_net_", "balance_change", "lending_latest_volume", "lending_volume", "market_turnover", "monthly_revenue", "operating_revenue",
               "gross_profit", "income")


def _context():
    ctx = TaiwanStockResearchContextService().get_research_context("2330.TWSE", target_date=date(2026, 8, 28))
    return ctx.model_copy(deep=True, update={
        "market_context": MarketContextEvidence(
            trade_date="2026-08-28", market_turnover=412_345_678_900.0, advance_count=600, decline_count=400,
            flat_count=100, upper_limit_count=3, lower_limit_count=1, status="current", meta=META),
        "industry_context": IndustryContextEvidence(
            industry="半導體業", turnover_share=0.4123, advance_ratio=0.55, relative_strength_5d=-0.047,
            relative_strength_20d=0.12, status="current", meta=META),
        "institutional_context": InstitutionalContextEvidence(
            foreign_net_1d=1_147_558.0, foreign_net_5d=-300.0, foreign_net_20d=0.0, investment_trust_net_1d=2_000.0,
            investment_trust_net_5d=None, coverage_days_5d=5, status="current", meta=META),
        "margin_context": MarginContextEvidence(
            margin_balance_change_1d=555_000.0, margin_balance_change_5d=-1_000.0, short_balance_change_1d=-2_000.0,
            short_margin_ratio=0.09, status="current", meta=META),
        "fundamentals_context": FundamentalsContextEvidence(
            status="available", as_of_period="2026-12-01", revenue_month="2026-11", eps_quarter="2026Q3",
            latest_monthly_revenue=561_906_541_000.0, latest_eps=29.43, operating_revenue=1_494_243_284_000.0,
            gross_profit=992_378_650_000.0, operating_income=None, net_income=763_340_827_000.0, meta=META),
        "ownership_context": OwnershipContextEvidence(
            status="available", foreign_shareholding_ratio=72.1, securities_lending_latest_volume=1_000_000,
            securities_lending_volume_5d=2_500_000, meta=META),
    })


def test_research_evidence_is_sent_in_lots_and_hundred_millions():
    payload, keys, _ = build_evidence_registry(_context(), None)

    inst = payload["institutional_context"]
    # Was 1147558 without a unit, which the AI wrote as "114.8 萬張".
    assert (inst["foreign_net_1d"], inst["foreign_net_5d"], inst["foreign_net_20d"]) == (1147.558, -0.3, 0.0)
    assert inst["investment_trust_net_5d"] is None
    assert payload["margin_context"]["margin_balance_change_1d"] == 555.0
    assert payload["margin_context"]["short_margin_ratio"] == 0.09
    assert payload["ownership_context"]["securities_lending_latest_volume"] == 1000.0
    assert payload["market_context"]["market_turnover"] == 4123.4568
    assert payload["fundamentals_context"]["latest_monthly_revenue"] == "5,619 億元"
    assert payload["fundamentals_context"]["latest_eps"] == 29.43
    industry = payload["industry_context"]
    assert (industry["turnover_share"], industry["relative_strength_5d"], industry["relative_strength_20d"]) == (41.23, -4.7, 12.0)
    assert not any(key.endswith(".units") for key in keys)


def test_every_share_or_money_section_states_its_unit():
    payload, _, _ = build_evidence_registry(_context(), None)
    checked = 0
    for name, section in payload.items():
        if isinstance(section, dict) and any(word in field for field in section for word in SHARE_WORDS):
            checked += 1
            assert "張" in section.get("units", "") or "億元" in section.get("units", ""), name
    assert checked == 5


def test_revenue_month_and_eps_quarter_are_separate_periods():
    payload, keys, _ = build_evidence_registry(_context(), None)
    fundamentals = payload["fundamentals_context"]
    assert (fundamentals["revenue_month"], fundamentals["eps_quarter"]) == ("2026-11", "2026Q3")
    assert "as_of_period" not in fundamentals
    assert {"fundamentals_context.revenue_month", "fundamentals_context.eps_quarter"} <= keys
    assert "單一季" in fundamentals["units"]


@pytest.mark.parametrize(("period", "label"), [
    ("2026-03-31", "2026Q1"), ("2026-06-30", "2026Q2"), ("2026-09-30", "2026Q3"), ("2026-12-31", "2026Q4"),
    (None, None), ("unknown", None),
])
def test_quarter_label(period, label):
    assert _quarter_label(period) == label


@pytest.mark.parametrize(("kind", "observed", "baseline", "expected"), [
    ("VOLUME_SPIKE", 35_000_000.0, 10_000_000.0, (35_000.0, 10_000.0)),
    ("FOREIGN_FLOW_SPIKE", -1_147_558.0, 200_000.0, (-1147.558, 200.0)),
    ("TRUST_FLOW_SPIKE", 500_000.0, 100_000.0, (500.0, 100.0)),
    ("MARGIN_SURGE", 500_000.0, 100_000.0, (500.0, 100.0)),
    ("SHORT_SURGE", 500_000.0, 100_000.0, (500.0, 100.0)),
    ("TURNOVER_SPIKE", 12_300_000_000.0, 4_000_000_000.0, (123.0, 40.0)),
    ("PRICE_MOVE", 9.9, 0.0, (9.9, 0.0)),
    ("SHORT_MARGIN_RATIO_SPIKE", 12.0, 4.0, (12.0, 4.0)),
    ("PRICE_FLOW_DIVERGENCE", 3.5, -900_000.0, (3.5, -900.0)),
    ("RELATIVE_STRENGTH_OUTLIER", 12.0, 3.0, (12.0, 3.0)),
])
def test_abnormal_signals_state_their_unit(kind, observed, baseline, expected):
    values = signal_values_for_ai(kind, observed, baseline)
    assert (values["observed"], values["baseline"]) == expected
    assert values["units"]


def test_technical_panel_share_counts_become_lots():
    source = {
        "summary": "s", "current_price": 100.0,
        "volume": {"today_volume": 5_000_000.0, "average_20d": None, "ratio": 1.2},
        "institutional": {"total_net_5d": 1_147_558.0, "complete_sessions": 5},
        "margin": {"margin_balance": 27_968_000.0, "margin_change": 0.0},
        "inner_outer": {"outer_pct": 60.0, "trade_volume": 1_000.0, "trade_value": 1e8,
                        "bids": [(100.0, 3_000.0)], "asks": []},
    }
    panel = technical_panel_for_ai(source)
    assert panel["volume"]["today_volume"] == 5000.0 and panel["volume"]["average_20d"] is None
    assert panel["volume"]["ratio"] == 1.2
    assert panel["institutional"]["total_net_5d"] == 1147.558 and panel["institutional"]["complete_sessions"] == 5
    assert (panel["margin"]["margin_balance"], panel["margin"]["margin_change"]) == (27968.0, 0.0)
    assert panel["inner_outer"]["trade_volume"] == 1.0 and panel["inner_outer"]["bids"] == [(100.0, 3.0)]
    assert all("張" in panel[name]["units"] for name in ("volume", "institutional", "margin", "inner_outer"))
    assert source["volume"] == {"today_volume": 5_000_000.0, "average_20d": None, "ratio": 1.2}
    assert technical_panel_for_ai(None) is None


def test_daily_brief_prompt_uses_lots_without_changing_the_saved_brief():
    brief = DeterministicDailyBrief(
        schema_version=2, brief_date="2026-12-22", generated_at="2026-12-22T18:00:00",
        market=MarketFactBrief(trade_date="2026-12-22", total_turnover=412_345_678_900.0, foreign_net=-123_456_000.0),
        portfolio=PortfolioFactBrief(),
        watchlist=WatchlistFactBrief(unusual_volume=[WatchlistFactItem(symbol="2330.TWSE", volume=35_000_000.0)]),
        candidates=CandidateFactBrief(), events=EventFactBrief(), news=NewsFactBrief(),
    )
    facts = _prompt_facts(brief)
    assert facts["market"]["foreign_net"] == -123_456.0 and facts["market"]["investment_trust_net"] is None
    assert facts["market"]["total_turnover"] == 4123.4568
    assert facts["market"]["institutional_unit"] == "lots" and "張" in facts["market"]["units"]
    assert facts["watchlist"]["unusual_volume"][0]["volume"] == 35_000.0
    assert brief.market.foreign_net == -123_456_000.0 and brief.market.institutional_unit == "shares"


def test_a_single_share_is_not_rounded_to_zero():
    assert shares_to_lots(1) == 0.001
    assert shares_to_lots(None) is None


@pytest.mark.parametrize(("amount", "text"), [
    (1_260_797_330_000, "12,608 億元"),  # the bare number came back as "1,260.80 億元"
    (90_900_000_000, "909.00 億元"),
    (6_376_123_456, "63.76 億元"),
    (-12_345_678, "-0.1235 億元"),
    (None, None),
])
def test_money_is_sent_as_text_ready_to_copy(amount, text):
    assert twd_text(amount) == text
