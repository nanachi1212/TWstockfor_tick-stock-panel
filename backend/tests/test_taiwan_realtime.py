"""Offline Unit Tests for Taiwan Realtime Data Layer (Phase 5A).

Tests all components strictly offline with simulated fixtures:
  - Canonical/MIS/Yahoo symbol conversions
  - Deterministic volume normalization (lots * 1000 -> shares)
  - Five-tier depth parsing
  - Market operating schedule & timezone handling
  - Multi-tier fallback chain (Primary -> Secondary -> Snapshot -> Daily)
  - Non-silent fallback enforcement
  - Freshness / stale threshold validation
  - In-memory cache & batch querying
"""
from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace

import pytest

from app.taiwan.enrichment.models import SourceMeta
from app.taiwan.realtime import mis_provider as mis_provider_module
from app.taiwan.realtime.calendar import (
    TAIPEI_TZ,
    get_market_status,
)
from app.taiwan.realtime.mis_provider import (
    TwseMisRealtimeProvider,
    _parse_depth_tier,
    to_mis_channel,
)
from app.taiwan.realtime.models import (
    MarketStatus,
    RealtimeStatus,
    TaiwanRealtimeQuote,
)
from app.taiwan.realtime.service import TaiwanRealtimeService
from app.taiwan.realtime.yahoo_provider import (
    YahooRealtimeProvider,
    to_yahoo_ticker,
)

#: A frozen Taiwan trading session (Friday 2026-08-28, 11:00, market OPEN).
#: Tests that exercise session-date validation drive both the provider clock and
#: the mock payload from this one value, so the result never depends on the day
#: the suite happens to run.
_FROZEN_SESSION = datetime(2026, 8, 28, 11, 0, 0, tzinfo=TAIPEI_TZ)


# ── 1. Symbol & Channel Conversion Tests ─────────────────────────


class TestRealtimeSymbolConversions:
    def test_to_mis_channel(self):
        assert to_mis_channel("2330.TWSE") == "tse_2330.tw"
        assert to_mis_channel("0050.TWSE") == "tse_0050.tw"
        assert to_mis_channel("8069.TPEX") == "otc_8069.tw"
        assert to_mis_channel("00720B.TPEX") == "otc_00720B.tw"

    def test_to_yahoo_ticker(self):
        assert to_yahoo_ticker("2330.TWSE") == "2330.TW"
        assert to_yahoo_ticker("0050.TWSE") == "0050.TW"
        assert to_yahoo_ticker("8069.TPEX") == "8069.TWO"
        assert to_yahoo_ticker("00720B.TPEX") == "00720B.TWO"


# ── 2. Market Calendar & Operating Status Tests ──────────────────


class TestTaiwanMarketCalendar:
    def test_weekend_is_non_trading_day(self):
        # Saturday
        sat = datetime(2026, 8, 29, 10, 0, tzinfo=TAIPEI_TZ)
        assert get_market_status(sat) == MarketStatus.NON_TRADING_DAY
        # Sunday
        sun = datetime(2026, 8, 30, 10, 0, tzinfo=TAIPEI_TZ)
        assert get_market_status(sun) == MarketStatus.NON_TRADING_DAY

    def test_statutory_holiday(self):
        holiday = date(2026, 10, 10)
        dt = datetime(2026, 10, 10, 10, 0, tzinfo=TAIPEI_TZ)
        assert get_market_status(dt, holidays={holiday}) == MarketStatus.NON_TRADING_DAY

    def test_extraordinary_typhoon_closure(self):
        """Extraordinary closure (e.g. Typhoon day) must yield NON_TRADING_DAY, never falsely OPEN."""
        from app.taiwan.realtime.calendar import TaiwanTradingCalendar
        typhoon_day = date(2026, 7, 24)
        cal = TaiwanTradingCalendar(known_holidays={typhoon_day})
        dt = datetime(2026, 7, 24, 10, 30, tzinfo=TAIPEI_TZ)
        assert cal.get_market_status(dt) == MarketStatus.NON_TRADING_DAY

    def test_unverified_trading_day_safety(self):
        """When strict verification is requested and date is not confirmed, return SCHEDULED_OPEN_UNVERIFIED."""
        from app.taiwan.realtime.calendar import TaiwanTradingCalendar
        cal = TaiwanTradingCalendar()  # Empty calendar (no verified dates)
        # Wednesday regular hours
        dt = datetime(2026, 8, 26, 10, 0, tzinfo=TAIPEI_TZ)
        assert cal.get_market_status(dt, require_verified_trading_day=True) == MarketStatus.SCHEDULED_OPEN_UNVERIFIED

    def test_verified_trading_day_returns_open(self):
        """When date is confirmed in known_trading_days, return OPEN during session."""
        from app.taiwan.realtime.calendar import TaiwanTradingCalendar
        trading_day = date(2026, 8, 26)
        cal = TaiwanTradingCalendar(known_trading_days={trading_day})
        dt = datetime(2026, 8, 26, 10, 0, tzinfo=TAIPEI_TZ)
        assert cal.get_market_status(dt, require_verified_trading_day=True) == MarketStatus.OPEN

    def test_trading_day_sessions(self):
        # Wednesday (weekday)
        base = datetime(2026, 8, 26, 0, 0, tzinfo=TAIPEI_TZ)
        # 07:00 -> CLOSED
        assert get_market_status(base.replace(hour=7, minute=0)) == MarketStatus.CLOSED
        # 08:45 -> PRE_OPEN
        assert get_market_status(base.replace(hour=8, minute=45)) == MarketStatus.PRE_OPEN
        # 09:30 -> OPEN
        assert get_market_status(base.replace(hour=9, minute=30)) == MarketStatus.OPEN
        # 13:20 -> OPEN
        assert get_market_status(base.replace(hour=13, minute=20)) == MarketStatus.OPEN
        # 13:45 -> POST_CLOSE
        assert get_market_status(base.replace(hour=13, minute=45)) == MarketStatus.POST_CLOSE
        # 15:00 -> CLOSED
        assert get_market_status(base.replace(hour=15, minute=0)) == MarketStatus.CLOSED



