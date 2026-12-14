"""Security names must be plain text at JSON and legacy-cache boundaries."""
from dataclasses import replace

import polars as pl
import pytest

from app.taiwan.universe import TaiwanSecurityMaster, adapters


@pytest.mark.parametrize("name", ["元大S&amp;P500", "元大S&#38;P500", "元大S&#x26;P500", "元大S&P500"])
def test_official_etf_name_is_plain_text(monkeypatch, name):
    monkeypatch.setattr(adapters, "_get_json", lambda url: [{
        "基金代號": "00646", "基金簡稱": name,
        "基金類型": "國外成分證券指數股票型基金", "是否包含國外成分股": "是",
    }])
    instrument = adapters._official_twse_etf_directory()[0]
    assert instrument.name == "元大S&P500"
    assert instrument.source == "TWSE_OPENAPI"
    assert instrument.underlying_scope == "foreign"


@pytest.mark.parametrize("name", ["元大S&amp;P500", "元大S&#38;P500", "元大S&P500", "台積電"])
def test_legacy_cache_normalizes_without_rewriting(tmp_path, monkeypatch, name):
    monkeypatch.setattr(adapters, "_get_json", lambda url: [{
        "基金代號": "00646", "基金簡稱": "元大S&P500",
    }])
    item = replace(adapters._official_twse_etf_directory()[0], name=name)
    cache = tmp_path / "master.parquet"
    pl.DataFrame([item.to_dict()]).write_parquet(cache)
    original = cache.read_bytes()
    master = TaiwanSecurityMaster(cache_path=cache)
    assert master.load_cache()
    expected = "台積電" if name == "台積電" else "元大S&P500"
    assert master.get_instrument(item.symbol).name == expected
    assert master.search(expected)[0]["symbol"] == item.symbol
    assert master.to_dataframe()["name"].to_list() == [expected]
    assert master.to_provider_dataframe("etf")["name"].to_list() == [expected]
    assert cache.read_bytes() == original
    saved = tmp_path / "roundtrip.parquet"
    master.save_cache(saved)
    reloaded = TaiwanSecurityMaster(cache_path=saved)
    assert reloaded.load_cache()
    assert reloaded.get_instrument(item.symbol).name == expected


def test_official_etf_directory_keeps_leverage_and_bond_metadata(monkeypatch):
    from app.taiwan.universe.models import MarketProfileBridge

    def row(code, name, fund_type, index, foreign):
        return {"基金代號": code, "基金簡稱": name, "基金類型": fund_type,
                "標的指數/追蹤指數名稱": index, "是否包含國外成分股": foreign}

    monkeypatch.setattr(adapters, "_get_json", lambda url: [
        row("0050", "元大台灣50", "國內成分證券指數股票型基金", "臺灣50指數", "否"),
        row("00675L", "富邦臺灣加權正2", "槓桿/反向指數股票型基金", "臺灣加權指數", "否"),
        row("00632R", "元大台灣50反1", "槓桿/反向指數股票型基金", "臺灣50指數", "否"),
        row("00633L", "富邦上証正2", "槓桿/反向指數股票型基金", "上証180指數", "是"),
        row("00980B", "主動測試債", "國外成分證券主動式交易所交易基金(債券)", "", "是"),
    ])
    by_code = {i.code: i for i in adapters._official_twse_etf_directory()}

    def facts(code):
        i = by_code[code]
        return i.etf_category, i.classification_source, i.underlying_scope, i.leverage_multiplier

    assert facts("0050") == ("domestic_equity", "official_metadata", "domestic", 1.0)
    assert facts("00675L") == ("leveraged", "official_metadata", "domestic", 2.0)
    assert facts("00632R") == ("inverse", "official_metadata", "domestic", -1.0)
    assert facts("00633L") == ("leveraged", "official_metadata", "foreign", 2.0)
    assert facts("00980B") == ("bond", "official_metadata", "foreign", 1.0)
    # Active bond ETFs are outside the 2026 bond ETF tax exemption.
    assert MarketProfileBridge.get_tax_class(by_code["00980B"]).value == "active_bond_etf"
    # TWSE: domestic 2X leveraged ETF limit is 10% x 2; foreign-index ETFs have no limit.
    assert MarketProfileBridge.get_price_limit_pct(by_code["00675L"]) == pytest.approx(0.20)
    assert MarketProfileBridge.get_price_limit_pct(by_code["00633L"]) is None


def test_active_equity_etf_is_confirmed_for_tax_rules(tmp_path):
    from app.taiwan.universe.models import MarketProfileBridge, TaiwanInstrument, TaxClass

    row = TaiwanInstrument(
        symbol="00981A.TWSE", code="00981A", exchange="TWSE", name="主動統一台股增長", instrument_type="etf",
        listing_status="active", listing_date=None, isin=None, industry=None, cfi_code=None,
        raw_category="國內成分證券主動式交易所交易基金(股票)", is_supported=True, source="TWSE_OPENAPI",
        updated_at="2026-09-10", etf_category="domestic_equity", classification_source=None,
        underlying_scope="domestic",
    )
    path = tmp_path / "master.parquet"
    pl.DataFrame([row.to_dict()]).write_parquet(path)
    master = TaiwanSecurityMaster()
    assert master.load_cache(path)
    inst = master.get_instrument("00981A.TWSE")
    assert inst is not None
    assert MarketProfileBridge.get_tax_class(inst) == TaxClass.DOMESTIC_ETF
