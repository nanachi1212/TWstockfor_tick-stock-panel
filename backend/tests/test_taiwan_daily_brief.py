"""Unit and integration tests for Taiwan Daily Brief and Deterministic Evidence Layer (A12).

Verifies:
- Deterministic brief collates facts across Market, Portfolio, Watchlist, Candidates, Events, News.
- Missing values are preserved as None, never fabricated as 0.
- AI is never called in background; triggered only on explicit user action.
- AI output strictly adheres to 7-section schema (A through G).
- History persistence in user_data/taiwan_daily_briefs.json (private, non-bundled, no secrets).
- API routes integration with loopback client IP.
"""
from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import polars as pl
import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.taiwan.daily_brief_models import (
    DailyBriefAISummary,
    DeterministicDailyBrief,
    MarketFactBrief,
)
from app.taiwan.daily_brief_service import TaiwanDailyBriefService
from app.taiwan.daily_store import TaiwanDailyStore


def _market(**counts) -> dict:
    stats = SimpleNamespace(**counts)
    return {"market_totals": stats, "by_instrument": SimpleNamespace(stock=stats)}


@pytest.fixture
def mock_daily_brief_service(tmp_path: Path, monkeypatch) -> TaiwanDailyBriefService:
    # This suite verifies collation, not FinMind futures/options transport.
    monkeypatch.setattr("app.taiwan.daily_brief_service.get_market_sentiment_service", lambda: SimpleNamespace(
        get_market_sentiment=lambda *args, **kwargs: SimpleNamespace(sentiment_label="中性", summary="測試快取"),
    ))
    store_dir = tmp_path / "daily"
    store_dir.mkdir(parents=True, exist_ok=True)
    daily_store = TaiwanDailyStore(store_dir)
    storage_path = tmp_path / "user_data" / "taiwan_daily_briefs.json"
    return TaiwanDailyBriefService(path=storage_path, daily_store=daily_store)


def test_build_deterministic_brief_structure(mock_daily_brief_service: TaiwanDailyBriefService):
    """Deterministic brief builds without background AI calls and separates portfolio from watchlist."""
    port_holdings = [
        {"symbol": "2330.TWSE", "name": "台積電", "shares": 1000, "average_cost": 950.0, "return_pct": 5.2}
    ]
    brief = mock_daily_brief_service.build_deterministic_brief(
        target_date=date(2026, 8, 3),
        portfolio_holdings=port_holdings,
    )
    assert isinstance(brief, DeterministicDailyBrief)
    assert brief.market is not None
    assert brief.portfolio.holdings_count == 1
    assert brief.portfolio.biggest_movers[0].symbol == "2330.TWSE"
    assert brief.candidates is not None
    assert brief.events is not None
    assert brief.news is not None


