"""Trend-quality live model: factors, selection, coexistence with v1 and alerts."""
from __future__ import annotations

import itertools
import json
import math
import statistics
from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.taiwan.corporate_actions import CorporateActionEvent, event_market_open
from app.taiwan.monthly_revenue_evidence import RevenueHistory, shift_period
from app.taiwan.providers.corporate_actions import SOURCE_URLS
from app.taiwan.quant import live_contract, live_runner, live_store
from app.taiwan.quant.baseline import deterministic_percentiles, shared_percentiles
from app.taiwan.quant.live_contract import (
    LiveModel,
    TrendQualityModel,
    TrendRevenueModel,
    canonical_json,
)
from app.taiwan.quant.live_runner import (
    CurrentLiveSource,
    ExtendedSource,
    LiveInputs,
    build_live_batch,
    run_current_live,
)
from app.taiwan.quant.live_store import LiveLedger
from app.taiwan.quant.revenue_momentum import build_revenue_factors
from app.taiwan.quant.trend_quality import WARMUP_SESSIONS, build_trend_quality_panel
from app.taiwan.realtime.calendar import TAIPEI_TZ, TaiwanTradingCalendar

DAY = date(2026, 9, 21)
NOW = datetime(2026, 9, 21, 17, tzinfo=TAIPEI_TZ)
STEADY, VOLATILE, FALLING, PINNED = "2330.TWSE", "8069.TPEX", "2881.TWSE", "2454.TWSE"


def weekdays(count: int) -> list[date]:
    days, day = [], DAY
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return days[::-1]


def price(symbol: str, n: int) -> float:
    wave = math.sin(n)
    return {STEADY: 100 * 1.002 ** n * (1 + 0.008 * wave), VOLATILE: 100 * 1.001 ** n * (1 - 0.05 * wave),
            FALLING: 300 * 0.999 ** n * (1 + 0.02 * wave), PINNED: 50 * (1 + 0.0002 * n / 260)}[symbol]


def bars(symbol: str, days: list[date]) -> list[dict]:
    return [{"symbol": symbol, "date": day, "open": price(symbol, n), "high": price(symbol, n) * 1.01,
             "low": price(symbol, n) * 0.99, "close": price(symbol, n), "volume": 1e6, "amount": 5e7}
            for n, day in enumerate(days)]


def revenue_history(growth: dict[str, float], due: str = "2026-08", **changes) -> RevenueHistory:
    """24 months per issuer; above 1 the growth accelerates, below 1 the decline does."""
    values = {symbol.split(".")[0]: {shift_period(due, back): round(1e6 * rate ** ((24 - back) ** 2 / 24)) for back in range(24)}
              for symbol, rate in growth.items()}
    return RevenueHistory(**{"cutoff": NOW, "status": "available", "due_period": due, "values": values,
                             "digest": "d" * 64, **changes})


REVENUE = revenue_history({STEADY: 1.02, VOLATILE: 0.998, FALLING: 0.99, PINNED: 1.0})


def live_inputs(symbols=(STEADY, VOLATILE, FALLING, PINNED), sessions: int = 260) -> LiveInputs:
    days = weekdays(sessions)
    history = [row for symbol in symbols for row in bars(symbol, days)]
    master, observed = [], []
    for symbol in symbols:
        code, exchange = symbol.split(".")
        master.append({"symbol": symbol, "code": code, "exchange": exchange, "name": f"公司{code}",
                       "instrument_type": "stock", "listing_status": "active", "is_supported": True,
                       "cfi_code": None, "source": f"{exchange}_OPENAPI", "updated_at": NOW.isoformat()})
        latest = next(row for row in history if row["symbol"] == symbol and row["date"] == DAY)
        observed.append({**latest, "exchange": exchange, "observed": True, "retrieved_at": NOW.isoformat(),
                         "source": "twse:MI_INDEX:ALLBUT0999" if exchange == "TWSE" else "tpex:dailyQuotes"})
    calendar = TaiwanTradingCalendar(known_trading_days=set(days))
    evidence = tuple(calendar.day_evidence(days[0] + timedelta(days=i), exchange)
                     for i in range((DAY - days[0]).days + 1) for exchange in ("TWSE", "TPEX"))
    return LiveInputs(DAY, NOW, pl.DataFrame(master), pl.DataFrame(observed), pl.DataFrame(history), (),
                      {"status": "verified", "start": days[0], "end": DAY,
                       "sources": sorted(SOURCE_URLS), "retrieved_at": NOW}, evidence, REVENUE)


