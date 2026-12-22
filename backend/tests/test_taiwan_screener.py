"""Unit and Integration tests for Taiwan Screener Service (Phase 6B).

Covers:
  - Supported universe only (warrants/unsupported excluded)
  - TWSE vs TPEx filtering
  - Stock vs ETF filtering
  - change_pct canonical decimal representation (0.05 = 5%)
  - Volume canonical representation in shares
  - Missing data is None/null, never converted to 0
  - Price limit proximity & NO_LIMIT not_applicable (distance is null)
  - Technical indicator calculations & filtering (MA, RSI, Momentum, VolRatio)
  - Institutional & Margin joins
  - Deterministic sort with symbol ASC tie-breaker
  - Pagination applied after filtering
  - Same request produces 100% deterministic results
  - Zero external provider / HTTP calls during screening
  - POST /api/taiwan/screener/run router integration
"""
from __future__ import annotations

import tempfile
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.taiwan.daily_store import TaiwanDailyStore
from app.taiwan.screener import (
    TaiwanScreenerRequest,
    TaiwanScreenerService,
)
from app.taiwan.universe import get_security_master


def _seed_daily_store(store: TaiwanDailyStore, days: int = 30):
    """Seed synthetic daily data for key test symbols."""
    symbols = [
        ("2330.TWSE", 2000.0, 50000.0),    # TSMC: ~2000 TWD, 50k shares
        ("0050.TWSE", 100.0, 200000.0),    # ETF: ~100 TWD, 200k shares
        ("00631L.TWSE", 35.0, 1000000.0),  # Leveraged ETF 2x: ~35 TWD
        ("00632R.TWSE", 10.0, 800000.0),   # Inverse ETF 1x: ~10 TWD
        ("00646.TWSE", 75.0, 20000.0),     # Foreign ETF (NO_LIMIT): ~75 TWD
        ("8069.TPEX", 150.0, 30000.0),     # TPEx stock: ~150 TWD
    ]

    start_date = date(2026, 7, 20)
    for sym, base_price, base_vol in symbols:
        rows = []
        for i in range(days):
            d = start_date + timedelta(days=i)
            if d.weekday() >= 5:
                continue
            # Progressive trend so change_pct and RSI have distinct values
            factor = 1.0 + (i * 0.005)
            p = round(base_price * factor, 2)
            rows.append({
                "symbol": sym,
                "date": d.isoformat(),
                "open": p - 1.0,
                "high": p + 2.0,
                "low": p - 2.0,
                "close": p,
                "volume": base_vol * (1.0 + (i % 3) * 0.1),
                "amount": p * base_vol,
                "quote_ts": None,
            })
        store.write_batch(pl.DataFrame(rows))


@pytest.fixture
def tmp_store():
    with tempfile.TemporaryDirectory() as d:
        store = TaiwanDailyStore(data_dir=Path(d) / "daily")
        _seed_daily_store(store, days=30)
        yield store


@pytest.fixture
def screener_service(tmp_store):
    return TaiwanScreenerService(daily_store=tmp_store)