# ── 3. MIS Provider Parsing & Volume Normalization Tests ─────────


class TestTwseMisProviderParsing:
    def test_volume_and_depth_unit_normalization(self):
        """Lots from MIS must be deterministically multiplied by 1,000 to shares."""
        mock_mis_json = {
            "msgArray": [
                {
                    "c": "2330",
                    "n": "台積電",
                    "ch": "tse_2330.tw",
                    "z": "2420.0000",
                    "y": "2410.0000",
                    "o": "2440.0000",
                    "h": "2445.0000",
                    "l": "2410.0000",
                    "v": "13498",  # 13,498 LOTS (張)
                    "t": "13:30:00",
                    "d": "20260828",
                    "b": "2420.0000_2415.0000_",
                    "g": "50_100_",  # 50 and 100 LOTS
                    "a": "2425.0000_2430.0000_",
                    "f": "20_80_",   # 20 and 80 LOTS
                }
            ]
        }
        provider = TwseMisRealtimeProvider()
        quotes = provider.fetch_quotes(["2330.TWSE"], mock_response_json=mock_mis_json)
        assert "2330.TWSE" in quotes
        q = quotes["2330.TWSE"]

        assert q.last_price == 2420.0
        assert q.prev_close == 2410.0
        assert q.change == 10.0
        assert round(q.change_pct, 4) == round((10.0 / 2410.0) * 100, 4)

        # Cumulative volume must be 13,498,000 shares
        assert q.volume == 13498 * 1000

        # Depth volumes must be in shares
        assert q.bid_price == 2420.0
        assert q.bid_volume == 50 * 1000
        assert q.bids == [(2420.0, 50000), (2415.0, 100000)]

        assert q.ask_price == 2425.0
        assert q.ask_volume == 20 * 1000
        assert q.asks == [(2425.0, 20000), (2430.0, 80000)]

        assert q.quote_time == datetime(2026, 8, 28, 13, 30, 0, tzinfo=TAIPEI_TZ)
        assert q.source_meta.source == "twse:mis"

    @pytest.mark.parametrize("overrides,expected", [
        ({}, 222.5),
        ({"z": "222.0000"}, 222.0),  # A match in this snapshot wins.
        ({"trade": None}, None),
        ({"v": "0"}, None),
        ({"trade": {"t": "13:30:00", "v": 1, "z": "222.5000"}}, None),  # Later than the snapshot.
        ({"trade": {"t": "10:46:24", "v": 1, "z": "248.0000"}}, None),  # Outside today's range.
        ({"trade": {"t": "10:46:24", "v": 1, "z": "-"}}, None),
    ])
    def test_price_between_matches_comes_from_the_latest_trade(self, overrides, expected):
        """2026-12-23 10:46: MIS sent z='-' for 85 of 90 listed names while they were trading."""
        item = {
            "c": "2317", "ch": "2317.tw", "n": "鴻海", "z": "-", "y": "225.5000", "o": "224.5000",
            "h": "225.5000", "l": "220.0000", "v": "9164", "d": "20261223", "t": "10:46:35",
            "b": "222.0000_221.5000_", "g": "114_91_", "a": "222.5000_223.0000_", "f": "217_362_",
            "trade": {"t": "10:46:24", "v": 1, "z": "222.5000", "ft": 20}, **overrides,
        }
        quote = TwseMisRealtimeProvider().fetch_quotes(
            ["2317.TWSE"], mock_response_json={"msgArray": [item]})["2317.TWSE"]
        assert quote.last_price == expected
        assert quote.change == (None if expected is None else round(expected - 225.5, 4))
        assert ("last_price" in quote.source_meta.available_fields) is (expected is not None)

    def test_depth_tier_parser_empty(self):
        assert _parse_depth_tier(None, None) == []
        assert _parse_depth_tier("", "") == []

    def test_mis_is_best_effort_and_observed_latency(self):
        """MIS must be labeled best_effort with no contractual SLA, and observed latency recorded."""
        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "d": "20260828", "t": "13:30:00"}
            ]
        }
        provider = TwseMisRealtimeProvider()
        quotes = provider.fetch_quotes(["2330.TWSE"], mock_response_json=mock_mis)
        meta = quotes["2330.TWSE"].source_meta
        assert meta.is_best_effort is True
        assert meta.documented_sla is False
        assert meta.source_type == "first_party_web_endpoint"
        assert meta.freshness_class == "best_effort_near_realtime"
        assert meta.observed_latency_ms is not None

    def test_quote_timestamp_missing_fails_safely(self):
        """When MIS d/t is missing, do NOT substitute datetime.now(); mark stale safely."""
        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0"}  # No d or t!
            ]
        }
        provider = TwseMisRealtimeProvider()
        quotes = provider.fetch_quotes(["2330.TWSE"], mock_response_json=mock_mis)
        q = quotes["2330.TWSE"]
        assert q.quote_time is None
        assert q.source_meta.is_stale is True
        assert q.source_meta.status == RealtimeStatus.STALE.value
        assert "refused to fake with local time" in q.source_meta.fallback_reason

    def test_quote_timestamp_malformed_fails_safely(self):
        """When MIS time is corrupted/malformed, refuse to guess; mark stale."""
        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "d": "bad_date", "t": "bad_time"}
            ]
        }
        provider = TwseMisRealtimeProvider()
        quotes = provider.fetch_quotes(["2330.TWSE"], mock_response_json=mock_mis)
        q = quotes["2330.TWSE"]
        assert q.quote_time is None
        assert q.source_meta.is_stale is True
        assert q.source_meta.status == RealtimeStatus.STALE.value