def split_event(symbol: str, day: date, factor: float | None = 0.5) -> CorporateActionEvent:
    return CorporateActionEvent(
        symbol=symbol, exchange=symbol.split(".")[1], effective_date=day, effective_at=event_market_open(day),
        event_type="stock_dividend", previous_close=100.0, reference_price=100.0 * (factor or 1),
        factor=factor, cash_dividend=None, free_share_ratio=1.0, reduction_ratio=None, source="TWT49U",
        source_url="https://www.twse.com.tw/", retrieved_at=NOW,
        status="verified" if factor else "data_insufficient",
        precision_method="official_reference_ratio" if factor else "unresolved")


def test_factors_match_the_written_definition():
    rows = bars(VOLATILE, weekdays(WARMUP_SESSIONS + 5))
    closes = [row["close"] for row in rows]
    returns = [b / a - 1 for a, b in itertools.pairwise(closes)]
    panel = build_trend_quality_panel(pl.DataFrame(rows), events=(), as_of=DAY).row(0, named=True)
    assert panel["factor_status"] == "available"
    assert panel["high_proximity_240d"] == pytest.approx(closes[-1] / max(row["high"] for row in rows[-240:]))
    assert panel["risk_adjusted_momentum_120d"] == pytest.approx(
        (closes[-1] / closes[-121] - 1) / (statistics.pstdev(returns[-120:]) * math.sqrt(120)))
    assert panel["low_volatility_60d"] == pytest.approx(-statistics.pstdev(returns[-60:]))
    assert panel["adv20_twd"] == pytest.approx(5e7)


def test_a_split_does_not_look_like_a_crash_and_an_unproven_one_is_withheld():
    days = weekdays(WARMUP_SESSIONS)
    clean = pl.DataFrame(bars(STEADY, days))
    after = pl.col("date") >= days[-30]
    split = clean.with_columns(
        pl.when(after).then(pl.col(c) * 0.5).otherwise(pl.col(c)).alias(c) for c in ("open", "high", "low", "close"))
    expected = build_trend_quality_panel(clean, events=(), as_of=DAY).row(0, named=True)
    actual = build_trend_quality_panel(split, events=(split_event(STEADY, days[-30]),), as_of=DAY).row(0, named=True)
    for factor in TrendQualityModel.features:
        assert actual[factor] == pytest.approx(expected[factor])
    unproven = build_trend_quality_panel(
        split, events=(split_event(STEADY, days[-30], None),), as_of=DAY).row(0, named=True)
    assert unproven["factor_status"] == "adjustment_unverified"
    assert unproven["adjustment_status"] == "data_insufficient"
    assert all(unproven[factor] is None for factor in TrendQualityModel.features)


@pytest.mark.parametrize(("change", "status"), [
    (lambda frame: frame.slice(1), "insufficient_history"),
    (lambda frame: frame.with_columns(pl.when(pl.col("date") == frame["date"][100]).then(None)
                                      .otherwise(pl.col("close")).alias("close")), "session_without_price"),
])
def test_an_incomplete_year_has_no_factor(change, status):
    frame = change(pl.DataFrame(bars(STEADY, weekdays(WARMUP_SESSIONS))))
    row = build_trend_quality_panel(frame, events=(), as_of=DAY).row(0, named=True)
    assert row["factor_status"] == status
    assert all(row[factor] is None for factor in TrendQualityModel.features)


