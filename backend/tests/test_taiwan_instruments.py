"""Unit tests for Taiwan Instrument Adapters and Parsing.

Tests are 100% offline using injected HTML samples (zero internet dependencies).
Covers:
  - TWSE HTML parsing (stocks, ETFs, warrants, preferred shares)
  - TPEx HTML parsing (stocks, ETFs, warrants)
  - Canonical symbol generation: {code}.{EXCHANGE}
  - Traditional Chinese name extraction
  - Instrument classification: stock vs etf vs unsupported
  - ISIN, listing date, industry, and CFI code extraction
"""
from __future__ import annotations

import json

import httpx

from app.taiwan.universe import adapters
from app.taiwan.universe.adapters import (
    TwseInstrumentAdapter,
    _official_company_directory,
    parse_isin_html,
)

TWSE_SAMPLE_HTML = """
<html>
<body>
<table class="h4">
  <tr><td colspan="7"><b>股票</b></td></tr>
  <tr>
    <td>有價證券代號及名稱</td><td>國際證券辨識號碼(ISIN Code)</td><td>上市日</td><td>市場別</td><td>產業別</td><td>CFICode</td><td>備註</td>
  </tr>
  <tr>
    <td>2330　台積電</td><td>TW0002330008</td><td>1994/09/05</td><td>上市</td><td>半導體業</td><td>ESVUFR</td><td></td>
  </tr>
  <tr>
    <td>2454　聯發科</td><td>TW0002454006</td><td>2001/07/23</td><td>上市</td><td>半導體業</td><td>ESVUFR</td><td></td>
  </tr>
  <tr><td colspan="7"><b>ETF</b></td></tr>
  <tr>
    <td>0050　元大台灣50</td><td>TW0000050004</td><td>2003/06/30</td><td>上市</td><td></td><td>CEOGEU</td><td></td>
  </tr>
  <tr>
    <td>006208　富邦台50</td><td>TW0000062082</td><td>2012/07/17</td><td>上市</td><td></td><td>CEOGEU</td><td></td>
  </tr>

  <tr><td colspan="7"><b>特別股</b></td></tr>
  <tr>
    <td>1101B　台泥乙特</td><td>TW0001101B05</td><td>2019/01/29</td><td>上市</td><td></td><td>EPNRAR</td><td></td>
  </tr>
  <tr><td colspan="7"><b>認購(售)權證</b></td></tr>
  <tr>
    <td>052330　台積電富邦59購01</td><td>TW26Z0523301</td><td>2026/01/14</td><td>上市</td><td></td><td>RWSCPE</td><td></td>
  </tr>
</table>
</body>
</html>
"""

TPEX_SAMPLE_HTML = """
<html>
<body>
<table class="h4">
  <tr><td colspan="7"><b>股票</b></td></tr>
  <tr>
    <td>有價證券代號及名稱</td><td>國際證券辨識號碼(ISIN Code)</td><td>上市日</td><td>市場別</td><td>產業別</td><td>CFICode</td><td>備註</td>
  </tr>
  <tr>
    <td>8069　元太</td><td>TW0008069006</td><td>2004/03/30</td><td>上櫃</td><td>光電業</td><td>ESVUFR</td><td></td>
  </tr>
  <tr><td colspan="7"><b>ETF</b></td></tr>
  <tr>
    <td>00720B　元大投資級公司債</td><td>TW00000720B5</td><td>2018/01/09</td><td>上櫃</td><td></td><td>CEOJBU</td><td></td>
  </tr>

  <tr><td colspan="7"><b>上櫃認購(售)權證</b></td></tr>
  <tr>
    <td>701623　元太統一5B購01</td><td>TW25Z7016231</td><td>2025/11/03</td><td>上櫃</td><td></td><td>RWSCCA</td><td></td>
  </tr>
</table>
</body>
</html>
"""