def test_daily_brief_converts_benchmark_fraction_to_percentage_points(
    mock_daily_brief_service: TaiwanDailyBriefService,
):
    market_snapshot = SimpleNamespace(
        indexes=SimpleNamespace(
            taiex=SimpleNamespace(close=101.0, change=1.0, change_pct=0.01),
        ),
        institutional=SimpleNamespace(
            foreign_net=None,
            investment_trust_net=None,
            dealer_net=None,
            total_net=None,
        ),
        **_market(
            advance_count=0,
            decline_count=0,
            flat_count=0,
            upper_limit_count=0,
            lower_limit_count=0,
            turnover=0.0,
        ),
    )
    with patch(
        "app.taiwan.daily_brief_service.TaiwanMarketIntelligenceService.get_snapshot",
        return_value=market_snapshot,
    ):
        brief = mock_daily_brief_service.build_deterministic_brief(
            target_date=date(2026, 8, 3),
        )

    assert brief.market.taiex_change_pct == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_generate_ai_summary_strict_schema(mock_daily_brief_service: TaiwanDailyBriefService):
    """AI summary parses strictly into 7 sections (A~G) and strips ungrounded claims."""
    brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))

    mock_ai_response = json.dumps({
        "section_a_market": "今日台股大盤指數微幅震盪，市場情緒呈現中性觀望。",
        "section_b_key_changes": [
            "加權指數守穩均線",
            "外資持股微增",
            "電子族群成交比重維持六成",
        ],
        "section_c_portfolio": "持股部位維持穩健，未見重大異常變動。",
        "section_d_watchlist": "自選股成交量普遍維持常態。",
        "section_e_candidates": "今日新候選股主要集中在營收年增成長標的。",
        "section_f_risks": "目前無新增處置或重大暫停交易風險股票。",
        "section_g_tracking": "明日觀察重點在大盤成交量能是否放大及法人買賣超動向。",
        "evidence_sources": ["加權指數收盤資料", "市場情緒指標"],
    })

    with patch("app.taiwan.daily_brief_service.generate_ai_text", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = mock_ai_response
        summary = await mock_daily_brief_service.generate_ai_summary(brief)

        assert isinstance(summary, DailyBriefAISummary)
        assert "微幅震盪" in summary.section_a_market
        assert len(summary.section_b_key_changes) == 3
        assert "持股部位" in summary.section_c_portfolio
        assert "自選股" in summary.section_d_watchlist
        assert "新候選股" in summary.section_e_candidates
        assert "處置" in summary.section_f_risks
        assert "成交量能" in summary.section_g_tracking
        assert len(summary.evidence_sources) == 2


def test_daily_brief_history_persistence(mock_daily_brief_service: TaiwanDailyBriefService):
    """Daily brief history is safely persisted in user_data without tokens or raw response bloat."""
    brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    summary = DailyBriefAISummary(
        section_a_market="市場平穩",
        section_b_key_changes=["變化1", "變化2", "變化3"],
        section_c_portfolio="持股無異動",
        section_d_watchlist="自選量能平緩",
        section_e_candidates="候選股2檔",
        section_f_risks="無處置股票",
        section_g_tracking="追蹤明日法說會",
    )

    saved = mock_daily_brief_service.save_brief(brief, ai_summary=summary, ai_status="success")
    assert saved.brief_id.startswith("brief_")

    history = mock_daily_brief_service.list_saved_briefs()
    assert len(history) == 1
    assert history[0].brief_id == saved.brief_id
    assert history[0].ai_status == "success"

    loaded = mock_daily_brief_service.get_saved_brief(saved.brief_id)
    assert loaded is not None
    assert loaded.ai_summary is not None
    assert loaded.ai_summary.section_a_market == "市場平穩"


def test_saving_over_an_unreadable_history_file_keeps_a_copy(mock_daily_brief_service: TaiwanDailyBriefService):
    """A truncated history file must not be silently replaced by a one-entry list."""
    broken = '[{"brief_id": "brief_old"'
    mock_daily_brief_service.path.parent.mkdir(parents=True, exist_ok=True)
    mock_daily_brief_service.path.write_text(broken, encoding="utf-8")
    brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))

    mock_daily_brief_service.save_brief(brief)

    backup = mock_daily_brief_service.path.with_name(mock_daily_brief_service.path.name + ".corrupt")
    assert backup.read_text(encoding="utf-8") == broken
    assert len(mock_daily_brief_service.list_saved_briefs()) == 1


def test_daily_brief_api_endpoints(monkeypatch, mock_daily_brief_service: TaiwanDailyBriefService):
    """FastAPI routes for Daily Brief creation, on-demand AI generation, and history."""
    monkeypatch.setattr(
        "app.taiwan.daily_brief_service.get_daily_brief_service",
        lambda: mock_daily_brief_service,
    )
    client = TestClient(app, client=("127.0.0.1", 50000))

    # 1. GET deterministic brief (with query param)
    res_brief = client.get("/api/taiwan/daily-brief?target_date=2026-08-03")
    assert res_brief.status_code == 200
    brief_data = res_brief.json()
    assert "market" in brief_data
    assert "candidates" in brief_data

    # 2. On-demand AI generation (send brief directly, receive DailyBriefAISummary directly)
    mock_ai_response = json.dumps({
        "section_a_market": "大盤持穩",
        "section_b_key_changes": ["變化A", "變化B", "變化C"],
        "section_c_portfolio": "持股尚可",
        "section_d_watchlist": "觀察中",
        "section_e_candidates": "候選亮點",
        "section_f_risks": "注意股1檔",
        "section_g_tracking": "明日開盤",
        "evidence_sources": ["大盤數據"],
    })
    with patch("app.taiwan.daily_brief_service.generate_ai_text", new_callable=AsyncMock) as mock_gen:
        mock_gen.return_value = mock_ai_response
        res_ai = client.post(
            "/api/taiwan/daily-brief/ai-summary",
            json=brief_data,
        )
        assert res_ai.status_code == 200
        summary = res_ai.json()
        assert summary["section_a_market"] == "大盤持穩"

    # 3. Save to history (use structured_brief key matching frontend)
    res_save = client.post(
        "/api/taiwan/daily-brief/save",
        json={"structured_brief": brief_data, "ai_summary": summary, "ai_status": "success"},
    )
    assert res_save.status_code == 200
    saved_brief = res_save.json()
    brief_id = saved_brief["brief_id"]

    # 4. List history (returns array directly)
    res_hist = client.get("/api/taiwan/daily-brief/history")
    assert res_hist.status_code == 200
    assert any(b["brief_id"] == brief_id for b in res_hist.json())

    # 5. Get history detail
    res_detail = client.get(f"/api/taiwan/daily-brief/history/{brief_id}")
    assert res_detail.status_code == 200
    assert res_detail.json()["brief_id"] == brief_id