def test_steady_riser_outranks_a_volatile_one_and_a_pinned_price_is_excluded():
    snapshot = build_live_batch(live_inputs(), TrendQualityModel()).snapshot
    assert [row["symbol"] for row in snapshot["ranking"]] == [STEADY, VOLATILE, FALLING]
    assert snapshot["ranking_exclusions"] == {PINNED: "price_pinned"}
    signal, = snapshot["signals"]
    assert (signal["symbol"], signal["rank"], signal["score"]) == (STEADY, 1, 1.0)
    assert signal["reason_summary"] == "股價接近一年高點、半年漲勢穩定、近 60 日波動小、進入既有 Top 10。"
    assert "risk_adjusted_momentum_120d_positive" in signal["reason_codes"]
    assert snapshot["model"]["model_id"] == "tw-eod-trend-quality"
    features = {row["symbol"]: row for row in snapshot["features"]}
    assert features[STEADY]["volatility_60d"] > 0 and features[STEADY]["adv20_twd"] == pytest.approx(5e7)


def test_revenue_factors_match_the_written_definition():
    months = {shift_period("2026-08", back): 100 + back for back in range(24)}  # 24 months ago is the highest
    months["2026-08"] = 180
    values = {"2330": months,
              "8069": {period: value for period, value in months.items() if period != "2025-01"},  # year-ago gap
              "2881": {**months, "2026-03": 0, "2026-08": -5}}
    history = revenue_history({}, values=values)
    rows = {row["symbol"]: row for row in build_revenue_factors(history, [*map(str, (STEADY, VOLATILE, FALLING)), PINNED]).to_dicts()}
    year, before = [180, *range(101, 112)], list(range(112, 124))
    assert rows[STEADY]["revenue_high_12m"] == 1.0
    assert rows[STEADY]["revenue_acceleration"] == pytest.approx(sum(year[:3]) / sum(before[:3]) - sum(year) / sum(before))
    assert rows[VOLATILE]["revenue_high_12m"] == 1.0 and rows[VOLATILE]["revenue_acceleration"] is None
    assert rows[FALLING]["revenue_high_12m"] == pytest.approx(-5 / 111)  # an official negative month stays negative
    assert rows[PINNED]["revenue_high_12m"] is None and rows[PINNED]["revenue_acceleration"] is None
    assert {row["revenue_period"] for row in rows.values()} == {"2026-08"}


def test_equal_values_share_a_rank_instead_of_favouring_later_codes():
    values = {"1101": 1.0, "2330": 0.5, "9910": 1.0, "3008": 1.0}
    assert shared_percentiles(values) == {"2330": 0.25, "1101": 0.75, "3008": 0.75, "9910": 0.75}
    distinct = {"a": 3.0, "b": 1.0, "c": 2.0}
    assert shared_percentiles(distinct) == deterministic_percentiles(distinct)
    # Every issuer at a new revenue high: the code order must not decide.
    level = revenue_history({STEADY: 1.0, VOLATILE: 1.0, FALLING: 1.0, PINNED: 1.0})
    rows = build_live_batch(replace(live_inputs(), revenue=level), TrendRevenueModel()).snapshot["ranking"]
    assert {row["feature_percentiles"]["revenue_high_12m"] for row in rows} == {2 / 3}


def test_revenue_model_ranks_five_factors_and_excludes_an_issuer_without_revenue():
    inputs = live_inputs()
    snapshot = build_live_batch(inputs, TrendRevenueModel()).snapshot
    assert [row["symbol"] for row in snapshot["ranking"]] == [STEADY, VOLATILE, FALLING]
    assert set(snapshot["ranking"][0]["feature_percentiles"]) == set(TrendRevenueModel.features)
    assert snapshot["revenue_history"] == {"due_period": "2026-08", "digest": "d" * 64, "observed_before": NOW}
    assert "月營收接近一年新高" in snapshot["signals"][0]["reason_summary"]
    without = replace(inputs, revenue=revenue_history({STEADY: 1.02, FALLING: 0.99, PINNED: 1.0}))
    excluded = build_live_batch(without, TrendRevenueModel()).snapshot
    assert {row["symbol"]: row["reason"] for row in excluded["factor_coverage"]} == {
        VOLATILE: "revenue_history_incomplete"}
    assert [row["symbol"] for row in excluded["ranking"]] == [STEADY, FALLING]


