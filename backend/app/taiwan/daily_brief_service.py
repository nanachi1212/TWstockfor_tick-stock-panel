"""Taiwan Daily Brief Service (A12).

Orchestrates:
1. Deterministic evidence collation (Market, Portfolio, Watchlist, Candidates, Events, News).
2. Explicit, user-triggered AI synthesis with strict 7-section schema (A through G).
3. Secure local persistence in user_data/taiwan_daily_briefs.json.

Strict Constraints:
- AI is NEVER called automatically in the background.
- Zero web crawling or synthetic content.
- Preserves missing data as None, never 0.
- Strict No-Recommendation policy: No buy/sell orders, no target prices.
"""
from __future__ import annotations

import json
import logging
import shutil
import threading
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from app.config import settings
from app.services import watchlist
from app.services.ai_json import _extract_json_object
from app.services.ai_provider import (
    AIProviderConfigSnapshot,
    generate_ai_text,
    generate_structured_ai_text,
    snapshot_ai_provider_config,
)
from app.taiwan.daily_brief_models import (
    CandidateFactBrief,
    CandidateItem,
    DailyBriefAISummary,
    DeterministicDailyBrief,
    EventFactBrief,
    MarketFactBrief,
    NewsFactBrief,
    PortfolioFactBrief,
    PortfolioHoldingItem,
    SavedDailyBrief,
    SectorSummaryItem,
    WatchlistFactBrief,
    WatchlistFactItem,
)
from app.taiwan.daily_store import TaiwanDailyStore
from app.taiwan.events_service import get_event_service
from app.taiwan.evidence_units import LOTS_NOTE, TWD_100M_NOTE, shares_to_lots, twd_to_100m
from app.taiwan.industry_intelligence import TaiwanIndustryIntelligenceService
from app.taiwan.market_intelligence import TaiwanMarketIntelligenceService
from app.taiwan.market_sentiment_service import get_market_sentiment_service
from app.taiwan.news_service import get_news_service
from app.taiwan.quant.live_store import LiveLedger
from app.taiwan.realtime.calendar import TaiwanTradingCalendar, taipei_now, taipei_today
from app.taiwan.screener import TaiwanScreenerRequest, TaiwanScreenerService
from app.taiwan.screener_strategy_store import get_screener_strategy_store

logger = logging.getLogger(__name__)


def _storage_path() -> Path:
    p = settings.data_dir / "user_data" / "taiwan_daily_briefs.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# The percentile is taken over the run's eligible ranking universe (after liquidity, warm-up,
# adjustment and session-completeness filters), not the whole market; ranked_universe is its size.
LIVE_SCORE_SCALE = "0~1 百分位排名，只在 Live Quant 合格排名池內比較（1 = 池內最高；不是全市場；凍結排名快照，不是即時重算）"
SCREENER_SCORE_SCALE = "0~100（Live Quant 合格排名池內的百分位排名 ×100；98.6 = 約池內前 1.4%，不是全市場；凍結排名快照）"


def _normalize_percentage_units(brief: DeterministicDailyBrief) -> DeterministicDailyBrief:
    """Convert only known legacy ratio fields, once, without mutating the source."""
    if brief.schema_version == 2:
        return brief
    normalized = brief.model_copy(deep=True)
    for sector in normalized.market.strongest_sectors + normalized.market.weakest_sectors:
        if sector.change_pct is not None:
            sector.change_pct *= 100
    for candidate in normalized.candidates.strategy_matches:
        if candidate.change_pct is not None:
            candidate.change_pct *= 100
    normalized.schema_version = 2
    return normalized