def test_portfolio_status_separates_unavailable_from_empty(mock_daily_brief_service: TaiwanDailyBriefService):
    """Holdings not provided / unreadable must never be reported as "0 holdings"."""
    not_sent = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    assert not_sent.portfolio.status == "unavailable"
    empty = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3), portfolio_holdings=[])
    assert empty.portfolio.status == "empty"
    held = mock_daily_brief_service.build_deterministic_brief(
        target_date=date(2026, 8, 3),
        portfolio_holdings=[{"symbol": "2301.TWSE", "name": "光寶科", "shares": 1000, "average_cost": 300.5}],
    )
    assert held.portfolio.status == "available" and held.portfolio.holdings_count == 1


def test_portfolio_returns_use_report_date_close_and_risk_date(mock_daily_brief_service: TaiwanDailyBriefService):
    report_date = date(2026, 8, 3)
    quotes = pl.DataFrame([
        {"symbol": "2301.TWSE", "close": 110.0},
        {"symbol": "2330.TWSE", "close": 80.0},
    ])
    market_snapshot = SimpleNamespace(
        indexes=None,
        institutional=None,
        **_market(
            advance_count=0, decline_count=0, flat_count=0,
            upper_limit_count=0, lower_limit_count=0, turnover=0.0,
        ),
    )
    with (
        patch.object(mock_daily_brief_service.daily_store, "read_range", return_value=quotes),
        patch("app.taiwan.daily_brief_service.TaiwanMarketIntelligenceService.get_snapshot", return_value=market_snapshot),
        patch("app.taiwan.daily_brief_service.TaiwanIndustryIntelligenceService.get_snapshot", return_value=SimpleNamespace(industries=[])),
        patch("app.taiwan.daily_brief_service.get_event_service") as get_events,
    ):
        get_events.return_value.check_symbol_risk_status.return_value = {}
        get_events.return_value.get_cached_regulatory_snapshot.return_value = ([], "available", None)
        brief = mock_daily_brief_service.build_deterministic_brief(
            target_date=report_date,
            portfolio_holdings=[
                {"symbol": "2301.TWSE", "shares": 1000, "average_cost": 100.0},
                {"symbol": "2330.TWSE", "shares": 1000, "average_cost": 100.0},
            ],
        )
        assert get_events.return_value.check_symbol_risk_status.call_count == 2
        for call in get_events.return_value.check_symbol_risk_status.call_args_list:
            assert call.kwargs["target_date"] == report_date
    assert [(item.symbol, item.change_pct) for item in brief.portfolio.biggest_movers] == [
        ("2330.TWSE", pytest.approx(-20.0)),
        ("2301.TWSE", pytest.approx(10.0)),
    ]


def test_legacy_taiex_close_keeps_unknown_freshness():
    market = MarketFactBrief.model_validate({"trade_date": "2026-08-03", "taiex_close": 100.0})
    assert market.taiex_stale is None


def test_daily_brief_rejects_oversized_portfolio():
    client = TestClient(app, client=("127.0.0.1", 50000))
    result = client.post("/api/taiwan/daily-brief", json={
        "target_date": "2026-08-03",
        "portfolio_holdings": [{"symbol": f"{i:04d}.TWSE"} for i in range(201)],
    })
    assert result.status_code == 422
    assert "200" in result.json()["detail"]


def test_taiex_from_an_older_session_is_dated_and_marked_stale(mock_daily_brief_service: TaiwanDailyBriefService):
    snapshot = SimpleNamespace(
        indexes=SimpleNamespace(taiex=SimpleNamespace(close=49313.44, change=-492.93, change_pct=-0.0099, trade_date="2026-08-01")),
        institutional=None,
        **_market(advance_count=1109, decline_count=1012, flat_count=170,
                                      upper_limit_count=0, lower_limit_count=0, turnover=0.0),
    )
    with patch("app.taiwan.daily_brief_service.TaiwanMarketIntelligenceService.get_snapshot", return_value=snapshot):
        brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    assert brief.market.taiex_as_of == "2026-08-01" and brief.market.taiex_stale is True


def test_ai_summary_prompt_forbids_zero_holdings_and_stale_index_as_today():
    import inspect

    from app.taiwan import daily_brief_service

    source = inspect.getsource(daily_brief_service.TaiwanDailyBriefService.generate_ai_summary)
    assert "絕對不得寫成持股為 0" in source and "taiex_stale" in source and "不得稱為普跌" in source