class TestTaiwanScreenerCore:
    def test_default_run_returns_supported_symbols(self, screener_service):
        req = TaiwanScreenerRequest()
        res = screener_service.run(req)

        assert res.total >= 5
        assert len(res.items) >= 5
        symbols = [item.symbol for item in res.items]
        # Core symbols should be present
        assert "2330.TWSE" in symbols
        assert "0050.TWSE" in symbols
        assert "8069.TPEX" in symbols

    def test_warrants_and_unsupported_excluded(self, screener_service):
        master = get_security_master()
        req = TaiwanScreenerRequest(exchange="ALL", instrument="ALL")
        res = screener_service.run(req)

        for item in res.items:
            assert item.instrument_type in {"stock", "etf"}
            inst = master.get_instrument(item.symbol)
            assert inst is not None
            assert inst.is_supported is True
            itype = inst.instrument_type.value if hasattr(inst.instrument_type, "value") else inst.instrument_type
            assert itype in {"stock", "etf"}

    def test_exchange_filter(self, screener_service):
        # TWSE only
        req_twse = TaiwanScreenerRequest(exchange="TWSE")
        res_twse = screener_service.run(req_twse)
        for item in res_twse.items:
            assert item.exchange == "TWSE"
            assert item.symbol.endswith(".TWSE")

        # TPEX only
        req_tpex = TaiwanScreenerRequest(exchange="TPEX")
        res_tpex = screener_service.run(req_tpex)
        for item in res_tpex.items:
            assert item.exchange == "TPEX"
            assert item.symbol.endswith(".TPEX")

    def test_instrument_filter(self, screener_service):
        # Stock only
        req_stock = TaiwanScreenerRequest(instrument="stock")
        res_stock = screener_service.run(req_stock)
        for item in res_stock.items:
            assert item.instrument_type == "stock"

        # ETF only
        req_etf = TaiwanScreenerRequest(instrument="etf")
        res_etf = screener_service.run(req_etf)
        for item in res_etf.items:
            assert item.instrument_type == "etf"

    def test_price_range_filter(self, screener_service):
        req = TaiwanScreenerRequest(price_min=50.0, price_max=200.0)
        res = screener_service.run(req)

        for item in res.items:
            assert 50.0 <= item.close <= 200.0

    def test_volume_shares_filter(self, screener_service):
        # Filter for volume >= 50,000 shares
        req = TaiwanScreenerRequest(volume_min=50000.0)
        res = screener_service.run(req)

        for item in res.items:
            assert item.volume >= 50000.0

    def test_indicators_computed_and_filterable(self, screener_service):
        req = TaiwanScreenerRequest()
        res = screener_service.run(req)

        # Confirm indicators are not null
        tsmc = next(item for item in res.items if item.symbol == "2330.TWSE")
        assert tsmc.ma5 is not None
        assert tsmc.ma10 is not None
        assert tsmc.ma20 is not None
        assert tsmc.rsi_14 is not None
        assert tsmc.momentum_5d is not None
        assert tsmc.vol_ratio_5d is not None
        # change_pct is decimal (0.05 = 5%)
        assert abs(tsmc.change_pct) < 0.5

    def test_five_day_institutional_flow_requires_complete_symbol_coverage(self):
        required_dates = [
            date(2026, 9, 29), date(2026, 9, 30), date(2026, 10, 1),
            date(2026, 10, 2), date(2026, 10, 5),
        ]
        rows = []
        for symbol in ("A.TWSE", "B.TWSE", "C.TWSE", "D.TWSE", "E.TWSE"):
            symbol_dates = required_dates if symbol != "B.TWSE" else required_dates[:-1]
            for day in symbol_dates:
                rows.append({
                    "symbol": symbol,
                    "date": day,
                    "foreign_net": 10,
                    "investment_trust_net": 20,
                    "dealer_net": 30,
                    "status": (
                        "unavailable" if symbol == "C.TWSE" and day == required_dates[2]
                        else "official" if symbol == "A.TWSE" and day == required_dates[0]
                        else "available"
                    ),
                })
        history = pl.DataFrame(rows)
        latest = history.filter(pl.col("date") == required_dates[-1]).with_columns(
            pl.lit("available").alias("status")
        )

        service = TaiwanScreenerService(
            security_master=SimpleNamespace(),
            daily_store=SimpleNamespace(available_dates=lambda: required_dates),
            institutional_store=SimpleNamespace(
                read_latest_per_symbol=lambda symbols: latest.filter(pl.col("symbol").is_in(symbols)),
                read_range=lambda symbols, start, end: history.filter(
                    pl.col("symbol").is_in(symbols)
                    & (pl.col("date") >= start)
                    & (pl.col("date") <= end)
                ),
            ),
            margin_store=SimpleNamespace(read_latest_per_symbol=lambda symbols: pl.DataFrame()),
        )
        base = pl.DataFrame({
            "symbol": ["A.TWSE", "B.TWSE", "C.TWSE", "D.TWSE", "E.TWSE"],
            "date": [required_dates[-1]] * 5,
            "volume": [1000.0, 1000.0, 1000.0, None, 0.0],
        })

        joined, _inst_date, _margin_date, _degraded = service._join_institutional_margin(
            base, base["symbol"].to_list(), five_day_flow=True
        )
        result = {row["symbol"]: row for row in joined.iter_rows(named=True)}

        assert result["A.TWSE"]["foreign_net_5d"] == 50.0
        assert result["A.TWSE"]["investment_trust_net_5d"] == 100.0
        assert result["A.TWSE"]["dealer_net_5d"] == 150.0
        assert result["A.TWSE"]["institutional_flow_ratio_5d"] == 0.3
        for symbol in ("B.TWSE", "C.TWSE"):
            assert result[symbol]["foreign_net_5d"] is None
            assert result[symbol]["investment_trust_net_5d"] is None
            assert result[symbol]["dealer_net_5d"] is None
            assert result[symbol]["institutional_flow_ratio_5d"] is None
        for symbol in ("D.TWSE", "E.TWSE"):
            assert result[symbol]["foreign_net_5d"] == 50.0
            assert result[symbol]["institutional_flow_ratio_5d"] is None

    def test_above_ma5_filter(self, screener_service):
        req = TaiwanScreenerRequest(above_ma5=True)
        res = screener_service.run(req)
        for item in res.items:
            assert item.close > item.ma5

    def test_price_limits_and_no_limit_handling(self, screener_service):
        req = TaiwanScreenerRequest()
        res = screener_service.run(req)

        # 2330.TWSE -> ±10%
        tsmc = next(item for item in res.items if item.symbol == "2330.TWSE")
        assert tsmc.price_limit_pct == 0.10
        assert tsmc.is_no_limit is False
        assert tsmc.limit_up is not None
        assert tsmc.distance_to_upper_limit is not None

        # 00631L.TWSE -> ±20%
        leveraged = next(item for item in res.items if item.symbol == "00631L.TWSE")
        assert leveraged.price_limit_pct == 0.20
        assert leveraged.is_no_limit is False

        # 00646.TWSE -> NO_LIMIT
        foreign = next(item for item in res.items if item.symbol == "00646.TWSE")
        assert foreign.is_no_limit is True
        assert foreign.price_limit_pct is None
        assert foreign.limit_up is None
        assert foreign.distance_to_upper_limit is None

    def test_price_limits_use_previous_close(self, screener_service):
        """Limits derive from the previous close; a stock closing at limit-up is 'near' it."""
        df = pl.DataFrame({"symbol": ["2330.TWSE", "8069.TPEX"], "close": [110.0, 100.0],
                           "prev_close": [100.0, None]})
        out = screener_service._enrich_price_limits(df)
        row = out.row(0, named=True)
        assert row["limit_up"] == 110.0
        assert row["distance_to_upper_limit"] == 0.0
        # No previous close: limits stay null instead of being derived from today's close.
        assert out.row(1, named=True)["limit_up"] is None

    def test_no_limit_not_affected_by_near_limit_filter(self, screener_service):
        """Foreign ETFs with NO_LIMIT must not be matched by near_upper_limit."""
        req = TaiwanScreenerRequest(near_upper_limit=True)
        res = screener_service.run(req)
        symbols = [item.symbol for item in res.items]
        assert "00646.TWSE" not in symbols

    def test_unconfirmed_market_profile_does_not_fallback_to_10pct(self, screener_service, monkeypatch):
        """When MarketProfileBridge raises ValueError for unconfirmed profile, limit fields must be None (never 10%)."""
        from app.taiwan.universe.models import MarketProfileBridge

        orig_get_price_limit_pct = MarketProfileBridge.get_price_limit_pct

        def _mock_get_price_limit_pct(inst):
            if inst.symbol == "2330.TWSE":
                raise ValueError("Refusing to apply regulatory market rules to unconfirmed ETF")
            return orig_get_price_limit_pct(inst)

        monkeypatch.setattr(MarketProfileBridge, "get_price_limit_pct", _mock_get_price_limit_pct)

        # Run screener without filter
        req = TaiwanScreenerRequest()
        res = screener_service.run(req)
        item_2330 = next(i for i in res.items if i.symbol == "2330.TWSE")

        # Must be None, NEVER 0.10 or manual math
        assert item_2330.price_limit_pct is None
        assert item_2330.limit_up is None
        assert item_2330.limit_down is None
        assert item_2330.distance_to_upper_limit is None
        assert item_2330.distance_to_lower_limit is None

        # Near limit filter must NOT match this row
        req_limit = TaiwanScreenerRequest(near_upper_limit=True)
        res_limit = screener_service.run(req_limit)
        limit_symbols = [i.symbol for i in res_limit.items]
        assert "2330.TWSE" not in limit_symbols

    def test_deterministic_sort_with_tie_breaker(self, screener_service):
        # Sort by volume desc
        req = TaiwanScreenerRequest(sort_by="volume", sort_order="desc")
        res1 = screener_service.run(req)
        res2 = screener_service.run(req)

        assert [i.symbol for i in res1.items] == [i.symbol for i in res2.items]

        # Verify descending order
        vols = [i.volume for i in res1.items]
        assert vols == sorted(vols, reverse=True)

    def test_pagination_after_filtering(self, screener_service):
        req_p1 = TaiwanScreenerRequest(page=1, page_size=2)
        res_p1 = screener_service.run(req_p1)
        assert len(res_p1.items) == 2
        assert res_p1.total >= 5

        req_p2 = TaiwanScreenerRequest(page=2, page_size=2)
        res_p2 = screener_service.run(req_p2)
        assert len(res_p2.items) == 2

        # P1 and P2 symbols must not overlap
        p1_syms = {i.symbol for i in res_p1.items}
        p2_syms = {i.symbol for i in res_p2.items}
        assert p1_syms.isdisjoint(p2_syms)

    def test_zero_provider_http_calls_during_run(self, monkeypatch, screener_service):
        """Running the screener MUST NOT make any provider or HTTP calls."""
        def _forbidden_urlopen(*args, **kwargs):
            pytest.fail("Network call forbidden during screener execution!")

        monkeypatch.setattr("urllib.request.urlopen", _forbidden_urlopen)

        req = TaiwanScreenerRequest()
        res = screener_service.run(req)
        assert res.total > 0

    def test_api_route_integration(self, tmp_store, monkeypatch):
        """Test POST /api/taiwan/screener/run via FastAPI TestClient."""
        # Monkeypatch TaiwanDailyStore inside the service to use tmp_store
        from app.taiwan import screener
        monkeypatch.setattr(screener, "TaiwanDailyStore", lambda *args, **kwargs: tmp_store)

        client = TestClient(app, client=("127.0.0.1", 50000))
        payload = {
            "exchange": "ALL",
            "instrument": "ALL",
            "price_min": 10.0,
            "page": 1,
            "page_size": 10,
            "sort_by": "close",
            "sort_order": "desc",
        }
        resp = client.post("/api/taiwan/screener/run", json=payload)
        assert resp.status_code == 200
        data = resp.json()
        assert "items" in data
        assert "total" in data
        assert "data_dates" in data
        assert data["total"] >= 5
        assert len(data["items"]) >= 5

    def test_mixed_numeric_string_and_null_snapshot_is_unavailable_not_500(self):
        """Provider/cache type drift must become null fields, never a Polars 500."""
        class _Master:
            def to_dataframe(self, supported_only=True):
                del supported_only
                return pl.DataFrame({
                    "symbol": ["2330.TWSE", "9999.TWSE"],
                    "name": ["台積電", "測試標的"],
                    "exchange": ["TWSE", "TWSE"],
                    "instrument_type": ["stock", "stock"],
                    "industry": [None, None],
                    "listing_status": ["active", "active"],
                })

            def get_instrument(self, symbol):
                del symbol
                return None

        class _Daily:
            def read_latest_per_symbol(self, symbols):
                del symbols
                return pl.DataFrame({
                    "symbol": ["2330.TWSE", "9999.TWSE"],
                    "date": ["2026-09-10", "2026-09-10"],
                    "open": ["99", None],
                    "high": ["101", "bad"],
                    "low": ["98", None],
                    "close": ["100", "bad"],
                    "volume": ["1000", None],
                    "amount": [None, "bad"],
                })

            def available_dates(self):
                return [date(2026, 9, 10)]

        class _EmptyStore:
            def read_latest_per_symbol(self, symbols):
                del symbols
                return pl.DataFrame()

        service = TaiwanScreenerService(
            security_master=_Master(),
            daily_store=_Daily(),
            institutional_store=_EmptyStore(),
            margin_store=_EmptyStore(),
        )

        response = service.run(TaiwanScreenerRequest(page_size=10))

        by_symbol = {item.symbol: item for item in response.items}
        assert by_symbol["2330.TWSE"].close == 100.0
        assert by_symbol["9999.TWSE"].close is None
        assert by_symbol["9999.TWSE"].volume is None

    def test_empty_universe_returns_typed_empty_response(self):
        class _Master:
            def to_dataframe(self, supported_only=True):
                del supported_only
                return pl.DataFrame(schema={
                    "symbol": pl.String, "name": pl.String, "exchange": pl.String,
                    "instrument_type": pl.String, "industry": pl.String,
                    "listing_status": pl.String,
                })

        service = TaiwanScreenerService(security_master=_Master())
        response = service.run(TaiwanScreenerRequest())

        assert response.items == []
        assert response.total == 0
        assert response.data_dates.daily_as_of is None


