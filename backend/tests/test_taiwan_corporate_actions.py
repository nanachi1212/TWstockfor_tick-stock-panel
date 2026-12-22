"""A1 golden numbers + deterministic A6 storage/transport failure contracts."""

import json
from dataclasses import replace
from datetime import date, datetime

import polars as pl
import pytest

from app.taiwan.adjust import adjust_prices_as_of
from app.taiwan.corporate_actions import (
    PRICE_COLUMNS,
    PRICE_SUPPORT,
    CorporateActionStore,
    derive_factor,
)
from app.taiwan.providers.corporate_actions import (
    CorporateActionProvider,
    CorporateActionSourceError,
    parse_corporate_actions,
    parse_detail,
)
from app.taiwan.providers.taiwan_values import TAIPEI

RETRIEVED = datetime(2026, 9, 23, tzinfo=TAIPEI)


def parsed(source="TWT49U", **overrides):
    if source == "TWT49U":
        fields = {"資料日期": "114年03月18日", "股票代號": "2330",
                  "除權息前收盤價": "970.00", "除權息參考價": "965.49",
                  "減除股利參考價": "965.49", "權值+息值": "4.50002", "權/息": "息"}
    elif source == "exDailyQ":
        fields = {"除權息日期": "114/06/13", "代號": "TEST",
                  "除權息前收盤價": "151", "除權息參考價": "123.75",
                  "減除股利參考價": "123.75", "現金股利": "2.5",
                  "每仟股無償配股": "200", "權/息": "除權息"}
    elif source == "revivt":
        fields = {"恢復買賣日期": "1130205", "股票代號": "TEST",
                  "最後交易日之收盤價格": "100", "減資恢復買賣開始日參考價格": "200"}
    else:
        fields = {"恢復買賣日期": "100/01/25", "股票代號": "2412",
                  "停止買賣前收盤價格": "73.10", "恢復買賣參考價": "88.87"}
    fields.update(overrides)
    payload = {"stat": "OK", "fields": list(fields), "data": [list(fields.values())]}
    if source in {"exDailyQ", "revivt"}:
        payload = {"tables": [payload]}
    return parse_corporate_actions(payload, source=source, source_url="https://official.example/query",
                                   retrieved_at=RETRIEVED)[0]


def test_parser_does_not_derive_a_factor():
    event = parsed()
    assert event.factor is None
    assert event.status == "data_insufficient"


def test_audit_twse_high_precision_reference():
    event = derive_factor(parsed())
    assert event.status == "verified"
    assert event.reference_price == pytest.approx(965.49998)
    assert event.factor == pytest.approx(1 - 4.50002 / 970)
    assert event.factor != 965.49 / 970
    assert event.precision_method == "twse_rights_value_high_precision"
    assert json.loads(event.raw_fields)["減除股利參考價"] == "965.49"


def test_factor_derivation_is_idempotent():
    event = derive_factor(parsed())
    assert derive_factor(event) == event


def test_verified_factor_does_not_bypass_source_event_contract():
    event = replace(parsed(), event_type="capital_reduction")
    assert derive_factor(event).status == "data_insufficient"


def test_detail_uses_exact_numeric_units_and_rejects_duplicates():
    fields = ["股票代號", "(每股配發現金股利)除息", "A. 按普通股股東持股比例每千股無償配股"]
    with pytest.raises(CorporateActionSourceError):
        parse_detail({"fields": fields, "data": [["2330", "-", "0 股"]]}, "2330")
    with pytest.raises(CorporateActionSourceError):
        parse_detail({"fields": fields, "data": [["2330", "1 元／股", "0 股"]] * 2}, "2330")


@pytest.mark.parametrize("source,override,expected", [
    ("TWTAUU", {}, 88.87 / 73.1),
    ("TWTB8U", {"恢復買賣日期": "109/08/17", "股票代號": "8070",
                "停止買賣前收盤價格": "190", "恢復買賣參考價": "19"}, 0.1),
    ("TWTB8U", {"恢復買賣日期": "114/08/25", "股票代號": "2327",
                "停止買賣前收盤價格": "546", "恢復買賣參考價": "136.5"}, 0.25),
    ("revivt", {}, 2),
    ("exDailyQ", {}, 123.75 / 151),
])
def test_official_event_reference_paths(source, override, expected):
    event = derive_factor(parsed(source, **override))
    assert event.status == "verified"
    assert event.factor == pytest.approx(expected)
    assert event.reduction_ratio is None  # not reverse-engineered from prices


