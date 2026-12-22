"""Taiwan provider throttling on the shared app.rate_limits slot table.

The Taiwan path uses namespaced buckets (taiwan:twse ...) so it can never share
accounting with the legacy rpm-keyed buckets, which stay keyed by rpm
value.  The last test in this module pins that legacy behaviour.
"""

from __future__ import annotations

import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import pairwise

import httpx
import pytest

from app.rate_limits import _next_slot, _slot_lock, apply_safety_rpm, sleep_between_batches
from app.taiwan.providers import http as taiwan_http
from app.taiwan.providers.finmind_provider import FinMindAdapter
from app.taiwan.universe import adapters
from app.taiwan.universe.service import TaiwanSecurityMaster

TWSE_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date=20250102"
TPEX_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/dailyQuotes?date=114/01/02"
MOPS_URL = "https://mops.twse.com.tw/mops/api/t05st01"
FINMIND_URL = "https://api.finmindtrade.com/api/v4/data?dataset=TaiwanStockPrice"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/2330.TW"

# Fast enough for a unit test, slow enough to measure on Windows' clock.
RPM = 480
INTERVAL = 60.0 / apply_safety_rpm(RPM)


def _reset_slots() -> None:
    with _slot_lock:
        _next_slot.clear()


def test_hosts_map_to_namespaced_taiwan_keys() -> None:
    assert taiwan_http.rate_limit_key(TWSE_URL) == "taiwan:twse"
    assert taiwan_http.rate_limit_key(TPEX_URL) == "taiwan:tpex"
    # mops.twse.com.tw is a twse.com.tw subdomain but must get its own budget.
    assert taiwan_http.rate_limit_key(MOPS_URL) == "taiwan:mops"
    assert taiwan_http.rate_limit_key(FINMIND_URL) == "taiwan:finmind"
    assert taiwan_http.rate_limit_key(YAHOO_URL) == "taiwan:yahoo"
    assert taiwan_http.rate_limit_key("https://smart.tdcc.com.tw/x") == "taiwan:tdcc"
    assert taiwan_http.rate_limit_key("https://openapi.taifex.com.tw/v1/DailyMarketReportOpt") == "taiwan:taifex"
    # The live-quote endpoint has its own bucket so it never queues behind bulk TWSE downloads.
    assert taiwan_http.rate_limit_key("https://mis.twse.com.tw/stock/api/getStockInfo.jsp") == "taiwan:mis"
    assert set(taiwan_http.SOURCE_RPM) == {
        "taiwan:twse", "taiwan:tpex", "taiwan:mops", "taiwan:mis",
        "taiwan:tdcc", "taiwan:finmind", "taiwan:yahoo", "taiwan:taifex",
    }


def test_formerly_unthrottled_call_sites_now_take_a_slot(monkeypatch) -> None:
    """Live-day institutional/margin fetches, MIS/Yahoo realtime and the official
    fundamentals/ETF clients all go through the shared limiter."""
    from datetime import date

    from app.taiwan.enrichment.institutional import TaiwanInstitutionalProvider
    from app.taiwan.enrichment.margin import TaiwanMarginProvider
    from app.taiwan.etf_data import TaiwanOfficialETFData
    from app.taiwan.fundamentals import TaiwanOfficialFundamentals
    from app.taiwan.realtime.mis_provider import TwseMisRealtimeProvider
    from app.taiwan.realtime.yahoo_provider import YahooRealtimeProvider

    slots: list[str] = []
    monkeypatch.setattr(taiwan_http, "acquire_slot", lambda rpm, *, key=None: slots.append(key) or 0.0)

    class _Resp:
        def __init__(self, body: bytes = b"{}") -> None:
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> None:
            return None

    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: _Resp())

    TaiwanInstitutionalProvider().fetch_live_day("TWSE", date(2026, 8, 28))
    TaiwanMarginProvider().fetch_live_day("TPEX", date(2026, 8, 28))
    TwseMisRealtimeProvider().fetch_quotes(["2330.TWSE"])
    YahooRealtimeProvider().fetch_single_quote("2330.TWSE")
    assert slots == ["taiwan:twse", "taiwan:tpex", "taiwan:mis", "taiwan:yahoo"]

    for client in (TaiwanOfficialFundamentals().client, TaiwanOfficialETFData().client):
        client.close()
        assert client.event_hooks["request"], "default client must carry the throttle hook"