def test_market_institutional_totals_carry_unit_scope_and_date(mock_daily_brief_service: TaiwanDailyBriefService):
    snapshot = SimpleNamespace(
        indexes=SimpleNamespace(taiex=SimpleNamespace(close=1.0, change=0.0, change_pct=0.0, trade_date="2026-08-03")),
        institutional=SimpleNamespace(foreign_net=207_000_000.0, investment_trust_net=50_410_000.0, dealer_net=-626_000_000.0,
                                      total_net=-368_590_000.0, trade_date="2026-07-31", row_count=1800),
        **_market(advance_count=1, decline_count=1, flat_count=0,
                                      upper_limit_count=0, lower_limit_count=0, turnover=0.0),
    )
    with patch("app.taiwan.daily_brief_service.TaiwanMarketIntelligenceService.get_snapshot", return_value=snapshot):
        brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    m = brief.market
    assert m.institutional_unit == "shares" and "不是金額" in m.institutional_scope
    assert (m.institutional_as_of, m.institutional_row_count, m.institutional_stale) == ("2026-07-31", 1800, True)


def test_ai_summary_prompt_pins_units_quant_scale_and_status_list_events():
    import inspect

    from app.taiwan import daily_brief_service

    source = inspect.getsource(daily_brief_service.TaiwanDailyBriefService.generate_ai_summary)
    assert "絕對不得寫成元、億元" in source and "score_scale" in source and "current_status_list" in source
    assert "strategy_status" in source and "unknown" in source and "仍可解讀其他已就緒資料" in source
    assert "百分位排名" in daily_brief_service.LIVE_SCORE_SCALE and "不是全市場" in daily_brief_service.SCREENER_SCORE_SCALE and "合格排名池" in daily_brief_service.LIVE_SCORE_SCALE


def test_legacy_institutional_totals_keep_unknown_freshness():
    market = MarketFactBrief.model_validate({"trade_date": "2026-08-03", "foreign_net": 1000.0})
    assert market.institutional_stale is None


def test_benchmark_lookup_never_returns_a_close_after_the_brief_date(tmp_path: Path):
    import polars as pl

    from app.taiwan.benchmark_store import _SCHEMA, TaiwanBenchmarkStore

    store = TaiwanBenchmarkStore(tmp_path / "benchmark_index.parquet")
    store.write(pl.DataFrame({
        **{name: [None] * 3 for name in _SCHEMA},
        "symbol": ["TAIEX"] * 3,
        "date": [date(2026, 8, 3), date(2026, 8, 4), date(2026, 8, 5)],
        "close": [100.0, 101.0, 105.0],
    }, schema=_SCHEMA))
    row = store.latest("TAIEX", on_or_before=date(2026, 8, 4))
    assert row["date"] == date(2026, 8, 4) and row["close"] == 101.0 and row["previous_close"] == 100.0
    assert store.latest("TAIEX")["close"] == 105.0


def test_benchmark_change_is_blank_when_sessions_between_the_closes_are_missing(tmp_path: Path):
    import polars as pl

    from app.taiwan.benchmark_store import _SCHEMA, TaiwanBenchmarkStore

    store = TaiwanBenchmarkStore(tmp_path / "benchmark_index.parquet")
    # Fri 10/16, then Thu 10/22 with three sessions missing; Fri 10/23 follows directly.
    days = [date(2026, 10, 16), date(2026, 10, 22), date(2026, 10, 23)]
    store.write(pl.DataFrame({
        **{name: [None] * 3 for name in _SCHEMA},
        "symbol": ["TPEX_INDEX"] * 3, "date": days, "close": [100.0, 110.0, 111.0],
    }, schema=_SCHEMA))
    gap = store.latest("TPEX_INDEX", on_or_before=days[1])
    assert (gap["close"], gap["previous_close"], gap["change"], gap["change_pct"]) == (110.0, None, None, None)
    assert store.latest("TPEX_INDEX")["change"] == 1.0

    # A plain weekend is not a missing session.
    store.write(pl.DataFrame({
        **{name: [None] for name in _SCHEMA},
        "symbol": ["TPEX_INDEX"], "date": [date(2026, 10, 19)], "close": [101.0],
    }, schema=_SCHEMA))
    assert store.latest("TPEX_INDEX", on_or_before=date(2026, 10, 19))["change"] == 1.0


def test_quant_metadata_comes_from_the_frozen_run(mock_daily_brief_service: TaiwanDailyBriefService):
    snapshot = {
        "model": {"model_id": "tw-eod-momentum", "version": "v0"},
        "ranking_universe": [f"{i:04d}.TWSE" for i in range(1234)],
        "signals": [{"symbol": "6213.TWSE", "name": "聯茂", "score": 0.986}],
    }

    class _Ledger:
        def list_runs(self, limit=30, *, on_or_before=None):
            assert on_or_before == "2026-08-03"
            return [{"model_key": "old-key", "session": "2026-08-03"}, {"model_key": "new-key", "session": "2026-08-02"}]

        def read_run(self, key, session, **kwargs):
            assert key == "old-key"
            return {"snapshot": snapshot}

    with patch("app.taiwan.daily_brief_service.LiveLedger", _Ledger):
        brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    [item] = brief.candidates.new_top10
    assert (item.symbol, item.score_model, item.ranked_universe, item.score_session) == (
        "6213.TWSE", "tw-eod-momentum v0", 1234, "2026-08-03")