def test_twse_stock_dividend_audit_1773():
    event = derive_factor(parsed(**{"股票代號": "1773", "資料日期": "114年06月13日",
        "除權息前收盤價": "151", "除權息參考價": "123.75", "減除股利參考價": "123.75",
        "權值+息值": "27.25", "權/息": "權息"}))
    assert event.event_type == "stock_dividend"
    assert event.factor == pytest.approx((151 - 2.5) / (151 * 1.2))


def test_pure_cash_subscription_does_not_create_a_fake_return():
    event = parsed(**{"股票代號": "6658", "資料日期": "114年01月06日",
        "除權息前收盤價": "76.80", "除權息參考價": "75.66", "減除股利參考價": "76.80",
        "權值+息值": "1.135552", "權/息": "權"})
    assert derive_factor(event).status == "data_insufficient"
    detail = {"stat": "ok", "fields": ["股票代號", "(每股配發現金股利)除息",
              "A. 按普通股股東持股比例每千股無償配股"], "data": [["6658  ", "0 元／股", "0 股"]]}
    raw = json.loads(event.raw_fields) | parse_detail(detail, "6658")
    result = derive_factor(replace(event, raw_fields=json.dumps(raw)))
    assert result.status == "verified"
    assert result.factor == 1
    assert result.event_type == "cash_capital_increase"


_PREFERRED_FIELDS = ["股票代號", "股票名稱", "(每股配發現金股利)除息", "(增資配股) 除權",
                     "F. 按特別股股東持股比例每千股無償配股", "G. 按特別股股東持股比例每千股有償認股",
                     "每股認購金額"]


@pytest.mark.parametrize("code,day,prev,ex_ref,published,value,cash,factor", [
    # Official TWSE 2026 samples: preferred-share subscription with and without a cash dividend.
    ("1312A", "115年06月11日", "22.20", "22.37", "22.20", "-0.170421", "0", 1.0),
    ("8112A", "115年07月06日", "47.40", "44.12", "45.37", "3.272454", "2.025", (47.40 - 2.025) / 47.40),
])
def test_preferred_share_subscription_detail_uses_class_free_share_field(
    code, day, prev, ex_ref, published, value, cash, factor,
):
    event = parsed(**{"股票代號": code, "資料日期": day, "除權息前收盤價": prev,
                      "除權息參考價": ex_ref, "減除股利參考價": published,
                      "權值+息值": value, "權/息": "權息"})
    detail = {"stat": "ok", "fields": _PREFERRED_FIELDS,
              "data": [[f"{code} ", "x", f"{cash} 元／股", "", "0 股", "57.94 股", "66 元／股"]]}
    parsed_detail = parse_detail(detail, code)
    assert parsed_detail["detail"] == {"(每股配發現金股利)除息": cash,
                                       "F. 按特別股股東持股比例每千股無償配股": "0"}
    raw = json.loads(event.raw_fields) | parsed_detail
    result = derive_factor(replace(event, raw_fields=json.dumps(raw)))
    assert result.status == "verified"
    assert result.factor == pytest.approx(factor)


def test_detail_with_neither_free_share_field_still_fails_closed():
    fields = ["股票代號", "(每股配發現金股利)除息", "G. 按特別股股東持股比例每千股有償認股"]
    with pytest.raises(CorporateActionSourceError):
        parse_detail({"fields": fields, "data": [["1312A", "0 元／股", "284.04 股"]]}, "1312A")


@pytest.mark.parametrize("field,value", [
    ("除權息前收盤價", None), ("除權息前收盤價", "-"), ("除權息前收盤價", "0"),
    ("除權息前收盤價", "NaN"), ("減除股利參考價", "-"), ("權值+息值", "-"),
    ("權/息", "unknown"), ("權值+息值", "9999"), ("減除股利參考價", "1"),
])
def test_missing_malformed_unsupported_fails_closed(field, value):
    event = derive_factor(parsed(**{field: value}))
    assert event.status == "data_insufficient"
    assert event.factor is None


def test_tpex_recompute_mismatch_fails_closed():
    assert derive_factor(parsed("exDailyQ", **{"現金股利": "3"})).status == "data_insufficient"