@pytest.mark.parametrize(("token", "expected"), [("", 5), ("  ", 5), ("test-verified-token", 10)])
def test_finmind_adapter_uses_anonymous_or_token_rate(monkeypatch, token, expected):
    calls = []

    def fetch(url, **kwargs):
        calls.append(kwargs["rpm"])
        return {"data": []}

    monkeypatch.setattr("app.taiwan.providers.finmind_provider.fetch_json", fetch)
    adapter = FinMindAdapter(token=token)
    adapter.fetch_daily(["2330.TWSE"], datetime(2024, 1, 2), datetime(2024, 1, 3))
    assert calls == [expected]
    assert adapter.metadata.rate_limit_rpm == expected
    assert FinMindAdapter().metadata.rate_limit_rpm == 5
    assert taiwan_http.SOURCE_RPM[taiwan_http.FINMIND] == 5


def test_fresh_master_requests_all_reserve_shared_exchange_slots(tmp_path, monkeypatch):
    reservations = []
    requests = []

    def handle(request):
        url = str(request.url)
        requests.append(url)
        assert len(reservations) == len(requests)  # The hook runs before transport.
        if url == adapters.TWSE_COMPANIES_URL:
            return httpx.Response(200, json=[{"公司代號": "2330", "公司簡稱": "台積電"}])
        if url == adapters.TPEX_COMPANIES_URL:
            return httpx.Response(200, json=[{"SecuritiesCompanyCode": "8069",
                                             "CompanyAbbreviation": "元太"}])
        if url == adapters.TWSE_ETF_PRODUCTS_URL:
            return httpx.Response(200, json=[])
        assert url == adapters.TPEX_ISIN_URL
        return httpx.Response(200, content=b"<table></table>")

    def reserve(rpm, *, key):
        reservations.append((key, rpm))
        return 0.0

    monkeypatch.setattr(taiwan_http, "acquire_slot", reserve)
    monkeypatch.setattr(adapters, "taiwan_client", lambda **kwargs: taiwan_http.taiwan_client(
        transport=httpx.MockTransport(handle), **kwargs))
    master = TaiwanSecurityMaster(cache_path=tmp_path / "master.parquet")
    assert master.load_from_adapters() == 2
    assert reservations == [
        (taiwan_http.TWSE, 16), (taiwan_http.TWSE, 16),
        (taiwan_http.TWSE, 16), (taiwan_http.TPEX, 16),
    ]
    assert len(requests) == 4


def test_unregistered_host_is_not_throttled() -> None:
    """Unregistered keys keep the current behaviour: straight through, no wait."""
    _reset_slots()
    assert taiwan_http.rate_limit_key("http://example.com/test") is None
    t0 = time.perf_counter()
    for _ in range(5):
        assert taiwan_http.throttle("http://example.com/test", rpm=RPM) == 0.0
    assert time.perf_counter() - t0 < 0.05
    assert _next_slot == {}


def test_requests_beyond_rpm_are_blocked() -> None:
    _reset_slots()
    t0 = time.perf_counter()
    for _ in range(4):
        taiwan_http.throttle(TWSE_URL, rpm=RPM)
    elapsed = time.perf_counter() - t0
    # 4 requests = 1 free cold-start slot + 3 paced slots.
    assert elapsed >= 3 * INTERVAL * 0.9, elapsed