class TestTaiwanInstrumentAdaptersOffline:
    """Offline parsing tests using canonical HTML fixtures."""

    def test_official_transport_uses_verified_httpx_path(self, monkeypatch):
        response = httpx.Response(
            200,
            content=TWSE_SAMPLE_HTML.encode("cp950"),
            request=httpx.Request("GET", adapters.TWSE_ISIN_URL),
        )
        calls = []

        def client(**kwargs):
            calls.append(kwargs)
            return httpx.Client(transport=httpx.MockTransport(lambda request: response), **kwargs)

        monkeypatch.setattr(adapters, "taiwan_client", client)
        html = TwseInstrumentAdapter().fetch_live_html(timeout=7)
        assert "2330" in html
        assert calls == [{"headers": adapters.OFFICIAL_HEADERS, "timeout": 7}]

    def test_twse_parsing_stocks_and_etfs(self):
        items = parse_isin_html(TWSE_SAMPLE_HTML, exchange="TWSE", source_name="TWSE_ISIN")
        by_symbol = {inst.symbol: inst for inst in items}

        # 1. 2330 TSMC
        tsmc = by_symbol.get("2330.TWSE")
        assert tsmc is not None
        assert tsmc.code == "2330"
        assert tsmc.name == "台積電"
        assert tsmc.exchange == "TWSE"
        assert tsmc.instrument_type == "stock"
        assert tsmc.is_supported is True
        assert tsmc.isin == "TW0002330008"
        assert tsmc.listing_date == "1994/09/05"
        assert tsmc.industry == "半導體業"
        assert tsmc.cfi_code == "ESVUFR"

        # 2. 0050 ETF
        etf0050 = by_symbol.get("0050.TWSE")
        assert etf0050 is not None
        assert etf0050.name == "元大台灣50"
        assert etf0050.instrument_type == "etf"
        assert etf0050.is_supported is True
        assert etf0050.isin == "TW0000050004"
        assert etf0050.etf_category == "domestic_equity"
        assert etf0050.classification_source == "cfi_code"

        # 3. Preferred shares (1101B) -> unsupported

        pref = by_symbol.get("1101B.TWSE")
        assert pref is not None
        assert pref.instrument_type == "unsupported"
        assert pref.is_supported is False

        # 4. Warrant (052330) -> unsupported
        warrant = by_symbol.get("052330.TWSE")
        assert warrant is not None
        assert warrant.instrument_type == "unsupported"
        assert warrant.is_supported is False

    def test_tpex_parsing_stocks_and_bond_etf(self):
        items = parse_isin_html(TPEX_SAMPLE_HTML, exchange="TPEX", source_name="TPEX_ISIN")
        by_symbol = {inst.symbol: inst for inst in items}

        # 1. 8069 E-Ink
        eink = by_symbol.get("8069.TPEX")
        assert eink is not None
        assert eink.code == "8069"
        assert eink.name == "元太"
        assert eink.exchange == "TPEX"
        assert eink.instrument_type == "stock"
        assert eink.is_supported is True
        assert eink.industry == "光電業"

        # 2. 00720B TPEx Bond ETF
        bond_etf = by_symbol.get("00720B.TPEX")
        assert bond_etf is not None
        assert bond_etf.instrument_type == "etf"
        assert bond_etf.is_supported is True
        assert bond_etf.etf_category == "bond"
        assert bond_etf.classification_source == "cfi_code"

        # 3. TPEx Warrant -> unsupported

        warrant = by_symbol.get("701623.TPEX")
        assert warrant is not None
        assert warrant.instrument_type == "unsupported"
        assert warrant.is_supported is False


class TestOfficialCompanyDirectoryIndustryNormalization:
    """Phase 8C-C Final Completion — the live-fetch company-directory path
    (`_official_company_directory`, used by both `TwseInstrumentAdapter` and
    `TpexInstrumentAdapter` in production when no HTML is injected) reads a
    numeric industry code from the official JSON APIs ("產業別" /
    "SecuritiesIndustryCode"), not a readable name. Confirms the fix: future
    ingestion normalizes it via `resolve_industry_name()` before it ever
    reaches `TaiwanInstrument.industry`.
    """

    def _mock_json_get(self, monkeypatch, rows: list[dict]):
        def get(url, timeout):
            return httpx.Response(
                200,
                content=json.dumps(rows).encode("utf-8"),
                request=httpx.Request("GET", url),
            )
        monkeypatch.setattr(adapters, "_get_response", get)

    def test_twse_numeric_industry_code_normalized_to_readable_name(self, monkeypatch):
        self._mock_json_get(monkeypatch, [
            {"公司代號": "1101", "公司簡稱": "台泥", "上市日期": "19620209", "產業別": "01"},
        ])
        items = _official_company_directory("TWSE", adapters.TWSE_COMPANIES_URL)
        assert len(items) == 1
        assert items[0].symbol == "1101.TWSE"
        assert items[0].industry == "水泥工業"

    def test_tpex_numeric_industry_code_normalized_to_readable_name(self, monkeypatch):
        self._mock_json_get(monkeypatch, [
            {"SecuritiesCompanyCode": "6488", "CompanyAbbreviation": "環球晶", "DateOfListing": "20191218", "SecuritiesIndustryCode": "24"},
        ])
        items = _official_company_directory("TPEX", adapters.TPEX_COMPANIES_URL)
        assert len(items) == 1
        assert items[0].symbol == "6488.TPEX"
        assert items[0].industry == "半導體業"

    def test_unmapped_numeric_industry_code_gets_honest_fallback(self, monkeypatch):
        self._mock_json_get(monkeypatch, [
            {"公司代號": "9103", "公司簡稱": "美食-DR", "上市日期": "20021213", "產業別": "91"},
        ])
        items = _official_company_directory("TWSE", adapters.TWSE_COMPANIES_URL)
        assert items[0].industry == "未知產業（91）"