def test_tpex_published_half_up_reference_is_verified():
    event = derive_factor(parsed("exDailyQ", **{
        "除權息前收盤價": "58", "除權息參考價": "55.24",
        "減除股利參考價": "55.24", "現金股利": "0",
        "每仟股無償配股": "50", "權/息": "除權"}))
    assert event.status == "verified"
    assert event.reference_price == 55.24
    assert event.precision_method == "tpex_dividend_fields_published_rounding"


def test_tpex_live_audited_3105_20250613_field_values():
    event = derive_factor(parsed("exDailyQ", **{
        "代號": "3105", "除權息前收盤價": "88.00", "除權息參考價": "87.00",
        "減除股利參考價": "87.00", "權/息": "除息",
        "現金股利": "1.00000000", "每仟股無償配股": "0.00000000"}))
    assert event.status == "verified"
    assert event.event_type == "cash_dividend"
    assert event.factor == pytest.approx(87 / 88)


@pytest.mark.parametrize("source,field", [("TWTAUU", "停止買賣前收盤價格"),
                                         ("TWTAUU", "恢復買賣參考價"),
                                         ("TWTB8U", "恢復買賣參考價"),
                                         ("revivt", "減資恢復買賣開始日參考價格")])
def test_unpriced_resume_event_has_no_factor(source, field):
    event = derive_factor(parsed(source, **{field: "-"}))
    assert event.status == "data_insufficient"
    assert event.factor is None


def test_event_type_of_another_source_is_insufficient():
    event = replace(parsed("revivt"), event_type="par_change")
    assert derive_factor(event).status == "data_insufficient"


@pytest.mark.parametrize(("source", "row", "symbol", "factor"), [
    # Rows as published by TWSE / TPEx on 2026-12-22.
    ("TWTCAU", ["114/06/18", "0050", "元大台灣50", "分割", "188.65", "47.16", "51.85", "42.45", "47.16"],
     "0050.TWSE", 47.16 / 188.65),
    ("TWTCAU", ["115/04/22", "00674R", "期元大S&P黃金反1", "反分割", "5.18", "25.90", "9,999.95", "0.01", "25.90"],
     "00674R.TWSE", 5.0),
    ("pvChgRslt", ["1150810", "5904", "寶雅*            ", "720.00", "72.00", "79.20", "64.80", "72.00", "<table>"],
     "5904.TPEX", 0.1),
])
def test_split_rows_rebase_the_price_and_share_count(source, row, symbol, factor):
    fields = (["恢復買賣日期", "ETF代號", "名稱", "分割(反分割)", "停止買賣前收盤價格", "恢復買賣參考價",
               "漲停價格", "跌停價格", "開盤競價基準"] if source == "TWTCAU" else
              ["恢復買賣日期", "證券代號", "證券名稱", "最後交易日之收盤價格", "恢復買賣開始參考價",
               "漲停價格", "跌停價格", "開始交易基準價", "詳細資料"])
    table = {"fields": fields, "data": [row]}
    payload = {"stat": "OK", **table} if source == "TWTCAU" else {"stat": "ok", "tables": [table]}
    event = derive_factor(parse_corporate_actions(
        payload, source=source, source_url="u", retrieved_at=RETRIEVED)[0])
    assert (event.symbol, event.status, event.event_type) == (symbol, "verified", "par_change")
    assert event.factor == pytest.approx(factor)
    day = event.effective_date
    raw = pl.DataFrame({"symbol": [symbol] * 2, "date": [date(2025, 6, 1), day],
                        **{c: [event.previous_close, event.reference_price] for c in PRICE_COLUMNS}})
    adjusted = adjust_prices_as_of(raw, as_of=day, events=[event])
    assert adjusted.status == "verified"
    assert adjusted.to_frame()["close"].to_list() == pytest.approx([event.reference_price] * 2)
    assert adjusted.to_frame()["_share_count_epoch"].to_list() == [0, 1]


def test_price_matrix_has_no_volume_and_has_all_audited_ohlc():
    for exchange in ("TWSE", "TPEX"):
        for kind in ("cash_dividend", "stock_dividend", "capital_reduction", "par_change"):
            assert PRICE_SUPPORT[exchange, kind] == frozenset(PRICE_COLUMNS)


