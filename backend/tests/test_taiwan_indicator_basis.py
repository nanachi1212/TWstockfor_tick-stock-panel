"""Indicators must share one price and share-count basis with the quote they are shown beside."""
from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.taiwan.adjust import (
    adjust_display_history,
    adjust_indicator_history,
    with_share_count_epoch,
)
from app.taiwan.corporate_actions import (
    CorporateActionEvent,
    CorporateActionStore,
    event_market_open,
)
from app.taiwan.detail_service import TaiwanStockDetailService
from app.taiwan.screener import TaiwanScreenerService
from app.taiwan.watchlist_enrichment import _taiwan_daily_fallback_map, _taiwan_indicator_map

START = date(2026, 1, 1)
SYMBOL = "1111.TWSE"


def _event(day: date, kind: str = "cash_dividend", factor: float = 0.9, status: str = "verified"):
    verified = status == "verified"
    return CorporateActionEvent(
        symbol=SYMBOL, exchange="TWSE", effective_date=day, effective_at=event_market_open(day),
        event_type=kind, previous_close=100.0, reference_price=100 * factor,
        factor=factor if verified else None, cash_dividend=None,
        free_share_ratio=1 / factor - 1 if kind == "stock_dividend" else None, reduction_ratio=None,
        source="TWT49U", source_url="u", retrieved_at=event_market_open(day), status=status)


def _history(closes: list[float], symbol: str = SYMBOL, start: date = START) -> pl.DataFrame:
    n = len(closes)
    return pl.DataFrame({
        "symbol": [symbol] * n, "date": [start + timedelta(days=i) for i in range(n)],
        **{c: [float(x) for x in closes] for c in ("open", "high", "low", "close")},
        "volume": [1000.0] * n, "amount": [1e8] * n,
    })


def _store(*events, start: date = START, end: date = date(2026, 12, 31)):
    return SimpleNamespace(read_verified_coverage=lambda: (start, end, tuple(events)),
                           observed_events=lambda: tuple(events))


def _price_store(event):
    event = replace(event, raw_fields='{"除權息參考價": "90"}')
    return SimpleNamespace(events_for_price_reference=lambda day: (event,), observed_events=lambda: (event,))


def _daily_store(history: pl.DataFrame):
    return SimpleNamespace(available_dates=lambda: sorted(history["date"].unique().to_list()),
                           read_range=lambda symbols, start, end: history)


def test_split_without_an_official_event_makes_the_symbol_unusable():
    split = _history([100.0] * 10 + [25.0] * 10)
    crash = _history([100.0] * 10 + [69.0] * 10, "2222.TWSE")  # the worst real day (silver futures ETF)
    halted = _history([100.0] * 9 + [0.0] + [25.0] * 10, "3333.TWSE")
    # Second session of a new listing: no price limit applies.
    listed = _history([20.0, 60.0, 61.0, 62.0], "4444.TWSE", START + timedelta(days=10))
    late = _history([20.0] * 8 + [60.0], "5555.TWSE", START + timedelta(days=5))
    _, unusable = adjust_indicator_history(
        pl.concat([split, crash, halted, listed, late]), (), date(2026, 1, 20))
    assert unusable == {SYMBOL, "3333.TWSE", "5555.TWSE"}
    # The verdict on one symbol does not depend on what else is in the batch.
    assert adjust_indicator_history(listed, (), date(2026, 1, 20))[1] == set()
    assert adjust_indicator_history(late, (), date(2026, 1, 20))[1] == {"5555.TWSE"}


def test_watchlist_indicators_do_not_fall_on_an_ex_date():
    ex = START + timedelta(days=65)
    history = _history([100.0] * 65 + [90.0] * 5)
    row = _taiwan_indicator_map([SYMBOL], _daily_store(history), _store(_event(ex)))[SYMBOL]
    assert row["ma20"] == pytest.approx(90.0) and row["ma60"] == pytest.approx(90.0)
    assert row["momentum_5d"] == pytest.approx(0.0) and row["macd_dif"] == pytest.approx(0.0)
    assert row["vol_ma5"] == 1000.0

    raw = _taiwan_indicator_map([SYMBOL], _daily_store(history), _store())[SYMBOL]
    assert raw["ma20"] == pytest.approx(97.5)  # nothing observed: unchanged raw basis


def test_a_missing_source_does_not_erase_known_ex_dates(tmp_path):
    ex = START + timedelta(days=65)
    store = CorporateActionStore(tmp_path)
    store.save([_event(ex)])
    assert store.read_verified_coverage() is None  # no coverage marker yet
    history = _history([100.0] * 65 + [90.0] * 5)
    row = _taiwan_indicator_map([SYMBOL], _daily_store(history), store)[SYMBOL]
    assert row["ma20"] == pytest.approx(90.0) and row["momentum_5d"] == pytest.approx(0.0)


def test_daily_fallback_measures_an_ex_date_from_the_reference_price():
    history = _history([100.0, 100.0, 91.0])
    day = START + timedelta(days=2)
    store = SimpleNamespace(latest_date=lambda: day, read_range=lambda symbols, start, end: history)
    row = _taiwan_daily_fallback_map([SYMBOL], store, _price_store(_event(day)))[SYMBOL]
    assert row["prev_close"] == 90.0 and row["change_pct"] == pytest.approx(100 / 90)
    unknown = _taiwan_daily_fallback_map([SYMBOL], store, _price_store(_event(day, status="data_insufficient")))[SYMBOL]
    assert unknown["prev_close"] is None and unknown["change_pct"] is None