def _directory_client(monkeypatch, replies):
    """Serve *replies* in order: an exception instance is raised, anything else is a Response."""
    calls = []
    sleeps = []

    def handle(request):
        calls.append(str(request.url))
        reply = replies[len(calls) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(adapters, "taiwan_client", lambda **kwargs: httpx.Client(
        transport=httpx.MockTransport(handle), timeout=kwargs["timeout"]))
    monkeypatch.setattr(adapters.time, "sleep", sleeps.append)
    return calls, sleeps


def test_directory_fetch_retries_a_read_timeout(monkeypatch):
    """One slow TPEx reply (Daily data bundle run on 2026-12-11) must not fail the refresh."""
    rows = [{"SecuritiesCompanyCode": "8069", "CompanyAbbreviation": "元太"}]
    calls, sleeps = _directory_client(monkeypatch, [
        httpx.ReadTimeout("The read operation timed out"),
        httpx.Response(200, json=rows),
    ])
    items = _official_company_directory("TPEX", adapters.TPEX_COMPANIES_URL)
    assert [i.symbol for i in items] == ["8069.TPEX"]
    assert len(calls) == 2
    assert sleeps == [adapters.DIRECTORY_INITIAL_BACKOFF]


def test_directory_fetch_retries_5xx_then_gives_up(monkeypatch):
    calls, sleeps = _directory_client(monkeypatch, [httpx.Response(503)] * 3)
    try:
        _official_company_directory("TPEX", adapters.TPEX_COMPANIES_URL)
    except httpx.HTTPStatusError as exc:
        assert exc.response.status_code == 503
    else:
        raise AssertionError("expected HTTPStatusError")
    assert len(calls) == adapters.DIRECTORY_MAX_ATTEMPTS
    assert len(sleeps) == adapters.DIRECTORY_MAX_ATTEMPTS - 1


def test_directory_fetch_stops_after_repeated_timeouts(monkeypatch):
    calls, _ = _directory_client(monkeypatch, [httpx.ReadTimeout("slow")] * 3)
    try:
        _official_company_directory("TPEX", adapters.TPEX_COMPANIES_URL)
    except httpx.ReadTimeout:
        pass
    else:
        raise AssertionError("expected ReadTimeout")
    assert len(calls) == adapters.DIRECTORY_MAX_ATTEMPTS


def test_directory_fetch_does_not_retry_a_404(monkeypatch):
    calls, sleeps = _directory_client(monkeypatch, [httpx.Response(404)])
    try:
        _official_company_directory("TPEX", adapters.TPEX_COMPANIES_URL)
    except httpx.HTTPStatusError:
        pass
    else:
        raise AssertionError("expected HTTPStatusError")
    assert len(calls) == 1 and sleeps == []


def test_directory_fetches_allow_slow_official_replies(monkeypatch):
    """TPEx OpenAPI stalled past 15 s three times on 2026-12-16; directories get 60 s per read."""
    timeouts = []

    def client(**kwargs):
        timeouts.append(kwargs["timeout"])
        return httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=[
                {"SecuritiesCompanyCode": "8069", "CompanyAbbreviation": "元太"}])))

    monkeypatch.setattr(adapters, "taiwan_client", client)
    _official_company_directory("TPEX", adapters.TPEX_COMPANIES_URL)
    assert adapters.DIRECTORY_TIMEOUT == 60.0
    assert timeouts == [adapters.DIRECTORY_TIMEOUT]