def test_new_quant_picks_are_listed_in_rank_order(mock_daily_brief_service):
    snapshot = {"model": {"model_id": "m", "version": "v1"}, "ranking_universe": [],
                "signals": [{"symbol": f"{code}.TWSE", "score": 0.9, "rank": rank}
                            for code, rank in (("1101", 3), ("2317", 1), ("2330", 2))]}

    class Ledger:
        def list_runs(self, limit=30, *, on_or_before=None):
            return [{"model_key": "m", "session": "2026-08-03"}]

        def read_run(self, key, session, **kwargs):
            return {"snapshot": snapshot}

    with patch("app.taiwan.daily_brief_service.LiveLedger", Ledger):
        brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    assert [item.symbol for item in brief.candidates.new_top10] == ["2317.TWSE", "2330.TWSE", "1101.TWSE"]


def test_dropped_quant_score_keeps_its_original_snapshot_metadata(mock_daily_brief_service):
    snapshots = {
        "2026-08-03": {"model": {"model_id": "m", "version": "v1"},
                       "ranking_universe": ["2330.TWSE", "2317.TWSE"],
                       "signals": [{"symbol": "2330.TWSE", "score": 0.9}]},
        "2026-07-31": {"model": {"model_id": "m", "version": "v1"},
                       "ranking_universe": ["2317.TWSE"],
                       "signals": [{"symbol": "2317.TWSE", "score": 0.8}]},
    }

    class Ledger:
        def list_runs(self, limit=30, *, on_or_before=None):
            assert on_or_before == "2026-08-03"
            return [{"model_key": "m", "session": day} for day in snapshots]

        def read_run(self, key, session):
            return {"snapshot": snapshots[session]}

    with patch("app.taiwan.daily_brief_service.LiveLedger", Ledger):
        brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    [dropped] = brief.candidates.dropped_top10
    assert (dropped.symbol, dropped.quant_score, dropped.score_session, dropped.ranked_universe) == (
        "2317.TWSE", 0.8, "2026-07-31", 1)


def test_brief_before_earliest_data_does_not_use_future_prices(mock_daily_brief_service):
    with (
        patch.object(mock_daily_brief_service.daily_store, "available_dates", return_value=[date(2026, 8, 3)]),
        pytest.raises(LookupError, match="指定日期以前"),
    ):
        mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 7, 31))


def test_brief_missing_historical_data_returns_404(mock_daily_brief_service):
    with (
        patch("app.taiwan.daily_brief_service.get_daily_brief_service", return_value=mock_daily_brief_service),
        patch.object(mock_daily_brief_service.daily_store, "available_dates", return_value=[date(2026, 8, 3)]),
    ):
        client = TestClient(app, client=("127.0.0.1", 12345))
        assert client.get("/api/taiwan/daily-brief?target_date=2026-07-31").status_code == 404
        assert client.post("/api/taiwan/daily-brief", json={"target_date": "2026-07-31"}).status_code == 404


@pytest.mark.parametrize("available_count,expected_status", [(0, "unavailable"), (1, "partial"), (3, "available")])
def test_brief_news_is_cache_only_and_reports_coverage(mock_daily_brief_service, available_count, expected_status):
    symbols = ["2330.TWSE", "2454.TWSE", "8069.TPEX"]

    class Ledger:
        def list_runs(self, **kwargs):
            return [{"model_key": "test", "session": "2026-08-03"}]

        def read_run(self, *args):
            return {"snapshot": {"signals": [{"symbol": symbol} for symbol in symbols]}}

    calls = []
    sentiment = Mock(return_value=SimpleNamespace(sentiment_label="中性", summary="測試快取"))

    def news(symbol, limit=15, **kwargs):
        calls.append((symbol, kwargs))
        available = symbols.index(symbol) < available_count
        item = SimpleNamespace(model_dump=lambda: {"title": "Cached news", "symbol": symbol})
        return SimpleNamespace(status="available" if available else "unavailable", items=[item] if available else [])

    with (
        patch("app.taiwan.daily_brief_service.LiveLedger", Ledger),
        patch("app.taiwan.daily_brief_service.get_market_sentiment_service", return_value=SimpleNamespace(get_market_sentiment=sentiment)),
        patch("app.taiwan.daily_brief_service.get_news_service", return_value=SimpleNamespace(get_recent_news=news)),
    ):
        brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    assert calls == [(symbol, {"allow_fetch": False}) for symbol in symbols]
    sentiment.assert_called_once_with(date(2026, 8, 3), allow_fetch=False)
    assert brief.news.status == expected_status
    assert brief.news.missing_symbols == symbols[available_count:]
    assert len(brief.news.items) == available_count
    if available_count < 3:
        assert "快取" in brief.news.status_message