# ── 4. Multi-Tier Fallback Chain Tests ───────────────────────────


class TestRealtimeFallbackChain:
    def test_primary_mis_success(self, monkeypatch):
        """Primary provider succeeds -> source='twse:mis'.

        The provider flags a quote stale when its trade date differs from the
        *current* session date while the market is open, so both the clock and
        the mock payload are driven from one frozen session timestamp. Reading
        the wall clock here made the test pass or fail depending on the day it
        ran and whether the market happened to be open.
        """
        frozen = _FROZEN_SESSION
        monkeypatch.setattr(mis_provider_module, "taipei_now", lambda: frozen)

        mock_mis = {
            "msgArray": [
                {
                    "c": "0050",
                    "n": "元大台灣50",
                    "ch": "tse_0050.tw",
                    "z": "106.95",
                    "y": "106.05",
                    "v": "5000",
                    "d": frozen.strftime("%Y%m%d"),
                    "t": frozen.strftime("%H:%M:%S"),
                }
            ]
        }
        mis = TwseMisRealtimeProvider()
        orig_fetch = mis.fetch_quotes
        mis.fetch_quotes = lambda syms: orig_fetch(syms, mock_response_json=mock_mis)
        svc = TaiwanRealtimeService(mis_provider=mis)

        quotes = svc.get_quotes(["0050.TWSE"])
        assert "0050.TWSE" in quotes
        q = quotes["0050.TWSE"]
        assert q.last_price == 106.95
        assert q.volume == 5000000
        assert q.source_meta.source == "twse:mis"
        assert q.source_meta.fallback_reason is None

    def test_secondary_yahoo_fallback(self):
        """Primary fails -> Secondary Yahoo succeeds with non-silent fallback metadata."""
        mis = TwseMisRealtimeProvider()
        mis.fetch_quotes = lambda syms: {}  # primary fails

        yahoo = YahooRealtimeProvider()
        orig_single = yahoo.fetch_single_quote
        mock_yahoo = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 160.5,
                            "chartPreviousClose": 159.0,
                            "regularMarketVolume": 5122000,
                            "regularMarketTime": 1756359000,
                            "shortName": "E-INK",
                        }
                    }
                ]
            }
        }
        yahoo.fetch_single_quote = lambda sym, mock_response_json=None: orig_single(
            sym, mock_response_json=mock_yahoo
        )

        svc = TaiwanRealtimeService(mis_provider=mis, yahoo_provider=yahoo)
        quotes = svc.get_quotes(["8069.TPEX"])
        assert "8069.TPEX" in quotes
        q = quotes["8069.TPEX"]
        assert q.last_price == 160.5
        assert q.source_meta.source == "yahoo:chart"
        assert q.source_meta.status == RealtimeStatus.FALLBACK.value
        assert "Primary MIS unavailable" in q.source_meta.fallback_reason


    def test_daily_kline_last_resort_fallback(self):
        """All realtime providers fail -> fallback to latest daily with is_stale=True."""
        mis = TwseMisRealtimeProvider()
        mis.fetch_quotes = lambda syms: {}
        yahoo = YahooRealtimeProvider()
        yahoo.fetch_quotes = lambda syms: {}

        mock_daily_store = {
            "2330.TWSE": {
                "close": 2420.0,
                "prev_close": 2410.0,
                "open": 2440.0,
                "high": 2445.0,
                "low": 2410.0,
                "change": 10.0,
                "change_pct": 0.41,
                "volume": 13498000,
                "date": date(2026, 8, 28),
            }
        }

        svc = TaiwanRealtimeService(mis_provider=mis, yahoo_provider=yahoo)
        quotes = svc.get_quotes(
            ["2330.TWSE"],
            daily_kline_fallback_fn=lambda s: mock_daily_store.get(s),
        )
        assert "2330.TWSE" in quotes
        q = quotes["2330.TWSE"]
        assert q.last_price == 2420.0
        assert q.source_meta.source == "daily_kline"
        assert q.source_meta.status == RealtimeStatus.DAILY_FALLBACK.value
        assert q.source_meta.is_stale is True
        assert "fell back to latest Daily K" in q.source_meta.fallback_reason