def _prompt_facts(brief: DeterministicDailyBrief) -> dict[str, Any]:
    """Brief as sent to the AI: share counts in lots and turnover in 億元, converted here and not by the model."""
    facts = brief.model_dump()
    market = facts["market"]
    for field in ("foreign_net", "investment_trust_net", "dealer_net", "total_institutional_net"):
        market[field] = shares_to_lots(market[field])
    market["institutional_unit"] = "lots"
    market["institutional_scope"] = "上市＋上櫃逐檔法人買賣超股數加總（已換算成張，不是金額；不是交易所公布的金額統計）"
    market["total_turnover"] = twd_to_100m(market["total_turnover"])
    market["units"] = f"total_turnover {TWD_100M_NOTE}；四個法人買賣超欄位{LOTS_NOTE}。"
    for items in (facts["watchlist"]["quant_leaders"], facts["watchlist"]["unusual_volume"]):
        for item in items:
            item["volume"] = shares_to_lots(item["volume"])
    facts["watchlist"]["units"] = f"volume {LOTS_NOTE}。"
    return facts


def _saved_brief_view(entry: SavedDailyBrief) -> SavedDailyBrief:
    if entry.structured_brief.schema_version == 2:
        return entry
    return entry.model_copy(update={
        "structured_brief": _normalize_percentage_units(entry.structured_brief),
        "legacy_unit_normalized": True,
    })