def test_legacy_brief_news_keeps_unknown_availability():
    from app.taiwan.daily_brief_models import NewsFactBrief

    assert NewsFactBrief.model_validate({"items": []}).status == "unknown"


@pytest.mark.parametrize("cache_state", ["missing", "expired", "partial", "available"])
def test_full_brief_build_never_fetches_upstream_and_keeps_unknown_risk(
    mock_daily_brief_service, taiwan_data_env, monkeypatch, tmp_path, cache_state,
):
    from datetime import UTC, datetime

    from app.taiwan.events_service import MarketEvent, TaiwanEventService
    from app.taiwan.finmind_cache import FinMindCache
    from app.taiwan.market_sentiment_service import TaiwanMarketSentimentService
    from app.taiwan.news_service import TaiwanNewsService

    blocked = Mock(side_effect=AssertionError("page assembly must not perform upstream HTTP"))
    monkeypatch.setattr("app.taiwan.events_service.fetch_json", blocked)
    monkeypatch.setattr("app.taiwan.providers.finmind_provider.FinMindAdapter.fetch_dataset", blocked)
    # Also catches accidental provider calls outside those known adapters.
    monkeypatch.setattr("socket.socket.connect", blocked)
    event_svc = TaiwanEventService()
    event = MarketEvent(
        id="test-risk", symbol="2330.TWSE", code="2330", name="台積電", exchange="TWSE",
        event_date=str(taiwan_data_env["target"]), event_type="suspended_trading",
        event_type_label="暫停交易", severity="risk", title="測試暫停交易", summary="測試",
        source="test", retrieved_at=datetime.now(UTC).isoformat(),
    )
    if cache_state != "missing":
        age = 7200 if cache_state == "expired" else 0
        event_svc._memory_cache["official"] = (datetime.now(UTC).timestamp() - age, [event])
        event_svc.last_status = "partial" if cache_state == "partial" else "available"
    cached_read = Mock(wraps=event_svc.get_cached_regulatory_snapshot)
    monkeypatch.setattr(event_svc, "get_cached_regulatory_snapshot", cached_read)
    cache = FinMindCache(tmp_path / "finmind")
    monkeypatch.setattr("app.taiwan.daily_brief_service.get_event_service", lambda: event_svc)
    monkeypatch.setattr("app.taiwan.daily_brief_service.get_news_service", lambda: TaiwanNewsService(finmind_cache=cache))
    monkeypatch.setattr("app.taiwan.daily_brief_service.get_market_sentiment_service", lambda: TaiwanMarketSentimentService(finmind_cache=cache))

    class Ledger:
        def list_runs(self, **kwargs):
            return [{"model_key": "test", "session": str(taiwan_data_env["target"])}]

        def read_run(self, *args):
            return {"snapshot": {"signals": [{"symbol": "2330.TWSE"}]}}

    monkeypatch.setattr("app.taiwan.daily_brief_service.LiveLedger", Ledger)
    mock_daily_brief_service.daily_store = TaiwanDailyStore()
    brief = mock_daily_brief_service.build_deterministic_brief(
        target_date=taiwan_data_env["target"],
        portfolio_holdings=[{"symbol": "2330.TWSE", "name": "台積電", "shares": 1000, "average_cost": 100}],
    )
    blocked.assert_not_called()
    cached_read.assert_called_once_with()
    expected = cache_state if cache_state in {"available", "partial"} else "unavailable"
    assert brief.events.status == expected
    holding_events = brief.portfolio.biggest_movers[0].events
    if expected != "available":
        assert "官方事件資料不足，風險未確認" in holding_events
        assert "無法確認完整風險" in brief.events.status_message
    if expected in {"available", "partial"}:
        assert "暫停交易" in holding_events
        assert len(brief.events.risk_events) == 1
        assert brief.events.fetched_at is not None
    else:
        assert brief.events.risk_events == []
        assert brief.events.fetched_at is None
    assert brief.news.status == "unavailable"