def test_provider_budgets_are_independent() -> None:
    """Spending TWSE's budget must not delay TPEx, FinMind or Yahoo."""
    _reset_slots()
    for _ in range(4):
        taiwan_http.throttle(TWSE_URL, rpm=RPM)
    t0 = time.perf_counter()
    for url in (TPEX_URL, MOPS_URL, FINMIND_URL, YAHOO_URL):
        assert taiwan_http.throttle(url, rpm=RPM) == 0.0
    assert time.perf_counter() - t0 < 0.05


def test_cold_start_releases_exactly_one_request() -> None:
    """A cold bucket must hand out 1 token, not a full burst-sized bucket."""
    _reset_slots()
    assert taiwan_http.throttle(TWSE_URL, rpm=RPM) == 0.0
    released = [time.perf_counter()]
    for _ in range(3):
        assert taiwan_http.throttle(TWSE_URL, rpm=RPM) > 0
        released.append(time.perf_counter())
    # Measure the releases, not the requested sleep: a sleep that overruns (up to a clock
    # tick on Windows) shortens the next request without bringing the releases closer.
    gaps = [b - a for a, b in pairwise(released)]
    assert all(gap >= INTERVAL * 0.85 for gap in gaps), gaps


def test_thread_pool_first_batch_is_spaced_not_simultaneous() -> None:
    """DEFAULT_CONCURRENCY=5 workers starting together must not all fire at once."""
    _reset_slots()
    sent: list[float] = []
    lock = threading.Lock()

    def work(_: int) -> None:
        taiwan_http.throttle(TWSE_URL, rpm=RPM)
        with lock:
            sent.append(time.perf_counter())

    with ThreadPoolExecutor(max_workers=5) as pool:
        list(pool.map(work, range(5)))

    sent.sort()
    gaps = [b - a for a, b in pairwise(sent)]
    assert len(gaps) == 4
    for gap in gaps:
        assert gap >= INTERVAL * 0.85, gaps


def test_high_concurrency_never_exceeds_the_budget() -> None:
    """check-and-decrement atomicity: releases must fit the elapsed window."""
    _reset_slots()
    threads = 12
    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=threads) as pool:
        list(pool.map(lambda _: taiwan_http.throttle(TWSE_URL, rpm=RPM), range(threads)))
    elapsed = time.perf_counter() - t0
    # One free cold-start slot plus one slot per elapsed interval.
    assert threads <= elapsed / INTERVAL + 1.5, (threads, elapsed, INTERVAL)


def test_429_retry_path_still_consumes_quota(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every retry attempt takes its own slot, so a 429 storm cannot bypass rpm."""
    _reset_slots()
    calls = {"count": 0}

    def mock_urlopen(req, timeout=None):
        calls["count"] += 1
        if calls["count"] < 3:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        import io
        return io.BytesIO(b'{"stat": "OK"}')

    monkeypatch.setattr("urllib.request.urlopen", mock_urlopen)

    started = time.monotonic()
    payload = taiwan_http.fetch_json(
        TWSE_URL, rpm=RPM, max_attempts=3, initial_backoff=0.0
    )

    assert calls["count"] == 3
    assert payload == {"stat": "OK"}
    # 3 attempts advanced the taiwan:twse timeline by 3 slots, not 1.
    with _slot_lock:
        advanced = _next_slot["taiwan:twse"] - started
    assert advanced >= 3 * INTERVAL * 0.95, advanced


def test_legacy_ashare_buckets_are_untouched() -> None:
    """Taiwan keys must not alias the rpm-keyed buckets the legacy path uses."""
    _reset_slots()
    taiwan_http.throttle(TWSE_URL, rpm=RPM)
    taiwan_http.throttle(TWSE_URL, rpm=RPM)

    effective = apply_safety_rpm(RPM)
    with _slot_lock:
        keys = set(_next_slot)
    assert keys == {"taiwan:twse"}
    assert effective not in keys and RPM not in keys

    # Legacy contract unchanged: index=0 reserves without sleeping.
    t0 = time.perf_counter()
    sleep_between_batches(0, rpm=effective)
    sleep_between_batches(0, rpm=effective)
    assert time.perf_counter() - t0 < 0.05