class TaiwanDailyBriefService:
    """Collates deterministic daily evidence and triggers on-demand AI interpretation."""

    def __init__(
        self,
        path: Path | None = None,
        daily_store: TaiwanDailyStore | None = None,
    ) -> None:
        self.path = path or _storage_path()
        self.daily_store = daily_store or TaiwanDailyStore()
        self.calendar = TaiwanTradingCalendar()
        self._lock = threading.Lock()

    def _read_saved_brief_records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return raw
        except Exception as e:
            logger.warning("Failed to load saved daily briefs from %s: %s", self.path, e)
        return []

    def _read_saved_briefs_raw(self) -> list[SavedDailyBrief]:
        try:
            return [SavedDailyBrief(**item) for item in self._read_saved_brief_records()]
        except Exception as e:
            logger.warning("Failed to parse saved daily briefs from %s: %s", self.path, e)
            return []

    def _save_briefs_raw(self, records: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            # 讀不出來的舊檔會被當成空清單再整檔覆寫; 覆寫前先留一份, 歷史摘要才救得回來。
            try:
                readable = isinstance(json.loads(self.path.read_text(encoding="utf-8")), list)
            except Exception:
                readable = False
            if not readable:
                shutil.copy2(self.path, self.path.with_name(self.path.name + ".corrupt"))
        temp_path = self.path.with_suffix(".tmp")
        temp_path.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(self.path)

    # ── Deterministic Layer ─────────────────────────────────────────

    def build_deterministic_brief(
        self,
        target_date: date | None = None,
        portfolio_holdings: list[dict[str, Any]] | None = None,
        *,
        include_strategy_matches: bool = True,
    ) -> DeterministicDailyBrief:
        """Assemble structured, factual brief across all existing modules."""
        trade_d = target_date or taipei_today()
        # Find latest available date in store if target_date is not populated
        avail_dates = self.daily_store.available_dates()
        effective_date = trade_d
        if avail_dates and trade_d not in avail_dates:
            prior = [d for d in avail_dates if d <= trade_d]
            if prior:
                effective_date = prior[-1]
            elif avail_dates:
                raise LookupError("指定日期以前沒有日 K 資料，無法產生每日摘要")

        now_iso = datetime.now(UTC).isoformat()

        # 1. Market Overview & Intelligence
        market_intel_svc = TaiwanMarketIntelligenceService(daily_store=self.daily_store, calendar=self.calendar)
        market_snap = market_intel_svc.get_snapshot(effective_date)

        sentiment_svc = get_market_sentiment_service()
        try:
            sentiment_resp = sentiment_svc.get_market_sentiment(effective_date, allow_fetch=False)
            sentiment_label = sentiment_resp.sentiment_label
            sentiment_desc = sentiment_resp.summary
        except Exception as e:
            logger.debug("Market sentiment lookup failed: %s", e)
            sentiment_label = "無資料"  # a failed lookup must not read as a neutral market
            sentiment_desc = "市場情緒暫無資料"

        industry_svc = TaiwanIndustryIntelligenceService(daily_store=self.daily_store, calendar=self.calendar)
        ind_snap = industry_svc.get_snapshot(effective_date)

        sorted_by_change = sorted(
            [i for i in ind_snap.industries if i.average_change_pct is not None],
            key=lambda x: x.average_change_pct or 0.0,
            reverse=True,
        )
        strong_sec = [
            SectorSummaryItem(
                industry=s.industry,
                change_pct=s.average_change_pct * 100 if s.average_change_pct is not None else None,
                turnover=s.turnover,
                advance_ratio=s.advance_ratio,
            )
            for s in sorted_by_change[:3]
        ]
        weak_sec = [
            SectorSummaryItem(
                industry=s.industry,
                change_pct=s.average_change_pct * 100 if s.average_change_pct is not None else None,
                turnover=s.turnover,
                advance_ratio=s.advance_ratio,
            )
            for s in sorted_by_change[-3:]
        ]

        taiex_obj = market_snap.indexes.taiex if market_snap.indexes else None
        inst_obj = market_snap.institutional

        taiex_as_of = getattr(taiex_obj, "trade_date", None) if taiex_obj else None
        market_fact = MarketFactBrief(
            trade_date=str(effective_date),
            taiex_as_of=taiex_as_of,
            taiex_stale=(taiex_as_of[:10] != str(effective_date)) if taiex_as_of else None,
            taiex_close=taiex_obj.close if taiex_obj else None,
            taiex_change=taiex_obj.change if taiex_obj else None,
            taiex_change_pct=(
                taiex_obj.change_pct * 100
                if taiex_obj and taiex_obj.change_pct is not None
                else None
            ),
            advance_count=market_snap.by_instrument.stock.advance_count,
            decline_count=market_snap.by_instrument.stock.decline_count,
            flat_count=market_snap.by_instrument.stock.flat_count,
            upper_limit_count=market_snap.by_instrument.stock.upper_limit_count,
            lower_limit_count=market_snap.by_instrument.stock.lower_limit_count,
            total_turnover=market_snap.market_totals.turnover,
            foreign_net=inst_obj.foreign_net if inst_obj else None,
            investment_trust_net=inst_obj.investment_trust_net if inst_obj else None,
            dealer_net=inst_obj.dealer_net if inst_obj else None,
            total_institutional_net=inst_obj.total_net if inst_obj else None,
            institutional_as_of=getattr(inst_obj, "trade_date", None) if inst_obj else None,
            institutional_row_count=int(getattr(inst_obj, "row_count", 0) or 0) if inst_obj else 0,
            institutional_stale=(
                str(inst_obj.trade_date)[:10] != str(effective_date)
                if inst_obj and getattr(inst_obj, "trade_date", None)
                else None
            ),
            sentiment_label=sentiment_label,
            sentiment_description=sentiment_desc,
            strongest_sectors=strong_sec,
            weakest_sectors=weak_sec,
        )

        # 2. Portfolio Fact Layer
        event_svc = get_event_service()
        event_snapshot, event_status, events_fetched_at = event_svc.get_cached_regulatory_snapshot()
        event_message = None
        if event_status != "available":
            event_message = "官方事件快取缺漏、過期或來源不完整，無法確認完整風險；可至事件中心重新整理。"
        port_items: list[PortfolioHoldingItem] = []
        if portfolio_holdings:
            port_syms = [h.get("symbol", "") for h in portfolio_holdings if h.get("symbol")]
            port_df = self.daily_store.read_range(port_syms, effective_date, effective_date)
            quote_map = {r["symbol"]: r for r in port_df.to_dicts()} if not port_df.is_empty() else {}

            for h in portfolio_holdings:
                sym = h.get("symbol", "")
                if not sym:
                    continue
                q = quote_map.get(sym, {})
                c_val = q.get("close")
                risk_status = event_svc.check_symbol_risk_status(sym, target_date=effective_date, events=event_snapshot)
                events_list = ["官方事件資料不足，風險未確認"] if event_status != "available" else []
                if risk_status.get("is_disposition"):
                    events_list.append("處置股票")
                if risk_status.get("is_warning"):
                    events_list.append("注意股票")
                if risk_status.get("is_suspended"):
                    events_list.append("暫停交易")

                average_cost = float(h.get("average_cost", 0.0))
                close = float(c_val) if c_val is not None else None
                return_pct = (
                    (close / average_cost - 1) * 100
                    if close is not None and average_cost > 0
                    else None
                )
                port_items.append(
                    PortfolioHoldingItem(
                        symbol=sym,
                        name=h.get("name", sym),
                        shares=int(h.get("shares", 0)),
                        average_cost=average_cost,
                        close=close,
                        change_pct=return_pct,
                        events=events_list,
                    )
                )

        # Sort biggest movers
        port_items.sort(key=lambda x: abs(x.change_pct or 0.0), reverse=True)
        port_fact = PortfolioFactBrief(
            status="unavailable" if portfolio_holdings is None else "available" if port_items else "empty",
            holdings_count=len(port_items),
            biggest_movers=port_items[:5],
        )

        # 3. Watchlist Fact Layer
        watch_entries = watchlist.list_symbols()
        watch_syms = [w.get("symbol", "") for w in watch_entries if w.get("symbol")]
        watch_items: list[WatchlistFactItem] = []
        if watch_syms:
            watch_df = self.daily_store.read_range(watch_syms, effective_date, effective_date)
            w_quote_map = {r["symbol"]: r for r in watch_df.to_dicts()} if not watch_df.is_empty() else {}
            for w_entry in watch_entries:
                sym = w_entry.get("symbol", "")
                if not sym:
                    continue
                q = w_quote_map.get(sym, {})
                c_val = q.get("close")
                vol_val = q.get("volume")
                watch_items.append(
                    WatchlistFactItem(
                        symbol=sym,
                        name=w_entry.get("name", sym),
                        close=float(c_val) if c_val is not None else None,
                        volume=float(vol_val) if vol_val is not None else None,
                    )
                )

        watchlist_fact = WatchlistFactBrief(
            items_count=len(watch_items),
            quant_leaders=watch_items[:5],
            unusual_volume=[w for w in watch_items if (w.volume or 0) > 1_000_000][:5],
        )

        # 4. Candidates Layer (Live Quant Top 10 + Strategy Matches)
        new_top10: list[CandidateItem] = []
        dropped_top10: list[CandidateItem] = []
        # Live signal scores are a 0-1 cross-sectional percentile rank of one frozen, audited
        # run; the screener shows the same number x100. Say so, or "98.6" reads as a grade.
        quant_meta: dict[str, Any] = {"score_frozen": True}
        live_quant_status = "no_run"
        try:
            ledger = LiveLedger()
            runs = ledger.list_runs(limit=100, on_or_before=effective_date.isoformat())
            if len(runs) >= 1:
                live_quant_status = "available"
                # Scores, model and ranking population all come from the same frozen run.
                cur_key, cur_run_session = runs[0].get("model_key"), runs[0].get("session")
                cur_snap = (ledger.read_run(cur_key, cur_run_session) or {}).get("snapshot") or {}
                run_model = cur_snap.get("model") or {}
                ranking_universe = cur_snap.get("ranking_universe")
                quant_meta.update(
                    score_session=cur_run_session,
                    score_model=" ".join(str(v) for v in (run_model.get("model_id"), run_model.get("version")) if v) or None,
                    ranked_universe=len(ranking_universe) if isinstance(ranking_universe, list) else None,
                )
                # The ledger stores records in canonical order, not in rank order.
                cur_signals = sorted(cur_snap.get("signals") or [], key=lambda s: s.get("rank") or 0)
                cur_top10 = cur_signals[:10]
                cur_syms = {s["symbol"] for s in cur_top10}

                prev_syms: set[str] = set()
                prev_run = next((r for r in runs[1:] if r.get("model_key") == cur_key), None)
                if prev_run:
                    prev_snap = (ledger.read_run(cur_key, prev_run["session"]) or {}).get("snapshot") or {}
                    prev_top10 = (prev_snap.get("signals") or [])[:10]
                    prev_syms = {s["symbol"] for s in prev_top10}
                    prev_model = prev_snap.get("model") or {}
                    prev_universe = prev_snap.get("ranking_universe")
                    prev_meta = {
                        "score_frozen": True,
                        "score_session": prev_run["session"],
                        "score_model": " ".join(str(v) for v in (prev_model.get("model_id"), prev_model.get("version")) if v) or None,
                        "ranked_universe": len(prev_universe) if isinstance(prev_universe, list) else None,
                    }

                # New to top 10
                for rank, s in enumerate(cur_top10, start=1):
                    sym = s.get("symbol", "")
                    if sym not in prev_syms:
                        new_top10.append(
                            CandidateItem(
                                symbol=sym,
                                name=s.get("name", sym),
                                reason_type="new_top10",
                                source_name="Live Quant Top 10 (新入選)",
                                quant_score=s.get("score"),
                                rank=rank,
                                score_scale=LIVE_SCORE_SCALE,
                                **quant_meta,
                            )
                        )

                # Dropped from top 10
                if prev_syms:
                    for s in prev_top10:
                        sym = s.get("symbol", "")
                        if sym not in cur_syms:
                            dropped_top10.append(
                                CandidateItem(
                                    symbol=sym,
                                    name=s.get("name", sym),
                                    reason_type="dropped_top10",
                                    source_name="Live Quant Top 10 (掉出)",
                                    quant_score=s.get("score"),
                                    score_scale=LIVE_SCORE_SCALE,
                                    **prev_meta,
                                )
                            )

        except Exception as exc:
            logger.warning("Daily brief live quant unavailable: %s", type(exc).__name__)
            live_quant_status = "unavailable"
            new_top10, dropped_top10 = [], []

        # Strategy matches via preset screener
        strategy_matches: list[CandidateItem] = []
        strategy_status = "available" if include_strategy_matches else "not_requested"
        strategy_message = None if include_strategy_matches else "策略候選尚未載入。"
        try:
            if not include_strategy_matches:
                strats = []
            else:
                strats = get_screener_strategy_store().list_strategies()
            if strats:
                screener_svc = TaiwanScreenerService()
                target_strat = strats[0]
                conds = target_strat.conditions
                req = TaiwanScreenerRequest(**conds, page=1, page_size=5)
                res = screener_svc.run(req)
                for item in res.items:
                    strategy_matches.append(
                        CandidateItem(
                            symbol=item.symbol,
                            name=item.name,
                            reason_type="strategy_match",
                            source_name=target_strat.name,
                            quant_score=item.quant_score,
                            rank=item.rank if hasattr(item, "rank") else 1,
                            close=item.close,
                            change_pct=item.change_pct * 100 if item.change_pct is not None else None,
                            match_reasons=item.match_reasons,
                            score_scale=SCREENER_SCORE_SCALE if item.quant_score is not None else None,
                            **quant_meta,
                        )
                    )

        except Exception as exc:
            logger.warning("Daily brief strategy matching unavailable: %s", type(exc).__name__)
            strategy_status = "unavailable"
            strategy_message = "策略候選載入失敗；可先使用其他已就緒資料分析。"

        candidate_fact = CandidateFactBrief(
            new_top10=new_top10,
            dropped_top10=dropped_top10,
            strategy_matches=strategy_matches,
            strategy_status=strategy_status, strategy_status_message=strategy_message,
            live_quant_status=live_quant_status,
        )

        # 5. Events Layer
        all_events = event_svc.get_events(scope="all", limit=20, events=event_snapshot)
        risk_evs = [e.model_dump() for e in all_events if getattr(e, "severity", None) == "risk"]
        attention_evs = [
            e.model_dump() for e in all_events if getattr(e, "severity", None) in ("attention", "info")
        ][:15]

        event_fact = EventFactBrief(
            risk_events=risk_evs,
            attention_events=attention_evs,
            status=event_status, fetched_at=events_fetched_at, status_message=event_message,
        )

        # Page reads use cached news only; dedicated news refresh owns upstream I/O.
        relevant_news: list[dict[str, Any]] = []
        missing_news: list[str] = []
        news_svc = get_news_service()
        lookup_syms = list(dict.fromkeys(c.symbol for c in new_top10 + strategy_matches))[:3]
        for sym in lookup_syms:
            try:
                resp = news_svc.get_recent_news(sym, limit=2, allow_fetch=False)
                if resp.status != "available":
                    missing_news.append(sym)
                relevant_news.extend(item.model_dump() for item in resp.items)
            except Exception:
                missing_news.append(sym)

        news_status = "available"
        news_message = None
        if not lookup_syms:
            news_status, news_message = "not_requested", "今日沒有需查詢新聞的候選標的。"
        elif missing_news:
            news_status = "unavailable" if len(missing_news) == len(lookup_syms) else "partial"
            news_message = "新聞僅使用本機快取；部分標的尚無有效新聞資料，可至個股新聞重新整理。"
        news_fact = NewsFactBrief(
            items=relevant_news[:6], status=news_status,
            missing_symbols=missing_news, status_message=news_message,
        )

        return DeterministicDailyBrief(
            schema_version=2,
            brief_date=str(effective_date),
            generated_at=now_iso,
            market=market_fact,
            portfolio=port_fact,
            watchlist=watchlist_fact,
            candidates=candidate_fact,
            events=event_fact,
            news=news_fact,
        )

    # ── AI Summary Layer (User-Triggered ONLY) ──────────────────────

    async def generate_ai_summary(
        self,
        brief: DeterministicDailyBrief,
        config_snapshot: AIProviderConfigSnapshot | None = None,
    ) -> DailyBriefAISummary:
        """Call AI provider strictly on user demand to synthesize the daily brief."""
        brief = _normalize_percentage_units(brief)
        config = config_snapshot or snapshot_ai_provider_config()

        system_prompt = (
            "你是一位嚴謹客觀的台股每日市場與投資工作流分析助理。\n"
            "【嚴格紀律】：\n"
            "1. 必須嚴格根據提供的結構化客觀事實（Deterministic Daily Brief）進行解讀。\n"
            "2. 嚴禁編造、幻想價格、數值或事件；遇到 missing 資料說明無資料，絕對不可補 0 或偽裝正常。\n"
            "3. 明確區分官方監管公告/重大事件與媒體新聞，不得混淆客觀事實與新聞評論。\n"
            "4. 絕對不可給出任何買賣點、目標價、合理估值或投資買賣指令。\n"
            "6. 資料日期：market.trade_date 是報告交易日。只有 market.taiex_stale 明確為 false，才可把加權指數當成報告日資料。"
            " 若為 true，指數屬於 market.taiex_as_of 那天；若為 null，資料日期不明。兩者都不得說成今日指數或拿來解讀今日盤勢。各資料來源日期不同時須個別標示。\n"
            "7. 持股：portfolio.status 為 unavailable 代表持股資料未提供或讀取失敗，必須寫「持股資料暫時無法取得」，"
            "絕對不得寫成持股為 0、清單為空或無持股；只有 status 為 empty 才可說目前沒有持股。\n"
            "8. 市場廣度：上漲家數多於下跌家數時不得稱為普跌；指數下跌但上漲家數較多時，應描述為權值股拖累、市場廣度並未全面轉弱。\n"
            "9. 沒有歷史均量與量比時，不得宣稱成交量異常；沒有漲跌幅時不得判斷多空。\n"
            "10. 法人：market.foreign_net 等欄位是 institutional_scope 所述的「逐檔買賣超股數加總」，已換算成張，直接寫「張」，不得再換算或寫成「萬張」；"
            "絕對不得寫成元、億元或任何金額，也不得與個股法人或交易所公布的金額統計混用；必須寫出 institutional_as_of，"
            "institutional_stale 為 true 或 null（資料日不明）時都不得說成今日。\n"
            "11. 量化分數：引用 quant_score 時必須同時寫出 score_scale、score_session 與 score_model；"
            "它是凍結排名快照（score_frozen），不是即時重新運算，只能當參考排序，不得據此判斷哪一檔較適合買。\n"
            "12. 事件：details.event_semantics 為 current_status_list 的事件（例如櫃買暫停交易、全額交割名單）是「目前名單上的持續狀態」，"
            "只有 freshness 為 fresh 時才能寫「目前列為…（名單日 details.list_date）」；freshness 不是 fresh（例如 stale 快取）時，"
            "只能寫「上次觀察到列為…，未確認是否仍在名單」。都絕對不得寫成今日新公告或今日新增；"
            "list_date、公告日、生效日、結束日與原因若為 null，必須寫「來源未提供」。\n"
            "13. 事件：events.status 不是 available 時，必須揭露官方風險資料不足；空事件清單不能推論沒有風險。\n"
            "15. 策略候選：candidates.strategy_status 為 not_requested、unavailable 或 unknown 時，必須說明策略候選資料不足，"
            "仍可解讀其他已就緒資料；不得將空清單解釋成沒有符合策略的股票。\n"
            "14. 新聞：news.status 為 partial、unavailable 或 unknown 時，必須揭露新聞資料不足；"
            "空的 items 不代表沒有新聞或沒有風險。\n"
            "16. 候選：candidates.live_quant_status 為 no_run 或 unavailable 時，必須說明 Live Quant 資料不足，"
            "new_top10 與 dropped_top10 的空清單不代表沒有新入選或掉出。\n"
            "17. 自選：watchlist.quant_leaders 只是自選清單前 5 檔，不是量化排名；watchlist.unusual_volume 只是成交量"
            "超過 1,000 張的自選股，沒有歷史均量比較，不得稱為量能異常。持股 change_pct 是相對平均成本的累計報酬（百分點），不是當日漲跌。\n"
            "15. 產業與候選股的 change_pct 已統一為百分點，2.0 代表 +2%、-10.0 代表 -10%，不得再乘 100；advance_ratio 仍為比例。\n"
            "5. 必須嚴格輸出合法的 JSON 物件，格式鍵名固定如下：\n"
            "{\n"
            '  "section_a_market": "A. 今日市場概況與盤勢解讀",\n'
            '  "section_b_key_changes": ["變化 1", "變化 2", "變化 3"],\n'
            '  "section_c_portfolio": "C. 我的持股重點追蹤與損益變化",\n'
            '  "section_d_watchlist": "D. 我的觀察清單動態與異動",\n'
            '  "section_e_candidates": "E. 今日候選股、新入選 Top 10 與策略匹配重點",\n'
            '  "section_f_risks": "F. 官方重大事件、處置注意與風險警示",\n'
            '  "section_g_tracking": "G. 明日／下一交易日核心觀察指標與關鍵事件",\n'
            '  "evidence_sources": ["引用依據 1", "引用依據 2"]\n'
            "}"
        )

        user_content = json.dumps(_prompt_facts(brief), ensure_ascii=False, indent=2)

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"以下是今日結構化台股市場與個人關注事實清單，請產出每日 AI 摘要：\n\n```json\n{user_content}\n```"},
        ]

        text = await generate_structured_ai_text(
            messages,
            truncated_retry_message=(
                "前次輸出已超出 token 上限截斷。"
                "請重新輸出完整 JSON，每個字串欄位縮短至 100 字以內，"
                "section_b_key_changes 限 3 項，evidence_sources 限 3 項。"
            ),
            temperature=0.2,
            max_tokens=3500,
            timeout=55.0,
            config_snapshot=config,
            generate=generate_ai_text,
        )

        extracted = _extract_json_object(text)
        if not extracted or not isinstance(extracted, dict):
            raise ValueError(f"AI response did not return a valid JSON object: {text[:200]}")

        sec_b = extracted.get("section_b_key_changes")
        if isinstance(sec_b, str):
            sec_b = [sec_b]
        elif not isinstance(sec_b, list):
            sec_b = []

        sec_ev = extracted.get("evidence_sources")
        if isinstance(sec_ev, str):
            sec_ev = [sec_ev]
        elif not isinstance(sec_ev, list):
            sec_ev = []

        summary = DailyBriefAISummary(
            section_a_market=str(extracted.get("section_a_market", "")).strip(),
            section_b_key_changes=[str(x).strip() for x in sec_b if str(x).strip()],
            section_c_portfolio=str(extracted.get("section_c_portfolio", "")).strip(),
            section_d_watchlist=str(extracted.get("section_d_watchlist", "")).strip(),
            section_e_candidates=str(extracted.get("section_e_candidates", "")).strip(),
            section_f_risks=str(extracted.get("section_f_risks", "")).strip(),
            section_g_tracking=str(extracted.get("section_g_tracking", "")).strip(),
            evidence_sources=[str(x).strip() for x in sec_ev if str(x).strip()],
        )
        if not any(
            (summary.section_a_market, summary.section_b_key_changes, summary.section_c_portfolio,
             summary.section_d_watchlist, summary.section_e_candidates, summary.section_f_risks,
             summary.section_g_tracking)
        ):
            raise ValueError("AI 回覆沒有任何內容，請重新產生。")
        return summary

    # ── History Persistence Layer ───────────────────────────────────

    def save_brief(
        self,
        brief: DeterministicDailyBrief,
        ai_summary: DailyBriefAISummary | None = None,
        ai_status: str = "not_generated",
        ai_error: str | None = None,
    ) -> SavedDailyBrief:
        """Persist a daily brief to user_data/taiwan_daily_briefs.json."""
        now_dt = datetime.now(UTC)
        # The id carries the Taipei wall-clock date (UTC would still read "yesterday" before 08:00).
        brief_id = f"brief_{taipei_now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

        legacy_unit_normalized = brief.schema_version == 1
        brief = _normalize_percentage_units(brief)
        entry = SavedDailyBrief(
            brief_id=brief_id,
            brief_date=brief.brief_date,
            generated_at=now_dt.isoformat(),
            data_as_of=brief.market.trade_date,
            structured_brief=brief,
            ai_summary=ai_summary,
            ai_status=ai_status,  # type: ignore[arg-type]
            ai_error=ai_error,
            legacy_unit_normalized=legacy_unit_normalized,
        )

        with self._lock:
            # Preserve old records verbatim as JSON values; normalization is a read-only view.
            existing = self._read_saved_brief_records()
            existing.append(entry.model_dump())
            self._save_briefs_raw(existing)

        logger.info("Saved daily brief %s for date %s (AI status: %s)", brief_id, entry.brief_date, ai_status)
        return entry

    def list_saved_briefs(self) -> list[SavedDailyBrief]:
        """List all saved daily briefs, sorted newest first."""
        with self._lock:
            existing = self._read_saved_briefs_raw()
        existing.sort(key=lambda b: b.generated_at, reverse=True)
        return [_saved_brief_view(entry) for entry in existing]

    def get_saved_brief(self, brief_id: str) -> SavedDailyBrief | None:
        """Get a saved daily brief by ID."""
        with self._lock:
            for b in self._read_saved_briefs_raw():
                if b.brief_id == brief_id:
                    return _saved_brief_view(b)
        return None


_daily_brief_instance: TaiwanDailyBriefService | None = None
_daily_brief_lock = threading.Lock()


def get_daily_brief_service() -> TaiwanDailyBriefService:
    global _daily_brief_instance
    with _daily_brief_lock:
        if _daily_brief_instance is None:
            _daily_brief_instance = TaiwanDailyBriefService()
        return _daily_brief_instance