def _legacy_percentage_brief() -> DeterministicDailyBrief:
    return DeterministicDailyBrief.model_validate({
        "brief_date": "2026-08-28", "generated_at": "2026-08-28T14:30:00Z",
        "market": {
            "trade_date": "2026-08-28", "taiex_change_pct": 1.2,
            "strongest_sectors": [{"industry": "正報酬", "change_pct": 0.02, "advance_ratio": 0.75}],
            "weakest_sectors": [{"industry": "負報酬", "change_pct": -0.1}, {"industry": "未知", "change_pct": None}],
        },
        "portfolio": {"biggest_movers": [{"symbol": "2330.TWSE", "change_pct": 4.5}]},
        "watchlist": {},
        "candidates": {
            "new_top10": [{"symbol": "2330.TWSE", "name": "台積電", "reason_type": "new_top10", "source_name": "quant", "change_pct": 1.8}],
            "strategy_matches": [
                {"symbol": symbol, "name": symbol, "reason_type": "strategy_match", "source_name": "test", "change_pct": pct}
                for symbol, pct in [("2330.TWSE", -0.1), ("2454.TWSE", None), ("2881.TWSE", 0.0)]
            ],
        },
        "events": {}, "news": {},
    })


def test_daily_brief_converts_sector_and_strategy_ratios_at_boundary(mock_daily_brief_service, monkeypatch):
    monkeypatch.setattr(
        "app.taiwan.daily_brief_service.TaiwanIndustryIntelligenceService.get_snapshot",
        lambda *args: SimpleNamespace(industries=[
            SimpleNamespace(industry=name, average_change_pct=pct, turnover=100.0, advance_ratio=0.75)
            for name, pct in [("正報酬", 0.02), ("負報酬", -0.1), ("零報酬", 0.0)]
        ]),
    )
    monkeypatch.setattr(
        "app.taiwan.daily_brief_service.get_screener_strategy_store",
        lambda: SimpleNamespace(list_strategies=lambda: [SimpleNamespace(name="test", conditions={})]),
    )
    monkeypatch.setattr(
        "app.taiwan.daily_brief_service.TaiwanScreenerService.run",
        lambda *args: SimpleNamespace(items=[
            SimpleNamespace(symbol=symbol, name=symbol, change_pct=pct, close=100.0, quant_score=None, rank=None, match_reasons=[])
            for symbol, pct in [("2330.TWSE", -0.1), ("2454.TWSE", None), ("2881.TWSE", 0.0)]
        ]),
    )
    brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 28))
    assert brief.schema_version == 2
    assert [s.change_pct for s in brief.market.strongest_sectors] == [2.0, 0.0, -10.0]
    assert [s.change_pct for s in brief.market.weakest_sectors] == [2.0, 0.0, -10.0]
    assert [s.advance_ratio for s in brief.market.strongest_sectors] == [0.75] * 3
    assert [c.change_pct for c in brief.candidates.strategy_matches] == [-10.0, None, 0.0]


def test_legacy_history_units_are_view_only_and_append_preserves_old_record(mock_daily_brief_service):
    svc = mock_daily_brief_service
    legacy = _legacy_percentage_brief()
    old_record = {
        "brief_id": "legacy", "brief_date": legacy.brief_date, "generated_at": legacy.generated_at,
        "data_as_of": legacy.brief_date, "structured_brief": legacy.model_dump(exclude={"schema_version"}),
        "ai_summary": {
            "section_a_market": "原始 AI 文字保留", "section_b_key_changes": [], "section_c_portfolio": "",
            "section_d_watchlist": "", "section_e_candidates": "", "section_f_risks": "", "section_g_tracking": "",
        },
        "private_future_field": {"preserve": True},
    }
    svc.path.parent.mkdir(parents=True, exist_ok=True)
    svc.path.write_text(json.dumps([old_record], ensure_ascii=False), encoding="utf-8")
    original_bytes = svc.path.read_bytes()
    listed = svc.list_saved_briefs()[0]
    viewed = svc.get_saved_brief("legacy")
    assert viewed is not None
    assert listed.model_dump() == viewed.model_dump()
    normalized = viewed.structured_brief
    assert normalized.schema_version == 2
    assert viewed.legacy_unit_normalized is True
    assert normalized.market.strongest_sectors[0].change_pct == 2.0
    assert [s.change_pct for s in normalized.market.weakest_sectors] == [-10.0, None]
    assert normalized.market.strongest_sectors[0].advance_ratio == 0.75
    assert [c.change_pct for c in normalized.candidates.strategy_matches] == [-10.0, None, 0.0]
    assert normalized.market.taiex_change_pct == 1.2
    assert normalized.portfolio.biggest_movers[0].change_pct == 4.5
    assert normalized.candidates.new_top10[0].change_pct == 1.8
    assert viewed.ai_summary.section_a_market == "原始 AI 文字保留"
    assert svc.path.read_bytes() == original_bytes

    # Appending a new v2 brief must not serialize model defaults or changed units into old records.
    saved = svc.save_brief(normalized)
    records = json.loads(svc.path.read_text(encoding="utf-8"))
    assert records[0] == old_record
    assert records[1]["structured_brief"]["schema_version"] == 2
    assert records[1]["structured_brief"]["candidates"]["strategy_matches"][0]["change_pct"] == -10.0
    assert svc.get_saved_brief(saved.brief_id).structured_brief.candidates.strategy_matches[0].change_pct == -10.0
    assert svc.get_saved_brief("legacy").structured_brief.candidates.strategy_matches[0].change_pct == -10.0