# ── 5. In-Memory Caching & Batch Querying Tests ───────────────────


class TestRealtimeCachingAndBatch:
    def test_cache_hits_and_force_refresh(self):
        """Verify cache returns identical instance within TTL without hitting provider."""
        mock_mis = {
            "msgArray": [
                {
                    "c": "2330",
                    "n": "台積電",
                    "ch": "tse_2330.tw",
                    "z": "2420.0",
                    "y": "2410.0",
                    "v": "1000",
                    "d": "20260828",
                    "t": "13:30:00",
                }
            ]
        }
        mis = TwseMisRealtimeProvider()
        orig_fetch = mis.fetch_quotes
        mis.fetch_quotes = lambda syms: orig_fetch(syms, mock_response_json=mock_mis)

        svc = TaiwanRealtimeService(cache_ttl_seconds=5.0, mis_provider=mis)

        # 1. First fetch -> Cache miss
        q1 = svc.get_quotes(["2330.TWSE"]).get("2330.TWSE")
        assert q1 is not None
        assert svc.cache_misses == 1
        assert svc.cache_hits == 0
        assert svc.provider_requests == 1

        # 2. Second fetch within TTL -> Cache hit
        q2 = svc.get_quotes(["2330.TWSE"]).get("2330.TWSE")
        assert q2 is not None
        assert svc.cache_hits == 1
        assert svc.provider_requests == 1

        # 3. Force refresh -> Bypasses cache
        q3 = svc.get_quotes(["2330.TWSE"], force_refresh=True).get("2330.TWSE")
        assert q3 is not None
        assert svc.cache_misses == 2
        assert svc.provider_requests == 2

    def test_mixed_batch_does_not_renew_cached_quote(self, monkeypatch):
        from types import SimpleNamespace
        from unittest.mock import Mock

        from app.taiwan.realtime import service

        first, second = "2330.TWSE", "2317.TWSE"
        prices = {first: 100.0, second: 50.0}
        clock = 0
        monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: clock))
        monkeypatch.setattr(service, "taipei_now", lambda: _FROZEN_SESSION)
        calendar = Mock(known_holidays=set())
        calendar.get_market_status.return_value = MarketStatus.OPEN
        provider = Mock()
        calls = []

        def fetch(symbols):
            calls.append([s.canonical for s in symbols])
            return {
                s.canonical: Mock(last_price=prices[s.canonical], quote_time=_FROZEN_SESSION,
                                  trade_date=_FROZEN_SESSION.date(), source_meta=Mock(source="mis", is_stale=False))
                for s in symbols
            }

        provider.fetch_quotes.side_effect = fetch
        svc = TaiwanRealtimeService(cache_ttl_seconds=3, mis_provider=provider, trading_calendar=calendar)
        assert svc.get_quotes([first])[first].last_price == 100
        prices[first] = 105
        clock = 2
        mixed = svc.get_quotes([first, second])
        assert (mixed[first].last_price, mixed[second].last_price) == (100, 50)
        clock = 4
        assert svc.get_quotes([first, second])[first].last_price == 105
        assert calls == [[first], [second], [first]]

    def test_slow_provider_uses_delivery_time_for_freshness_and_ttl(self, monkeypatch):
        from datetime import timedelta
        from types import SimpleNamespace
        from unittest.mock import Mock

        from app.taiwan.realtime import service

        elapsed = 0
        def now():
            return _FROZEN_SESSION + timedelta(seconds=elapsed)

        monkeypatch.setattr(service, "time", SimpleNamespace(monotonic=lambda: elapsed))
        monkeypatch.setattr(service, "taipei_now", now)
        monkeypatch.setattr(mis_provider_module, "taipei_now", now)
        calendar = Mock(known_holidays=set())
        calendar.get_market_status.return_value = MarketStatus.OPEN
        mis = TwseMisRealtimeProvider()
        provider = Mock()

        def fetch(symbols):
            nonlocal elapsed
            elapsed += 4
            trades = {"2330": "10:59:02", "2317": "10:59:05"}
            rows = [{"c": s.code, "ch": f"tse_{s.code}.tw", "d": "20260828", "t": trades[s.code], "z": "100"}
                    for s in symbols]
            return mis.fetch_quotes(symbols, mock_response_json={"msgArray": rows})

        provider.fetch_quotes.side_effect = fetch
        svc = TaiwanRealtimeService(cache_ttl_seconds=3, mis_provider=provider, trading_calendar=calendar)
        symbols = ["2330.TWSE", "2317.TWSE"]
        first = svc.get_quotes(symbols)
        assert first[symbols[0]].source_meta.is_stale
        assert first[symbols[0]].source_meta.status == "stale"
        assert not first[symbols[0]].source_meta.is_realtime
        assert not first[symbols[1]].source_meta.is_stale
        elapsed += 2
        cached = svc.get_quotes(symbols)
        assert provider.fetch_quotes.call_count == 1
        assert cached[symbols[1]].source_meta.is_stale
        elapsed += 1
        svc.get_quotes(symbols)
        assert provider.fetch_quotes.call_count == 2

    def test_older_answer_never_replaces_a_newer_price_of_the_day(self, monkeypatch):
        """2026-12-23: MIS timeouts and rewound snapshots flipped prices back up to 20 minutes."""
        def quote(source, at, price):
            return TaiwanRealtimeQuote(
                symbol="2330.TWSE", name="台積電", exchange="TWSE", last_price=price, prev_close=2090.0,
                open=None, high=None, low=None, change=None, change_pct=None, volume=None, amount=None,
                quote_time=at, trade_date=at.date(), market_status="open",
                source_meta=SourceMeta(source=source, source_url="", fetched_at=at.isoformat(), trade_date=at.date(),
                                       status="realtime" if source == "twse:mis" else "fallback",
                                       is_realtime=source == "twse:mis"))

        def at(hour, minute, second=0, day=23):
            return datetime(2026, 12, day, hour, minute, second, tzinfo=TAIPEI_TZ)

        clock = [at(10, 46, 40)]
        monkeypatch.setattr("app.taiwan.realtime.service.taipei_now", lambda: clock[0])
        official, delayed = [], []
        svc = TaiwanRealtimeService(
            mis_provider=SimpleNamespace(fetch_quotes=lambda symbols: official.pop(0)),
            yahoo_provider=SimpleNamespace(fetch_quotes=lambda symbols: delayed.pop(0)))
        svc.trading_calendar.add_trading_day(date(2026, 12, 23))

        def ask():
            return svc.get_quotes(["2330.TWSE"], force_refresh=True)["2330.TWSE"]

        official.append({"2330.TWSE": quote("twse:mis", at(10, 46, 35), 2085.0)})
        assert ask().last_price == 2085.0
        # MIS times out: Yahoo cannot be newer yet, so nobody waits for it.
        clock[0] = at(10, 48)
        official.append({})
        assert ask().last_price == 2085.0  # An unwanted Yahoo request would pop an empty list.
        assert svc.provider_requests == 2
        # Later Yahoo is asked, is still older, and the kept price says how old it is.
        clock[0] = at(11, 5)
        official.append({})
        delayed.append({"2330.TWSE": quote("yahoo:chart", at(10, 45), 2070.0)})
        kept = ask()
        assert (kept.last_price, kept.source_meta.source, kept.source_meta.is_stale) == (2085.0, "twse:mis", True)
        # MIS answers from an older snapshot.
        official.append({"2330.TWSE": quote("twse:mis", at(10, 45), 2075.0)})
        assert ask().last_price == 2085.0
        # Anything later wins, whatever its source.
        clock[0] = at(11, 10)
        official.append({})
        delayed.append({"2330.TWSE": quote("yahoo:chart", at(10, 50), 2095.0)})
        assert ask().last_price == 2095.0
        official.append({"2330.TWSE": quote("twse:mis", at(11, 9, 55), 2100.0)})
        assert ask().last_price == 2100.0
        # Yesterday's price never blocks today's answer.
        clock[0] = at(9, 5, day=24)
        svc.trading_calendar.add_trading_day(date(2026, 12, 24))
        official.append({"2330.TWSE": quote("twse:mis", at(13, 30), 2110.0)})
        assert ask().last_price == 2110.0

    def test_configurable_freshness_threshold(self):
        """Verify RealtimeFreshnessPolicy properly distinguishes MIS vs Yahoo thresholds."""
        from app.taiwan.realtime.models import RealtimeFreshnessPolicy

        policy = RealtimeFreshnessPolicy(
            mis_stale_threshold_seconds=10.0,
            yahoo_stale_threshold_seconds=300.0,
        )
        assert policy.get_threshold_for_source("twse:mis") == 10.0
        assert policy.get_threshold_for_source("yahoo:chart") == 300.0
        assert policy.get_threshold_for_source("twse:stock_day_all") == 86400.0

    def test_cache_across_market_status_transition(self):
        """When market transitions from closed to open, old closed session cache must invalidate safely."""
        from unittest.mock import patch

        from app.taiwan.realtime.calendar import MarketStatus

        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "d": "20260828", "t": "13:30:00"}
            ]
        }
        mis = TwseMisRealtimeProvider()
        orig_fetch = mis.fetch_quotes
        mis.fetch_quotes = lambda syms: orig_fetch(syms, mock_response_json=mock_mis)
        svc = TaiwanRealtimeService(cache_ttl_seconds=60.0, mis_provider=mis)

        # 1. First fetch in CLOSED session
        with patch.object(svc.trading_calendar, "get_market_status", return_value=MarketStatus.CLOSED):
            q_closed = svc.get_quotes(["2330.TWSE"]).get("2330.TWSE")
            assert q_closed is not None
            assert svc.cache_misses == 1
            assert svc.cache_hits == 0

            # Second fetch still in CLOSED -> Cache hit!
            svc.get_quotes(["2330.TWSE"])
            assert svc.cache_hits == 1

        # 2. Market transitions to OPEN -> Cache miss must occur (no leakage of closed snapshot)
        with patch.object(svc.trading_calendar, "get_market_status", return_value=MarketStatus.OPEN):
            q_open = svc.get_quotes(["2330.TWSE"]).get("2330.TWSE")
            assert q_open is not None
            # Misses incremented because (2330.TWSE, 'open') was not in cache
            assert svc.cache_misses == 2

    def test_partial_mis_batch_response_single_symbol_fallback(self):
        """When MIS returns 2330 but misses 8069, 8069 must seamlessly fallback to Yahoo without dropping 2330."""
        # MIS only returns 2330!
        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "v": "1000", "d": "20260828", "t": "13:30:00"}
            ]
        }
        mis = TwseMisRealtimeProvider()
        orig_mis_fetch = mis.fetch_quotes
        mis.fetch_quotes = lambda syms: orig_mis_fetch(syms, mock_response_json=mock_mis)

        # Yahoo handles 8069!
        mock_yahoo_8069 = {
            "chart": {
                "result": [
                    {
                        "meta": {
                            "regularMarketPrice": 160.5,
                            "chartPreviousClose": 159.0,
                            "regularMarketVolume": 5122000,
                            "regularMarketTime": 1756359000,
                            "shortName": "E-INK",
                        }
                    }
                ]
            }
        }
        yahoo = YahooRealtimeProvider()
        orig_single = yahoo.fetch_single_quote
        yahoo.fetch_single_quote = lambda sym, mock_response_json=None: orig_single(
            sym, mock_response_json=mock_yahoo_8069
        )

        svc = TaiwanRealtimeService(mis_provider=mis, yahoo_provider=yahoo)
        results = svc.get_quotes(["2330.TWSE", "8069.TPEX"])

        assert len(results) == 2
        # 2330 from MIS
        assert results["2330.TWSE"].source_meta.source == "twse:mis"
        assert results["2330.TWSE"].last_price == 2420.0
        # 8069 seamlessly fell back to Yahoo
        assert results["8069.TPEX"].source_meta.source == "yahoo:chart"
        assert results["8069.TPEX"].source_meta.status == RealtimeStatus.FALLBACK.value
        assert results["8069.TPEX"].last_price == 160.5