@pytest.mark.parametrize(("revenue", "reason"), [
    (None, "revenue_history_unavailable"),
    (revenue_history({}, status="incomplete", values={}, digest=None), "revenue_history_incomplete"),
    (revenue_history({}, cutoff=NOW + timedelta(seconds=1)), "revenue_history_after_cutoff"),
])
def test_unusable_revenue_blocks_only_the_model_that_needs_it(revenue, reason):
    inputs = replace(live_inputs(), revenue=revenue)
    with pytest.raises(ValueError, match=reason):
        build_live_batch(inputs, TrendRevenueModel())
    for model in (LiveModel(), TrendQualityModel()):
        assert build_live_batch(inputs, model).snapshot == build_live_batch(live_inputs(), model).snapshot


def test_a_falling_stock_is_never_selected_even_at_the_top_of_a_weak_market():
    snapshot = build_live_batch(live_inputs(symbols=(FALLING,)), TrendQualityModel()).snapshot
    assert snapshot["ranking"][0]["score"] == 1.0
    assert snapshot["signals"] == []


def test_a_missing_session_inside_the_year_excludes_only_that_symbol():
    inputs = live_inputs()
    gap = weekdays(150)[0]
    gapped = replace(inputs, history=inputs.history.filter(
        ~((pl.col("symbol") == VOLATILE) & (pl.col("date") == gap))))
    snapshot = build_live_batch(gapped, TrendQualityModel()).snapshot
    assert snapshot["ranking_exclusions"][VOLATILE] == "incomplete_trading_session_window"
    unresolved = tuple(replace(e, status="unresolved") if e.date == gap else e for e in inputs.session_evidence)
    with pytest.raises(ValueError, match="feature_session_evidence_unresolved"):
        build_live_batch(replace(inputs, session_evidence=unresolved), TrendQualityModel())


def test_a_jump_before_the_factor_window_is_ignored():
    days = weekdays(WARMUP_SESSIONS + 30)
    clean = pl.DataFrame(bars(STEADY, days))
    jumped = clean.with_columns(
        pl.when(pl.col("date") < days[20]).then(pl.col(c) * 4).otherwise(pl.col(c)).alias(c)
        for c in ("open", "high", "low", "close"))
    assert build_trend_quality_panel(jumped, events=(), as_of=DAY).equals(
        build_trend_quality_panel(clean, events=(), as_of=DAY))


def test_a_year_of_history_is_required():
    with pytest.raises(ValueError, match="requires_241_verified_price_sessions"):
        build_live_batch(live_inputs(sessions=200), TrendQualityModel())


def test_stored_momentum_definition_never_changes():
    # An activated definition is immutable; a new default field would block every later run.
    assert canonical_json(LiveModel().describe()) == (
        '{"factor_version":"tw-factors-v1","feature_schema_version":"live-features-v1",'
        '"features":["momentum_20d","momentum_5d","momentum_60d"],"historical_primary_oos":'
        '{"reason":"authoritative_historical_ordinary_stock_subtype_unavailable","status":"blocked"},'
        '"min_adv20_twd":10000000,"min_rank":0.7,"min_warmup_sessions":61,"model_id":"tw-eod-momentum",'
        '"model_key":"0412e0f217249fd8b674efe03b7f66ff0f10e6e2b33143f421e3cb5fab43627f",'
        '"policy_version":"live-momentum-policy-v1","top_n":10,"universe_contract":"current_live_verified_v1",'
        '"usage_scope":"experimental_live","validation_state":"unvalidated","version":"v1",'
        '"weight_policy":"equal_weight_fixed_not_fitted"}')