@pytest.mark.asyncio
async def test_daily_brief_ai_uses_normalized_percentage_points_without_mutating_legacy(mock_daily_brief_service):
    brief = _legacy_percentage_brief()
    response = json.dumps({
        "section_a_market": "測試", "section_b_key_changes": [], "section_c_portfolio": "",
        "section_d_watchlist": "", "section_e_candidates": "", "section_f_risks": "", "section_g_tracking": "",
    })
    with patch("app.taiwan.daily_brief_service.generate_ai_text", new_callable=AsyncMock, return_value=response) as generate:
        await mock_daily_brief_service.generate_ai_summary(brief, config_snapshot=Mock())
    messages = generate.await_args.args[0]
    assert "百分點" in messages[0]["content"]
    payload = json.loads(messages[1]["content"].split("```json\n", 1)[1].rsplit("\n```", 1)[0])
    assert payload["schema_version"] == 2
    assert payload["market"]["strongest_sectors"][0]["change_pct"] == 2.0
    assert payload["candidates"]["strategy_matches"][0]["change_pct"] == -10.0
    assert brief.schema_version == 1
    assert brief.candidates.strategy_matches[0].change_pct == -0.1
    saved = mock_daily_brief_service.save_brief(brief)
    assert saved.structured_brief.candidates.strategy_matches[0].change_pct == -10.0
    assert saved.legacy_unit_normalized is True



def test_malformed_legacy_history_keeps_read_fallback_and_is_not_rewritten(mock_daily_brief_service):
    svc = mock_daily_brief_service
    svc.path.parent.mkdir(parents=True, exist_ok=True)
    svc.path.write_text('[{"brief_id": "invalid"}]', encoding="utf-8")
    before = svc.path.read_bytes()
    assert svc.list_saved_briefs() == []
    assert svc.get_saved_brief("invalid") is None
    assert svc.path.read_bytes() == before


@pytest.mark.parametrize("method", ["get", "post"])
@pytest.mark.parametrize("preview", [False, True])
def test_daily_brief_api_defaults_to_full_and_preview_skips_strategy(
    mock_daily_brief_service, monkeypatch, method, preview,
):
    from app.taiwan import daily_brief_service as module

    run = Mock(return_value=SimpleNamespace(items=[]))
    screener = Mock(return_value=SimpleNamespace(run=run))
    monkeypatch.setattr(module, "TaiwanScreenerService", screener)
    monkeypatch.setattr(module, "get_screener_strategy_store", lambda: SimpleNamespace(
        list_strategies=lambda: [SimpleNamespace(conditions={}, name="test")],
    ))
    monkeypatch.setattr(module, "get_daily_brief_service", lambda: mock_daily_brief_service)
    client = TestClient(app, client=("127.0.0.1", 12345))
    data = {"target_date": "2026-08-03"}
    if preview:
        data["include_strategy_matches"] = False
    response = client.get("/api/taiwan/daily-brief", params=data) if method == "get" else client.post("/api/taiwan/daily-brief", json=data)
    assert response.status_code == 200
    result = response.json()
    assert result["schema_version"] == 2
    assert result["market"]["trade_date"] == "2026-08-03"
    assert result["candidates"]["strategy_status"] == ("not_requested" if preview else "available")
    assert run.call_count == (0 if preview else 1)
    assert screener.call_count == (0 if preview else 1)


def test_failed_strategy_preserves_brief_with_partial_ai_evidence(mock_daily_brief_service, monkeypatch):
    from app.taiwan import daily_brief_service as module

    monkeypatch.setattr(module, "get_screener_strategy_store", lambda: SimpleNamespace(
        list_strategies=lambda: [SimpleNamespace(conditions={}, name="test")],
    ))
    monkeypatch.setattr(module, "TaiwanScreenerService", lambda: SimpleNamespace(run=Mock(side_effect=RuntimeError("offline"))))
    brief = mock_daily_brief_service.build_deterministic_brief(target_date=date(2026, 8, 3))
    assert brief.candidates.strategy_status == "unavailable"
    assert "其他已就緒資料" in brief.candidates.strategy_status_message
    assert brief.market.trade_date == "2026-08-03"
    saved = mock_daily_brief_service.save_brief(brief)
    assert saved.structured_brief.candidates.strategy_status == "unavailable"