# ── 6. Phase 5A.2 — Calendar Wiring, Provenance, Timestamp Safety ─


class TestCalendarProductionWiring:
    """Verify TaiwanRealtimeService actually uses TaiwanTradingCalendar with require_verified_trading_day=True."""

    def test_default_service_does_not_claim_verified_open(self):
        """Default service (no known_trading_days) must NOT return OPEN status for unknown weekday."""
        from unittest.mock import patch

        from app.taiwan.realtime.calendar import TaiwanTradingCalendar

        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "d": "20260828", "t": "10:30:00"}
            ]
        }
        mis = TwseMisRealtimeProvider()
        orig_fetch = mis.fetch_quotes
        mis.fetch_quotes = lambda syms: orig_fetch(syms, mock_response_json=mock_mis)

        # Empty calendar — no confirmed trading days
        cal = TaiwanTradingCalendar()
        svc = TaiwanRealtimeService(mis_provider=mis, trading_calendar=cal)

        # Simulate a Wednesday at 10:00
        fake_now = datetime(2026, 8, 26, 10, 0, 0, tzinfo=TAIPEI_TZ)
        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now), \
             patch("app.taiwan.realtime.mis_provider.taipei_now", return_value=fake_now):
            quotes = svc.get_quotes(["2330.TWSE"])

        q = quotes["2330.TWSE"]
        # Because weekday is not confirmed, market_status should be unverified
        assert q.market_status == MarketStatus.SCHEDULED_OPEN_UNVERIFIED.value

    def test_confirmed_trading_day_returns_open(self):
        """When today is confirmed via known_trading_days, market_status should be OPEN."""
        from unittest.mock import patch

        from app.taiwan.realtime.calendar import TaiwanTradingCalendar

        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "d": "20260826", "t": "10:30:00"}
            ]
        }
        mis = TwseMisRealtimeProvider()
        orig_fetch = mis.fetch_quotes
        mis.fetch_quotes = lambda syms: orig_fetch(syms, mock_response_json=mock_mis)

        cal = TaiwanTradingCalendar(known_trading_days={date(2026, 8, 26)})
        svc = TaiwanRealtimeService(mis_provider=mis, trading_calendar=cal)

        fake_now = datetime(2026, 8, 26, 10, 0, 0, tzinfo=TAIPEI_TZ)
        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now), \
             patch("app.taiwan.realtime.mis_provider.taipei_now", return_value=fake_now):
            quotes = svc.get_quotes(["2330.TWSE"])

        q = quotes["2330.TWSE"]
        assert q.market_status == MarketStatus.OPEN.value

    def test_confirmed_holiday_returns_non_trading_day(self):
        """When today is a confirmed holiday, market_status should be NON_TRADING_DAY."""
        from unittest.mock import patch

        from app.taiwan.realtime.calendar import TaiwanTradingCalendar

        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "d": "20261010", "t": "10:00:00"}
            ]
        }
        mis = TwseMisRealtimeProvider()
        orig_fetch = mis.fetch_quotes
        mis.fetch_quotes = lambda syms: orig_fetch(syms, mock_response_json=mock_mis)

        cal = TaiwanTradingCalendar(known_holidays={date(2026, 10, 10)})
        svc = TaiwanRealtimeService(mis_provider=mis, trading_calendar=cal)

        fake_now = datetime(2026, 10, 10, 10, 0, 0, tzinfo=TAIPEI_TZ)
        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now), \
             patch("app.taiwan.realtime.mis_provider.taipei_now", return_value=fake_now):
            svc.get_quotes(["2330.TWSE"])
        # Holiday: no provider data returned since market is closed
        # But actual market status should be non-trading
        assert cal.get_market_status(fake_now) == MarketStatus.NON_TRADING_DAY

    def test_unverified_to_verified_cache_transition(self):
        """Transition from SCHEDULED_OPEN_UNVERIFIED to OPEN causes cache miss."""
        from unittest.mock import patch

        from app.taiwan.realtime.calendar import TaiwanTradingCalendar

        # MIS data has yesterday date so it won't auto-verify today on fetch
        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "d": "20260825", "t": "10:30:00"}
            ]
        }
        mis = TwseMisRealtimeProvider()
        orig_fetch = mis.fetch_quotes
        mis.fetch_quotes = lambda syms: orig_fetch(syms, mock_response_json=mock_mis)

        cal = TaiwanTradingCalendar()
        svc = TaiwanRealtimeService(cache_ttl_seconds=60.0, mis_provider=mis, trading_calendar=cal)

        fake_now = datetime(2026, 8, 26, 10, 0, 0, tzinfo=TAIPEI_TZ)
        # 1. Fetch while unverified
        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now), \
             patch("app.taiwan.realtime.mis_provider.taipei_now", return_value=fake_now):
            svc.get_quotes(["2330.TWSE"]).get("2330.TWSE")
        assert svc.cache_misses == 1

        # 2. Confirm the day
        cal.add_trading_day(date(2026, 8, 26))
        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now), \
             patch("app.taiwan.realtime.mis_provider.taipei_now", return_value=fake_now):
            svc.get_quotes(["2330.TWSE"]).get("2330.TWSE")
        # Cache key changed from (2330.TWSE, scheduled_open_unverified) to (2330.TWSE, open) → miss
        assert svc.cache_misses == 2