@pytest.fixture
def ledger(tmp_path):
    calendar = TaiwanTradingCalendar(known_trading_days=set(weekdays(300)))
    return LiveLedger(tmp_path / "live", clock=lambda: NOW, evidence=calendar.day_evidence)


def test_both_models_freeze_but_only_the_primary_feeds_the_daily_list(ledger, monkeypatch):
    source = SimpleNamespace(load=lambda day: live_inputs(), evidence=ledger.evidence)
    momentum, trend = LiveModel(), TrendQualityModel()
    for model in (momentum, trend):
        assert run_current_live(source=source, ledger=ledger, model=model, record=False)["status"] == "frozen"
    assert ledger.latest_operation() is None
    for primary, other in ((momentum, trend), (trend, momentum)):
        monkeypatch.setattr(live_store, "PRIMARY_LIVE_MODEL", primary)
        assert [run["model_key"] for run in ledger.list_runs()] == [primary.key]
        assert [run["model_key"] for run in ledger.list_runs(model_key=other.key)] == [other.key]


def test_history_before_the_primary_model_stays_visible(ledger, monkeypatch):
    trend = TrendQualityModel()
    monkeypatch.setattr(live_store, "PRIMARY_LIVE_MODEL", trend)
    ledger.activate(trend)
    snapshot = json.dumps({"signals": []})
    with ledger._connect() as db:
        db.execute("INSERT INTO models VALUES ('old','{}','2026-09-01','x')")
        db.executemany("INSERT INTO runs VALUES (?,?,'d',?,'x')", [
            ("old", "2026-09-18", snapshot), ("old", DAY.isoformat(), snapshot),
            (trend.key, DAY.isoformat(), snapshot)])
    assert [(run["model_key"], run["session"]) for run in ledger.list_runs()] == [
        (trend.key, DAY.isoformat()), ("old", "2026-09-18")]


def test_the_daily_list_uses_the_validated_model_and_keeps_momentum_for_comparison():
    assert live_contract.PRIMARY_LIVE_MODEL.model_id == "tw-eod-trend-revenue"
    assert [model.model_id for model in live_contract.SHADOW_LIVE_MODELS] == ["tw-eod-momentum"]


def split_inputs(days: int = 200) -> tuple[LiveInputs, pl.DataFrame]:
    """What the primary collects, and the older bars only the daily store has."""
    full, start = live_inputs(sessions=280), DAY - timedelta(days=days)
    primary = replace(
        full, history=full.history.filter(pl.col("date") >= start), revenue=None,
        session_evidence=tuple(e for e in full.session_evidence if e.date >= start),
        action_coverage={**full.action_coverage, "start": start})
    return primary, full.history.filter(pl.col("date") < start)


def comparison_source(monkeypatch, *, events=(), revenue=(REVENUE,), days: int = 380) -> tuple[ExtendedSource, list]:
    primary, older = split_inputs()
    fetched, answers = [], list(revenue)
    base = SimpleNamespace(
        load=lambda session: primary, evidence=None, clock=lambda: NOW,
        actions=lambda start, end: fetched.append((start, end)) or ((), {}),
        daily=SimpleNamespace(read_range=lambda symbols, start, end: older.filter(
            pl.col("date").is_between(start, end))))
    monkeypatch.setattr(live_runner, "_official_calendar", lambda today, days: TaiwanTradingCalendar())
    monkeypatch.setattr(live_runner, "ObservedUniverseStore", lambda: SimpleNamespace(
        day_evidence=lambda exchange, day, calendar: calendar.day_evidence(day, exchange)))
    monkeypatch.setattr(live_runner.CorporateActionStore, "read_verified_window", lambda self, start, end: events)
    monkeypatch.setattr(live_runner, "MonthlyRevenueEvidenceStore",
                        lambda: SimpleNamespace(history_as_of=lambda cutoff, session: answers.pop(0)))
    monkeypatch.setattr(live_runner, "refresh_monthly_revenue_evidence", lambda store: fetched.append("revenue"))
    return ExtendedSource(base, days), fetched