def test_effective_at_never_becomes_available_at():
    event = derive_factor(parsed())
    assert event.effective_at == datetime(2025, 3, 18, 9, tzinfo=TAIPEI)
    assert event.available_at is None
    assert event.availability_policy == "market_mechanism_inferred"
    with pytest.raises(ValueError, match="predictive"):
        replace(event, available_at=event.effective_at)


def test_schema_mismatch_rejects_source_batch():
    with pytest.raises(CorporateActionSourceError) as error:
        parse_corporate_actions({"fields": [], "data": []}, source="TWT49U",
                               source_url="x", retrieved_at=RETRIEVED)
    assert error.value.status == "provider_error"


def test_ambiguous_duplicate_rows_are_not_multiplied():
    event = parsed()
    raw = json.loads(event.raw_fields)
    changed = raw | {"除權息前收盤價": "980"}
    batch = {"fields": list(raw), "data": [list(raw.values()), list(changed.values())]}
    events = parse_corporate_actions(batch, source="TWT49U", source_url="x", retrieved_at=RETRIEVED)
    assert all(derive_factor(e).status == "data_insufficient" for e in events)
    assert all(e.revision_status == "conflict" for e in events)


def test_store_is_idempotent_preserves_revisions_and_atomic(tmp_path, monkeypatch):
    store = CorporateActionStore(tmp_path)
    event = derive_factor(parsed())
    assert store.save([event, event]) == 1
    assert store.save([replace(event, retrieved_at=RETRIEVED.replace(hour=1))]) == 1
    before = store.path.read_bytes()
    def denied(*args):
        raise PermissionError("simulated replacement failure")
    with monkeypatch.context() as m:
        m.setattr("app.taiwan.corporate_actions.os.replace", denied)
        with pytest.raises(PermissionError):
            store.save([event])
    assert store.path.read_bytes() == before
    assert not list(tmp_path.glob("*.tmp"))
    changed = derive_factor(parsed(**{"權值+息值": "4.50003"}))
    assert store.save([changed]) == 2
    assert all(e.status == "data_insufficient" and e.revision_status == "conflict" for e in store.read())


def test_old_event_schema_does_not_acquire_verified_status(tmp_path):
    store = CorporateActionStore(tmp_path)
    store.save([derive_factor(parsed())])
    pl.read_parquet(store.path).drop("precision_method").write_parquet(store.path)
    event = store.read()[0]
    assert event.status == "data_insufficient"
    assert "legacy_schema_missing" in event.reason


def test_store_respects_data_dir_and_a_leftover_lock_file_never_blocks(tmp_path, monkeypatch):
    monkeypatch.setattr("app.taiwan.data_root.taiwan_data_root", lambda: tmp_path / "taiwan")
    store = CorporateActionStore()
    assert store.path == tmp_path / "taiwan" / "adj_factor" / "events.parquet"
    store.save([derive_factor(parsed())])
    # A lock file left behind by a killed process must not block later writes.
    store.path.with_suffix(".lock").write_text("left by a killed writer")
    assert store.save([]) == 1


def test_provider_only_fetches_detail_for_subscription_cases():
    cash = json.loads(parsed().raw_fields)
    subscription = cash | {"股票代號": "6658", "除權息前收盤價": "76.80",
        "除權息參考價": "75.66", "減除股利參考價": "76.80", "權/息": "權"}
    payload = {"fields": list(cash), "data": [list(cash.values()), list(subscription.values())]}
    detail = {"fields": ["股票代號", "(每股配發現金股利)除息", "A. 按普通股股東持股比例每千股無償配股"],
              "data": [["6658", "0 元／股", "0 股"]]}
    calls = []
    class Response:
        def __init__(self, data):
            self.content = json.dumps(data).encode()
        def raise_for_status(self):
            return None
    class Client:
        def get(self, url):
            calls.append(url)
            return Response(detail if "Detail" in url else payload)
    events = CorporateActionProvider(Client()).fetch("TWT49U", date(2025, 3, 18), date(2025, 3, 18))
    assert len(calls) == 2
    assert all(e.status == "verified" for e in events)


def _twse_event(**overrides):
    return parsed(**overrides)