class TestTimestampSafety:
    """Verify timestamps are never faked with datetime.now()."""

    def test_daily_fallback_does_not_use_fetch_time(self):
        """Daily fallback must derive quote_time from daily row date at 13:30, not fetch time."""
        from unittest.mock import patch

        mis = TwseMisRealtimeProvider()
        mis.fetch_quotes = lambda syms: {}
        yahoo = YahooRealtimeProvider()
        yahoo.fetch_quotes = lambda syms: {}

        mock_daily_store = {
            "2330.TWSE": {
                "close": 2420.0,
                "prev_close": 2410.0,
                "open": 2440.0,
                "high": 2445.0,
                "low": 2410.0,
                "change": 10.0,
                "change_pct": 0.41,
                "volume": 13498000,
                "date": date(2026, 8, 28),
            }
        }

        fake_now = datetime(2026, 8, 30, 10, 0, 0, tzinfo=TAIPEI_TZ)
        svc = TaiwanRealtimeService(mis_provider=mis, yahoo_provider=yahoo)

        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now):
            quotes = svc.get_quotes(
                ["2330.TWSE"],
                daily_kline_fallback_fn=lambda s: mock_daily_store.get(s),
            )

        q = quotes["2330.TWSE"]
        # quote_time must be 2026-08-28 13:30 Taipei, NOT 2026-08-30 10:00
        assert q.quote_time is not None
        assert q.quote_time.date() == date(2026, 8, 28)
        assert q.quote_time.hour == 13
        assert q.quote_time.minute == 30

    def test_daily_fallback_missing_date_returns_none_quote_time(self):
        """Daily row without a date field must set quote_time=None, never fake."""
        from unittest.mock import patch

        mis = TwseMisRealtimeProvider()
        mis.fetch_quotes = lambda syms: {}
        yahoo = YahooRealtimeProvider()
        yahoo.fetch_quotes = lambda syms: {}

        mock_daily_store = {
            "2330.TWSE": {"close": 2420.0, "prev_close": 2410.0}  # No date!
        }

        fake_now = datetime(2026, 8, 30, 10, 0, 0, tzinfo=TAIPEI_TZ)
        svc = TaiwanRealtimeService(mis_provider=mis, yahoo_provider=yahoo)
        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now):
            quotes = svc.get_quotes(
                ["2330.TWSE"],
                daily_kline_fallback_fn=lambda s: mock_daily_store.get(s),
            )

        q = quotes["2330.TWSE"]
        assert q.quote_time is None
        assert q.source_meta.is_stale is True
        assert "refused to fake" in q.source_meta.fallback_reason