def test_comparison_source_extends_the_primary_evidence_without_changing_it(monkeypatch):
    source, fetched = comparison_source(monkeypatch)
    inputs, primary = source.load(DAY), source.base.load(DAY)
    start = DAY - timedelta(days=380)
    assert fetched == [] and inputs.action_coverage["start"] == start and inputs.revenue is REVENUE
    assert inputs.history.filter(pl.col("date") >= primary.action_coverage["start"]).equals(primary.history)
    assert {e.date for e in inputs.session_evidence} == {start + timedelta(days=i) for i in range(381)}
    snapshot = build_live_batch(inputs, TrendRevenueModel()).snapshot
    assert [row["symbol"] for row in snapshot["ranking"]] == [STEADY, VOLATILE, FALLING]


def test_comparison_source_falls_back_to_official_requests(monkeypatch):
    incomplete = revenue_history({}, status="incomplete", values={}, digest=None)
    source, fetched = comparison_source(monkeypatch, events=None, revenue=(incomplete, REVENUE))
    primary_start = DAY - timedelta(days=200)
    assert source.load(DAY).revenue is REVENUE
    assert fetched == [(DAY - timedelta(days=380), primary_start - timedelta(days=1)), "revenue"]
    assert source.revenue_history(DAY) is None  # the store raises: no answer is left


def test_an_older_contradiction_blocks_only_the_long_window_model(monkeypatch):
    source, _ = comparison_source(monkeypatch)
    closed = weekdays(230)[0]  # inside the one-year window, before the primary window
    monkeypatch.setattr(live_runner, "_official_calendar",
                        lambda today, days: TaiwanTradingCalendar(known_holidays={closed}))
    with pytest.raises(ValueError, match=f"feature_session_evidence_unresolved:TPEX:{closed}"):
        build_live_batch(source.load(DAY), TrendRevenueModel())
    assert build_live_batch(source.base.load(DAY), LiveModel()).snapshot["signals"]


def test_holiday_schedules_cover_every_year_of_the_window(monkeypatch):
    years = []
    monkeypatch.setattr("app.taiwan.trading_day_evidence.fetch_twse_closures",
                        lambda year: years.append(year) or set())
    live_runner._official_calendar(date(2027, 1, 4), TrendRevenueModel.history_days)
    live_runner._official_calendar(date(2027, 1, 4))
    assert years == [2025, 2026, 2027, 2026, 2027]


@pytest.mark.parametrize("failure", [None, RuntimeError("long window")])
def test_a_failed_long_window_blocks_the_daily_list_but_not_the_comparison(ledger, monkeypatch, failure):
    collected, order = [], []

    class Source(CurrentLiveSource):
        def __init__(self):
            self.inputs = None

        def _collect(self, session):
            collected.append(session)
            return replace(live_inputs(), revenue=None)

        def evidence(self, day, exchange):
            return ledger.evidence(day, exchange)

        def close(self):
            pass

    class Extended:
        def __init__(self, base, days):
            self.base = base

        def load(self, session):
            order.append("extended")
            assert ledger.latest_operation() is None
            if failure:
                raise failure
            return replace(self.base.load(session), revenue=REVENUE)

    monkeypatch.setattr(live_runner, "CurrentLiveSource", Source)
    monkeypatch.setattr(live_runner, "ExtendedSource", Extended)
    monkeypatch.setattr(live_runner, "LiveLedger", lambda evidence: ledger)
    monkeypatch.setattr(live_runner, "_evaluate_live_quant_alerts",
                        lambda *args: order.append("alerts") or {"status": "available"})
    result = live_runner.run_live_cycle()
    assert result["freeze"]["status"] == ("blocked" if failure else "frozen")
    assert order == ["extended", "alerts"]
    assert [row["status"] for row in result["shadow"]] == ["frozen"]
    assert collected == [DAY]
    assert "shadow" not in ledger.latest_operation()
    assert [run["model_key"] for run in ledger.list_runs()] == ([] if failure else [TrendRevenueModel().key])