def test_ex_day_change_uses_reference_price_and_unverified_event_is_unavailable():
    day = date(2026, 8, 3)
    events = [
        SimpleNamespace(symbol="A.TWSE", effective_date=day, source="TWT49U", status="verified", reference_price=100.0, raw_fields='{"除權息參考價": "90.0"}'),
        SimpleNamespace(symbol="B.TWSE", effective_date=day, status="data_insufficient", reference_price=None),
    ]
    svc = TaiwanScreenerService.__new__(TaiwanScreenerService)
    svc.action_store = SimpleNamespace(events_for_price_reference=lambda day: tuple(events))
    latest = pl.DataFrame({
        "symbol": ["A.TWSE", "B.TWSE", "C.TWSE"], "_max_d": [day] * 3,
        "close": [90.0, 90.0, 90.0], "prev_close": [100.0] * 3, "change_pct": [-0.10] * 3,
    })
    out = svc._apply_ex_day_reference(latest, day).sort("symbol")
    assert out["change_pct"].to_list() == [0.0, None, -0.10]
    assert out["prev_close"].to_list() == [90.0, None, 100.0]


def test_five_day_institutional_window_follows_quote_sessions():
    sessions = [date(2026, 9, 30), date(2026, 10, 1), date(2026, 10, 2), date(2026, 10, 5), date(2026, 10, 6)]
    # Institutional rows exist only up to 10-05: the latest quote session has none yet.
    history = pl.DataFrame([
        {"symbol": "A.TWSE", "date": d, "foreign_net": 1, "investment_trust_net": 1,
         "dealer_net": 1, "status": "available"}
        for d in [date(2026, 9, 29), *sessions[:-1]]
    ])
    service = TaiwanScreenerService(
        security_master=SimpleNamespace(),
        daily_store=SimpleNamespace(available_dates=lambda: sessions),
        institutional_store=SimpleNamespace(
            read_latest_per_symbol=lambda symbols: history.filter(pl.col("date") == sessions[-2]),
            read_range=lambda symbols, start, end: history.filter(
                (pl.col("date") >= start) & (pl.col("date") <= end)),
        ),
        margin_store=SimpleNamespace(read_latest_per_symbol=lambda symbols: pl.DataFrame()),
    )
    base = pl.DataFrame({"symbol": ["A.TWSE"], "date": [sessions[-1]], "volume": [1000.0]})
    joined, *_ = service._join_institutional_margin(base, ["A.TWSE"], five_day_flow=True)
    assert joined["foreign_net_5d"].to_list() == [None]


def test_vol_ratio_5d_excludes_today_from_the_baseline(screener_service, tmp_store):
    hist = tmp_store.read_range(["2330.TWSE"], date(2026, 7, 1), date(2026, 12, 31)).sort("date")
    volumes = hist["volume"].to_list()
    expected = volumes[-1] / (sum(volumes[-6:-1]) / 5)
    indicators, status = screener_service._compute_batch_indicators(["2330.TWSE"])
    assert status == "unavailable"  # no verified corporate-action coverage in this store
    row = indicators.row(0, named=True)
    assert row["vol_ratio_5d"] == pytest.approx(expected)