class TestProvenanceCorrectness:
    """Verify every source has correct explicit provenance metadata."""

    def test_mis_provenance(self):
        """MIS SourceMeta must be first_party_web_endpoint / best_effort_near_realtime."""
        mock_mis = {
            "msgArray": [
                {"c": "2330", "n": "台積電", "ch": "tse_2330.tw", "z": "2420.0", "y": "2410.0", "d": "20260828", "t": "13:30:00"}
            ]
        }
        provider = TwseMisRealtimeProvider()
        quotes = provider.fetch_quotes(["2330.TWSE"], mock_response_json=mock_mis)
        meta = quotes["2330.TWSE"].source_meta
        assert meta.source_type == "first_party_web_endpoint"
        assert meta.freshness_class == "best_effort_near_realtime"
        assert meta.is_best_effort is True

    def test_yahoo_provenance(self):
        """Yahoo SourceMeta must be third_party_aggregator / delayed_15m."""
        mock_yahoo = {
            "chart": {
                "result": [{"meta": {"regularMarketPrice": 160.5, "chartPreviousClose": 159.0, "regularMarketVolume": 5122000, "regularMarketTime": 1756359000, "shortName": "E-INK"}}]
            }
        }
        provider = YahooRealtimeProvider()
        q = provider.fetch_single_quote("8069.TPEX", mock_response_json=mock_yahoo)
        assert q is not None
        assert q.source_meta.source_type == "third_party_aggregator"
        assert q.source_meta.freshness_class == "delayed_15m"
        assert q.source_meta.is_best_effort is True
        assert q.source_meta.is_realtime is False  # Yahoo is never truly realtime

    def test_daily_fallback_provenance(self):
        """Daily K fallback SourceMeta must be local_store / daily_cached."""
        from unittest.mock import patch

        mis = TwseMisRealtimeProvider()
        mis.fetch_quotes = lambda syms: {}
        yahoo = YahooRealtimeProvider()
        yahoo.fetch_quotes = lambda syms: {}

        mock_daily = {"2330.TWSE": {"close": 2420.0, "prev_close": 2410.0, "date": date(2026, 8, 28)}}
        svc = TaiwanRealtimeService(mis_provider=mis, yahoo_provider=yahoo)

        fake_now = datetime(2026, 8, 30, 10, 0, 0, tzinfo=TAIPEI_TZ)
        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now):
            quotes = svc.get_quotes(["2330.TWSE"], daily_kline_fallback_fn=lambda s: mock_daily.get(s))

        meta = quotes["2330.TWSE"].source_meta
        assert meta.source_type == "local_store"
        assert meta.freshness_class == "daily_cached"
        assert meta.is_best_effort is False
        assert meta.is_stale is True

    def test_sourcemeta_default_does_not_silently_become_mis(self):
        """SourceMeta with no explicit provenance must show 'unknown', not MIS semantics."""
        meta = SourceMeta(
            source="some_unknown_source",
            source_url="",
            fetched_at="2026-08-30T10:00:00",
            trade_date=None,
            status="unknown",
        )
        assert meta.source_type == "unknown"
        assert meta.freshness_class == "unknown"
        assert meta.is_best_effort is False