def test_negative_rights_value_uses_prior_close_only_when_official_reference_equals_it():
    event = derive_factor(_twse_event(**{
        "股票代號": "2812", "除權息前收盤價": "9.94", "除權息參考價": "9.94",
        "減除股利參考價": "9.94", "權值+息值": "-0.002826", "權/息": "權"}))
    assert event.status == "verified" and event.factor == 1.0
    assert event.precision_method == "twse_negative_rights_value_prior_close"
    assert derive_factor(event) == event
    moved = derive_factor(_twse_event(**{
        "除權息前收盤價": "9.94", "除權息參考價": "9.90", "減除股利參考價": "9.90",
        "權值+息值": "-0.002826"}))
    assert moved.status == "data_insufficient" and moved.reason == "negative rights/dividend value"


def _detail_event(published: str, cash: str = "0.5", free: str = "200.1"):
    event = parsed(**{"股票代號": "7610", "除權息前收盤價": "2,650.00", "除權息參考價": "2,207.80",
                      "減除股利參考價": published, "權值+息值": "468.983979"})
    raw = json.loads(event.raw_fields)
    raw["除權息參考價"] = "2,300.00"  # differs from the reduced reference -> detail path
    raw["detail"] = {"(每股配發現金股利)除息": cash,
                     "A. 按普通股股東持股比例每千股無償配股": free}
    return replace(event, raw_fields=json.dumps(raw, ensure_ascii=False, sort_keys=True))


def test_detail_reference_within_printed_precision_is_verified_but_far_values_are_not():
    accepted = derive_factor(_detail_event("2,207.80"))
    assert accepted.status == "verified"
    assert accepted.precision_method == "twse_detail_published_within_display_precision"
    assert accepted.reference_price == pytest.approx(2207.80)
    assert accepted.factor == pytest.approx(2207.80 / 2650.0)
    assert derive_factor(accepted) == accepted
    rejected = derive_factor(_detail_event("2,150.00"))
    assert rejected.status == "data_insufficient" and rejected.reason == "detail reference mismatch"
    # Whole-number detail inputs are exact: no display-precision slack.
    exact = derive_factor(_detail_event("2,207.80", cash="1", free="200"))
    assert exact.status == "data_insufficient"


def test_equivalent_announcements_collapse_but_real_conflicts_stay_unusable():
    from app.taiwan.corporate_actions import resolve_event_conflicts

    def reduction(detail: str, ref: str = "13.33"):
        return derive_factor(parsed("TWTAUU", **{"股票代號": "3536", "恢復買賣日期": "104/03/20",
                                                  "停止買賣前收盤價格": "6.58", "恢復買賣參考價": ref,
                                                  "詳細資料": detail}))

    same = resolve_event_conflicts([reduction("3536,20150107"), reduction("3536,20150113")])
    assert len(same) == 1 and same[0].status == "verified"
    assert same[0].revision_status == "equivalent_observations"
    differing = resolve_event_conflicts([reduction("3536,20150107"), reduction("3536,20150113", "13.40")])
    assert len(differing) == 2 and {e.reason for e in differing} == {"conflicting_event_or_revision"}


def test_transport_flakiness_is_retried_but_http_errors_are_not():
    import httpx

    class Client:
        def __init__(self, failures, error=None):
            self.calls, self.failures, self.error = 0, failures, error

        def get(self, _url):
            self.calls += 1
            if self.calls <= self.failures:
                raise httpx.RemoteProtocolError("peer closed connection")
            if self.error:
                raise self.error
            return type("R", (), {"content": b'{"stat":"OK"}', "raise_for_status": lambda self: None})()

    flaky = Client(2)
    assert CorporateActionProvider(client=flaky)._get("https://x.example") == {"stat": "OK"}
    assert flaky.calls == 3
    dead = Client(5)
    with pytest.raises(CorporateActionSourceError):
        CorporateActionProvider(client=dead)._get("https://x.example")
    assert dead.calls == 3
    http_error = Client(0, error=ValueError("HTTP 500"))
    with pytest.raises(CorporateActionSourceError):
        CorporateActionProvider(client=http_error)._get("https://x.example")
    assert http_error.calls == 1


def test_body_truncated_inside_a_multibyte_character_is_retried():
    class Client:
        calls = 0

        def get(self, _url):
            Client.calls += 1
            body = (b'{"stat":"OK"}' if Client.calls > 1 else b'{"stat":"\xe8\xad')
            return type("R", (), {"content": body, "raise_for_status": lambda self: None})()

    assert CorporateActionProvider(client=Client())._get("https://x.example")["stat"] == "OK"
    assert Client.calls == 2