def test_watchlist_withholds_what_an_unproven_or_share_changing_event_breaks():
    history = _history([100.0] * 67 + [90.0] * 3)
    ex = START + timedelta(days=67)
    unproven = _taiwan_indicator_map([SYMBOL], _daily_store(history),
                                     _store(_event(ex, status="data_insufficient")))[SYMBOL]
    assert unproven.get("ma5") is None and unproven.get("rsi_14") is None
    stock = _taiwan_indicator_map([SYMBOL], _daily_store(history),
                                  _store(_event(ex, "stock_dividend")))[SYMBOL]
    assert stock["ma5"] == pytest.approx(90.0) and stock["vol_ma5"] is None


def test_share_count_epoch_counts_only_share_changing_events():
    history = pl.concat([_history([1.0] * 6), _history([1.0] * 6, "2222.TWSE")])
    events = [_event(START + timedelta(days=2)), _event(START + timedelta(days=3), "stock_dividend"),
              _event(START + timedelta(days=5), "stock_dividend")]
    epochs = with_share_count_epoch(history, events).filter(pl.col("symbol") == SYMBOL)
    assert epochs["_share_count_epoch"].to_list() == [0, 0, 0, 1, 1, 2]
    other = with_share_count_epoch(history, events).filter(pl.col("symbol") != SYMBOL)
    assert other["_share_count_epoch"].to_list() == [0] * 6
    assert with_share_count_epoch(history, ())["_share_count_epoch"].to_list() == [0] * 12


def test_display_history_applies_known_events_before_the_coverage_start():
    history = _history([100.0] * 5 + [90.0] * 5)
    event = _event(START + timedelta(days=5))
    adjusted, _ = adjust_display_history(history, _store(event))
    assert adjusted["close"].to_list() == pytest.approx([90.0] * 10)
    late, unusable = adjust_display_history(history, _store(event, start=START + timedelta(days=1)))
    assert late["close"].to_list() == pytest.approx([90.0] * 10) and unusable == set()


def test_timeframe_verdicts_ignore_the_dividend_gap():
    closes = [100 * 1.002**i for i in range(300)]
    ex = START + timedelta(days=299)
    gapped = _history([*closes[:299], closes[299] * 0.9]).drop("symbol").with_columns(pl.col("date").cast(pl.Utf8))
    service = SimpleNamespace(action_store=_store(_event(ex)))
    daily = TaiwanStockDetailService._aggregate_timeframe_verdicts(service, SYMBOL, gapped)[0]
    assert daily.status == "available" and "站上" in daily.summary and "低於" not in daily.summary

    service.action_store = _store(_event(ex, status="data_insufficient"))
    withheld = TaiwanStockDetailService._aggregate_timeframe_verdicts(service, SYMBOL, gapped)
    assert [v.status for v in withheld] == ["data_insufficient"] * 3
    assert "無法核對" in withheld[0].summary


def test_screener_volume_ratio_is_withheld_across_a_share_count_change():
    ex = START + timedelta(days=62)
    history = _history([100.0] * 62 + [90.0] * 3)
    service = TaiwanScreenerService(
        security_master=SimpleNamespace(), daily_store=_daily_store(history),
        action_store=SimpleNamespace(read_verified_window=lambda a, b: (_event(ex, "stock_dividend"),),
                                     events_for_price_reference=lambda day: ()))
    row = service._compute_batch_indicators([SYMBOL], extended=True)[0].row(0, named=True)
    assert row["ma5"] == pytest.approx(90.0)
    assert row["vol_ratio_5d"] is None and row["vol_ratio_20d"] is None
    assert row["avg_volume_5d"] == 1000.0


def test_screener_does_not_show_an_older_institutional_or_margin_row_as_current():
    newest, older = date(2026, 10, 14), date(2026, 10, 8)
    rows = {"symbol": ["A.TWSE", "B.TWSE"], "date": [newest, older], "status": ["official"] * 2}
    institutional = pl.DataFrame({**rows, "foreign_net": [1, 9], "investment_trust_net": [1, 9], "dealer_net": [1, 9]})
    margin = pl.DataFrame({**rows, **{c: [1.0, 9.0] for c in (
        "margin_balance", "margin_change", "short_balance", "short_change", "short_margin_ratio")}})
    service = TaiwanScreenerService(
        security_master=SimpleNamespace(), daily_store=SimpleNamespace(available_dates=lambda: [newest]),
        institutional_store=SimpleNamespace(read_latest_per_symbol=lambda symbols: institutional),
        margin_store=SimpleNamespace(read_latest_per_symbol=lambda symbols: margin))
    base = pl.DataFrame({"symbol": ["A.TWSE", "B.TWSE"], "date": [newest] * 2, "volume": [1.0, 1.0]})
    joined, inst_date, margin_date, _ = service._join_institutional_margin(base, ["A.TWSE", "B.TWSE"])
    a, b = joined.sort("symbol").to_dicts()
    assert (a["foreign_net"], a["margin_balance"], inst_date, margin_date) == (1.0, 1.0, "2026-10-14", "2026-10-14")
    assert b["foreign_net"] is None and b["institutional_date"] is None and b["margin_balance"] is None