class TestFreshnessCorrectness:
    """Verify freshness / stale handling across source types and sessions."""

    def test_daily_fallback_during_open_remains_stale(self):
        """Daily K fallback during regular open must always be is_stale=True."""
        from unittest.mock import patch

        from app.taiwan.realtime.calendar import TaiwanTradingCalendar

        mis = TwseMisRealtimeProvider()
        mis.fetch_quotes = lambda syms: {}
        yahoo = YahooRealtimeProvider()
        yahoo.fetch_quotes = lambda syms: {}

        mock_daily = {"2330.TWSE": {"close": 2420.0, "prev_close": 2410.0, "date": date(2026, 8, 28)}}
        cal = TaiwanTradingCalendar(known_trading_days={date(2026, 8, 28)})
        svc = TaiwanRealtimeService(mis_provider=mis, yahoo_provider=yahoo, trading_calendar=cal)

        fake_now = datetime(2026, 8, 28, 10, 0, 0, tzinfo=TAIPEI_TZ)
        with patch("app.taiwan.realtime.service.taipei_now", return_value=fake_now):
            quotes = svc.get_quotes(["2330.TWSE"], daily_kline_fallback_fn=lambda s: mock_daily.get(s))

        q = quotes["2330.TWSE"]
        assert q.source_meta.is_stale is True
        assert q.source_meta.status == RealtimeStatus.DAILY_FALLBACK.value
        assert q.source_meta.is_realtime is False


def test_stalled_mis_request_gives_up_without_a_retry(monkeypatch):
    from app.taiwan.providers import http

    timeouts = []

    def stalled(request, timeout):
        timeouts.append(timeout)
        raise TimeoutError("read operation timed out")

    monkeypatch.setattr(http.urllib.request, "urlopen", stalled)
    monkeypatch.setattr(http, "throttle", lambda *a, **k: None)
    assert TwseMisRealtimeProvider().fetch_quotes(["2330.TWSE"]) == {}
    assert timeouts == [5.0]


def test_mis_response_times_are_summarised_per_batch(monkeypatch, caplog):
    from app.taiwan.realtime import mis_provider

    monkeypatch.setattr(mis_provider, "_OUTCOME_BATCH", 4)
    provider = TwseMisRealtimeProvider()
    with caplog.at_level("INFO"):
        for ok, seconds in ((True, 0.1), (True, 2.0), (True, 4.5), (False, 5.0)):
            provider._record(ok, seconds)
    assert "last 4 requests: 3 answered (1 within 1s, 2 within 3s, slowest 4.5s), 1 failed" in caplog.text
    assert provider._outcomes == []
