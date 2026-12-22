"""Unified Aggregation Service for Taiwan Stock Research Workspace.

Orchestrates:
  - Identity & Security Master (canonical symbol, exchange, type, listing, CFI)
  - Price Limits (date-aware limits, multiplier-aware leveraged/inverse ETF, NO_LIMIT)
  - Realtime Quotes (5-level depth bids/asks, Taipei time, provenance)
  - Daily Historical K-Line (bounded recent daily bars via TaiwanHybridProvider)
  - Institutional Investor Flows (Foreign, Investment Trust, Dealer, Total Net, 5D rolling)
  - Margin Trading & Short Selling (balances, changes, short-margin ratio)
  - Factors (institutional rolling, margin momentum, short-margin ratio)
  - Market Benchmark Context (TAIEX for TWSE, TPEx Index for TPEx)
  - Monitor Rules & Recent Alerts summary
  - Robust Partial-Data Fallback (individual section failure does not abort the whole request)
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import date, datetime, timedelta
from typing import Any

import polars as pl

from app.taiwan.adjust import adjust_display_history
from app.taiwan.corporate_actions import PRICE_COLUMNS, CorporateActionStore
from app.taiwan.daily_store import TaiwanDailyStore
from app.taiwan.detail_models import (
    SectionMeta,
    TaiwanDailyRow,
    TaiwanFactorsData,
    TaiwanHistoricalDaily,
    TaiwanInstitutionalData,
    TaiwanMarginData,
    TaiwanMarketContext,
    TaiwanMonitorSummary,
    TaiwanRecentAlert,
    TaiwanStockDetailResponse,
    TaiwanStockIdentity,
    TaiwanStockPriceLimit,
    TaiwanStockRealtime,
)
from app.taiwan.enrichment.index import TaiwanIndexProvider
from app.taiwan.enrichment.institutional import TaiwanInstitutionalProvider
from app.taiwan.enrichment.margin import TaiwanMarginProvider
from app.taiwan.fundamental_chips_service import (
    TaiwanFundamentalChipsService,
    get_fundamental_chips_service,
)
from app.taiwan.institutional_store import TaiwanInstitutionalStore
from app.taiwan.margin_store import TaiwanMarginStore
from app.taiwan.providers.hybrid_provider import TaiwanHybridProvider
from app.taiwan.realtime.calendar import TaiwanTradingCalendar, taipei_now
from app.taiwan.realtime.monitor_engine import get_monitor_engine
from app.taiwan.realtime.service import get_realtime_service
from app.taiwan.symbol import TaiwanSymbol, parse_symbol
from app.taiwan.timeframe_verdict import TimeframeVerdict, build_timeframe_verdicts
from app.taiwan.universe import get_security_master
from app.taiwan.universe.models import MarketProfileBridge

logger = logging.getLogger(__name__)

# About three years: covers the 1-year chart and monthly MA20 / weekly MACD warm-up.
_DAILY_HISTORY_DAYS = 1100
_DAILY_COLUMNS = ("date", "open", "high", "low", "close", "volume", "amount")
_DAILY_CACHE_SIZE = 64

# FinMind, MOPS and news sit behind shared rate limits (FinMind: one request per ~15 s)
# that background warm-ups also queue on. The page waits this long in total; slower
# fetches keep running, fill the services' own caches, and the page's 10 s refetch
# shows them. Without the bound a cold or offline symbol held the request for minutes.
_SLOW_SECTION_WAIT = 3.0
_PENDING = object()
_slow_inflight: dict[tuple[str, str], Future] = {}
_slow_lock = threading.Lock()


def _submit_slow(section: str, symbol: str, fetch: Callable[[], Any]) -> Future:
    """Start *fetch* unless the same section of the same symbol is already running."""
    key = (section, symbol)

    def run() -> None:
        try:
            future.set_result(fetch())
        except Exception as exc:
            future.set_exception(exc)
        finally:
            with _slow_lock:
                _slow_inflight.pop(key, None)

    with _slow_lock:
        future = _slow_inflight.get(key)
        if future is None:
            future = _slow_inflight[key] = Future()
            # Daemon threads, not an executor: an executor joins its workers at exit, so
            # closing the app would wait out every queued rate-limit slot.
            # ponytail: one thread per pending section; the limiters pace the actual requests.
            threading.Thread(target=run, daemon=True, name=f"stock-detail-{section}").start()
        return future


class TaiwanStockDetailService:
    """Service that aggregates all Taiwan domain data for a single security."""

    def __init__(
        self,
        hybrid_provider: TaiwanHybridProvider | None = None,
        institutional_provider: TaiwanInstitutionalProvider | None = None,
        margin_provider: TaiwanMarginProvider | None = None,
        index_provider: TaiwanIndexProvider | None = None,
        fundamental_chips_service: TaiwanFundamentalChipsService | None = None,
        daily_store: TaiwanDailyStore | None = None,
        institutional_store: TaiwanInstitutionalStore | None = None,
        margin_store: TaiwanMarginStore | None = None,
        trading_calendar: TaiwanTradingCalendar | None = None,
        action_store: CorporateActionStore | None = None,
    ) -> None:
        self.hybrid_provider = hybrid_provider or TaiwanHybridProvider()
        self.institutional_provider = institutional_provider or TaiwanInstitutionalProvider()
        self.margin_provider = margin_provider or TaiwanMarginProvider()
        self.index_provider = index_provider or TaiwanIndexProvider()
        self.fundamental_chips_service = fundamental_chips_service or get_fundamental_chips_service()
        self.daily_store = daily_store or TaiwanDailyStore()
        # (symbol, start) -> (store generation, rows); the detail page polls every few seconds.
        self._stored_daily_cache: dict[tuple[str, date], tuple[tuple[int, int], pl.DataFrame]] = {}
        self.institutional_store = institutional_store or TaiwanInstitutionalStore()
        self.margin_store = margin_store or TaiwanMarginStore()
        self.trading_calendar = trading_calendar or TaiwanTradingCalendar()
        self.action_store = action_store or CorporateActionStore()
        self.security_master = get_security_master()
        self.realtime_service = get_realtime_service()
        self.monitor_engine = get_monitor_engine()

    def get_stock_detail(
        self,
        raw_symbol: str,
        days: int = 120,
        repo=None,  # unused; api/taiwan.py still passes it
    ) -> TaiwanStockDetailResponse:
        """Synchronous top-level entrypoint for stock detail aggregation."""
        canonical_sym = parse_symbol(raw_symbol)
        symbol_str = canonical_sym.canonical

        # 1. Identity from Security Master
        master_item = self.security_master.get_instrument(symbol_str)
        if master_item is not None:
            identity = TaiwanStockIdentity(
                symbol=master_item.symbol,
                code=master_item.code,
                name=master_item.name,
                exchange=master_item.exchange,
                instrument_type=master_item.instrument_type,
                is_supported=master_item.is_supported,
                listing_status=master_item.listing_status,
                listing_date=master_item.listing_date,
                industry=master_item.industry,
                cfi_code=master_item.cfi_code,
                etf_category=master_item.etf_category if master_item.etf_category else None,
            )
        else:
            # Fallback identity for unindexed or mock symbols
            identity = TaiwanStockIdentity(
                symbol=symbol_str,
                code=canonical_sym.code,
                name=canonical_sym.code,
                exchange=canonical_sym.exchange.value.upper(),
                instrument_type="stock",
                is_supported=True,
            )

        # 2. Canonical Price Limits via MarketProfileBridge
        # ValueError here means unconfirmed ETF (regulatory fail-closed); treat as unknown.
        try:
            limit_pct = MarketProfileBridge.get_price_limit_pct(master_item) if master_item else 0.1
            is_no_limit = limit_pct is None
            rule_type = "無漲跌幅限制" if is_no_limit else f"±{int(limit_pct * 100)}%" if limit_pct else "普通股±10%"
        except ValueError:
            limit_pct = None
            is_no_limit = False
            rule_type = "商品分類資料不足"
        price_limit = TaiwanStockPriceLimit(
            limit_up=None,
            limit_down=None,
            price_limit_pct=limit_pct,
            is_no_limit=is_no_limit,
            rule_type=rule_type,
        )

        # 3. Realtime Quote & 5-Level Depth
        realtime_data = self._aggregate_realtime(symbol_str, price_limit)

        # 4. Daily Historical K-Line
        daily_history, daily_source, stale_reason = self._load_daily_history(symbol_str)
        daily_data = self._aggregate_daily(daily_history, daily_source, days, stale_reason)
        timeframe_verdicts = self._aggregate_timeframe_verdicts(symbol_str, daily_history, stale_reason)
        realtime_data = self._apply_same_session_amount_fallback(realtime_data, daily_data)

        # 5. Institutional Investors (Three Major Institutional Flow)
        institutional_data = self._aggregate_institutional(canonical_sym)

        # 6. Margin Trading & Short Selling
        margin_data = self._aggregate_margin(canonical_sym)

        # 7. Factors
        factors_data = self._aggregate_factors(institutional_data, margin_data)

        # 8. Market Context Benchmark
        market_context = self._aggregate_market_context(canonical_sym.exchange.value.upper())

        # 9. Monitor Rules Summary
        monitor_summary = self._aggregate_monitor_summary(symbol_str)

        # 10. Recent Alerts
        recent_alerts = self._aggregate_recent_alerts(symbol_str)

        # 10-11. Rate-limited sources: started together, awaited up to _SLOW_SECTION_WAIT.
        from app.taiwan.events_service import get_event_service
        from app.taiwan.news_service import get_news_service

        exchange = identity.exchange
        chips = self.fundamental_chips_service

        def fetch_events():
            event_svc = get_event_service()
            events = event_svc.get_events(scope="all", symbol=symbol_str, limit=30, include_mops=True)
            return events, *event_svc.get_product_sources_status()

        slow = {
            "fundamentals": _submit_slow(
                "fundamentals", symbol_str, lambda: chips.get_fundamentals_bundle(symbol_str, exchange)),
            "extra_chips": _submit_slow(
                "extra_chips", symbol_str, lambda: chips.get_extra_chips_bundle(symbol_str)),
            "events": _submit_slow("events", symbol_str, fetch_events),
            "news": _submit_slow(
                "news", symbol_str, lambda: get_news_service().get_recent_news(symbol_str, limit=10)),
        }
        deadline = time.monotonic() + _SLOW_SECTION_WAIT

        def settled(section: str) -> Any:
            """The section's result, _PENDING while it is still fetching, or the error."""
            try:
                return slow[section].result(timeout=max(0.0, deadline - time.monotonic()))
            except FutureTimeout:
                return _PENDING
            except Exception as exc:  # one section must not abort the page
                logger.debug("%s aggregation error for %s: %s", section, symbol_str, exc)
                return exc

        fundamentals_data = settled("fundamentals")
        if fundamentals_data is _PENDING or isinstance(fundamentals_data, Exception):
            fundamentals_data = None
        extra_chips_data = settled("extra_chips")
        if extra_chips_data is _PENDING or isinstance(extra_chips_data, Exception):
            extra_chips_data = None

        # Determine overall quality
        # A section can be "available" while its data predates the newest session: meta.status says so.
        sections_statuses = [
            realtime_data.meta.status if realtime_data.meta else "unknown",
            *(
                section.meta.status if section.meta and section.meta.status else section.status
                for section in (daily_data, institutional_data, margin_data)
            ),
        ]
        if all(s == "available" for s in sections_statuses):
            overall_quality = "good"
        elif any(s == "stale" for s in sections_statuses):
            overall_quality = "stale"
        elif any(s == "available" for s in sections_statuses):
            overall_quality = "partial"
        else:
            overall_quality = "degraded"

        # 11. Recent Events and News (A11)
        recent_events = []
        events_status = "unavailable"
        events_sources_status: dict[str, str] = {}
        events_result = settled("events")
        if events_result is _PENDING:
            events_status = "not_queried"
        elif not isinstance(events_result, Exception):
            recent_events, events_status, events_sources_status = events_result

        recent_news = []
        news_status = "unavailable"
        news_status_message = None
        news_fetched_at = None
        news_res = settled("news")
        if news_res is _PENDING:
            news_status_message = "新聞還在抓取、稍後會自動更新"
        elif isinstance(news_res, Exception):
            news_status_message = "新聞資料暫時無法取得"
        else:
            recent_news = news_res.items
            news_status = news_res.status
            news_status_message = news_res.status_message
            news_fetched_at = news_res.fetched_at

        return TaiwanStockDetailResponse(
            symbol=symbol_str,
            identity=identity,
            price_limit=price_limit,
            realtime=realtime_data,
            daily_history=daily_data,
            timeframe_verdicts=timeframe_verdicts,
            institutional=institutional_data,
            margin=margin_data,
            factors=factors_data,
            market_context=market_context,
            monitor_summary=monitor_summary,
            recent_alerts=recent_alerts,
            fundamentals=fundamentals_data,
            extra_chips=extra_chips_data,
            recent_events=recent_events,
            events_status=events_status,
            events_sources_status=events_sources_status,
            recent_news=recent_news,
            news_status=news_status,
            news_status_message=news_status_message,
            news_fetched_at=news_fetched_at,
            overall_data_quality=overall_quality,
        )

    def _aggregate_realtime(
        self,
        symbol_str: str,
        price_limit: TaiwanStockPriceLimit,
    ) -> TaiwanStockRealtime:
        """Fetch live quote and enrich price limits."""
        try:
            quote_map = self.realtime_service.get_quotes([symbol_str])
            q = quote_map.get(symbol_str)
            if q is not None:
                # Calculate limit up/down via authoritative MarketProfileBridge.calc_limits
                inst = self.security_master.get_instrument(symbol_str)
                if q.prev_close and not price_limit.is_no_limit and inst:
                    lim_up, lim_dn = MarketProfileBridge.calc_limits(q.prev_close, inst)
                    price_limit.limit_up = lim_up
                    price_limit.limit_down = lim_dn
                elif q.prev_close and not price_limit.is_no_limit and price_limit.price_limit_pct:
                    mult = price_limit.price_limit_pct
                    price_limit.limit_up = round(q.prev_close * (1.0 + mult), 2)
                    price_limit.limit_down = round(q.prev_close * (1.0 - mult), 2)

                meta = None
                if q.source_meta:
                    f_at = q.source_meta.fetched_at
                    f_str = f_at.isoformat() if hasattr(f_at, "isoformat") else str(f_at) if f_at else None
                    meta = SectionMeta(
                        source=q.source_meta.source,
                        trade_date=str(q.source_meta.trade_date) if q.source_meta.trade_date else None,
                        fetched_at=f_str,
                        status="available" if not q.source_meta.is_stale else "stale",
                        is_stale=q.source_meta.is_stale,
                        fallback_reason=q.source_meta.fallback_reason,
                        source_type=q.source_meta.source_type,
                        freshness_class=q.source_meta.freshness_class,
                        is_realtime=q.source_meta.is_realtime,
                    )

                q_t = q.quote_time
                qt_str = q_t.isoformat() if hasattr(q_t, "isoformat") else str(q_t) if q_t else None

                return TaiwanStockRealtime(
                    last_price=q.last_price,
                    prev_close=q.prev_close,
                    open=q.open,
                    high=q.high,
                    low=q.low,
                    change=q.change,
                    change_pct=q.change_pct,
                    volume=q.volume,
                    amount=q.amount,
                    quote_time=qt_str,
                    market_status=q.market_status.value if hasattr(q.market_status, "value") else str(q.market_status),
                    bid_price=q.bid_price,
                    ask_price=q.ask_price,
                    bids=[[float(p), float(v)] for p, v in q.bids],
                    asks=[[float(p), float(v)] for p, v in q.asks],
                    meta=meta,
                )
        except Exception as e:
            logger.warning("Realtime aggregation failed for %s: %s", symbol_str, e)

        return TaiwanStockRealtime(
            market_status="closed",
            meta=SectionMeta(source="realtime_service", status="unavailable", is_stale=False),
        )

    def _stored_daily(self, symbol_str: str, start: date) -> pl.DataFrame:
        """Persisted rows for one symbol, reread only when a store partition changes."""
        # One directory listing plus one stat per partition: the previous glob probed every
        # partition a second time (about 5x slower on 690 partitions) on each poll.
        # A rewrite of an existing partition leaves the parent directory's mtime untouched,
        # so the per-partition stat stays.
        count, newest = 0, 0
        with os.scandir(self.daily_store._data_dir) as entries:
            for entry in entries:
                if not entry.name.startswith("date="):
                    continue
                try:
                    newest = max(newest, os.stat(os.path.join(entry.path, "part.parquet")).st_mtime_ns)
                except OSError:
                    continue
                count += 1
        generation = (count, newest)
        key = (symbol_str, start)
        cached = self._stored_daily_cache.get(key)
        if cached is not None and cached[0] == generation:
            return cached[1]
        stored = self.daily_store.read_range([symbol_str], start, None)
        if len(self._stored_daily_cache) >= _DAILY_CACHE_SIZE:
            self._stored_daily_cache.pop(next(iter(self._stored_daily_cache)))
        self._stored_daily_cache[key] = (generation, stored)
        return stored

    def _load_daily_history(self, symbol_str: str) -> tuple[pl.DataFrame, str, str | None]:
        """About three years of raw daily bars: persisted store plus newer provider bars.

        Without a start date the provider only returns the current month, so the
        store supplies the history and the provider only the sessions it lacks.
        """
        frames: list[pl.DataFrame] = []
        sources: list[str] = []
        last: str | None = None
        try:
            start = taipei_now().date() - timedelta(days=_DAILY_HISTORY_DAYS)
            stored = self._stored_daily(symbol_str, start)
            if not stored.is_empty():
                stored = stored.with_columns(pl.col("date").cast(pl.Utf8).str.slice(0, 10))
                frames.append(stored.select([c for c in _DAILY_COLUMNS if c in stored.columns]))
                last = stored.get_column("date").max()
                sources.append("taiwan_daily_store")
        except Exception as e:
            logger.warning("Daily store read failed for %s: %s", symbol_str, e)
        try:
            provider = self.hybrid_provider.get_daily([symbol_str])
            if not provider.is_empty():
                provider = provider.with_columns(pl.col("date").cast(pl.Utf8).str.slice(0, 10))
                if last is not None:
                    provider = provider.filter(pl.col("date") > last)
                if not provider.is_empty():
                    frames.append(provider.select([c for c in _DAILY_COLUMNS if c in provider.columns]))
                    sources.append(str(provider.get_column("source")[0]) if "source" in provider.columns else "hybrid_daily")
        except Exception as e:
            logger.warning("Daily provider fetch failed for %s: %s", symbol_str, e)
        if not frames:
            return pl.DataFrame(), "hybrid_daily", None
        history = pl.concat(frames, how="diagonal_relaxed").sort("date")
        # Same freshness rule as the institutional / margin sections: the newest
        # confirmed session is the latest date the persisted store has for the market.
        stale_reason = None
        try:
            sessions = self._recent_confirmed_sessions(1)
            if sessions and history.get_column("date").max() < sessions[0].isoformat():
                stale_reason = "latest daily bar predates the newest confirmed session"
        except Exception as e:
            logger.debug("Daily freshness check failed for %s: %s", symbol_str, e)
        return history, "+".join(sources), stale_reason

    def _aggregate_daily(
        self, history: pl.DataFrame, source: str, days: int, stale_reason: str | None = None,
    ) -> TaiwanHistoricalDaily:
        """Chart rows: the latest *days* bars of the merged daily history."""
        try:
            if not history.is_empty():
                rows: list[TaiwanDailyRow] = []
                for item in history.tail(days).iter_rows(named=True):
                    if any(item.get(field) is None for field in ("open", "high", "low", "close")):
                        continue  # a bar with a missing price is dropped, never drawn as a 0-yuan candle
                    rows.append(
                        TaiwanDailyRow(
                            date=str(item.get("date", ""))[:10],
                            open=float(item["open"]),
                            high=float(item["high"]),
                            low=float(item["low"]),
                            close=float(item["close"]),
                            volume=int(item.get("volume") or 0),
                            amount=float(item.get("amount")) if item.get("amount") is not None else None,
                        )
                    )
                status = "stale" if stale_reason else "available"
                meta = SectionMeta(
                    source=source,
                    trade_date=rows[-1].date,
                    status=status,
                    is_stale=stale_reason is not None,
                    fallback_reason=stale_reason,
                )
                return TaiwanHistoricalDaily(status=status, rows=rows, meta=meta)
        except Exception as e:
            logger.warning("Daily aggregation failed: %s", e)

        return TaiwanHistoricalDaily(
            status="unavailable",
            rows=[],
            meta=SectionMeta(
                source="hybrid_daily",
                status="unavailable",
                is_stale=False,
                fallback_reason="no persisted or provider daily rows are available for this symbol",
            ),
        )

    def _aggregate_timeframe_verdicts(
        self, symbol_str: str, history: pl.DataFrame, stale_reason: str | None = None,
    ) -> list[TimeframeVerdict]:
        try:
            if history.is_empty():
                return []
            priced = history.with_columns(
                pl.lit(symbol_str).alias("symbol"),
                pl.col("date").cast(pl.Utf8).str.slice(0, 10).str.to_date(),
                *(pl.col(c).cast(pl.Float64) for c in PRICE_COLUMNS),
            )
            adjusted, unusable = adjust_display_history(priced, self.action_store)
            verdicts = build_timeframe_verdicts(adjusted, basis_verified=not unusable)
            return [v.model_copy(update={"is_stale": True}) for v in verdicts] if stale_reason else verdicts
        except Exception as e:
            logger.warning("Timeframe verdicts failed for %s: %s", symbol_str, e)
            return []

    @staticmethod
    def _apply_same_session_amount_fallback(
        realtime: TaiwanStockRealtime,
        daily: TaiwanHistoricalDaily,
    ) -> TaiwanStockRealtime:
        """Use daily amount only when its session exactly matches the quote trade date."""
        if realtime.amount is not None:
            realtime.amount_meta = realtime.meta
            return realtime
        quote_date = realtime.meta.trade_date if realtime.meta else None
        match = next(
            (row for row in daily.rows if row.date == quote_date and row.amount is not None),
            None,
        )
        if match is not None:
            realtime.amount = match.amount
            realtime.amount_meta = SectionMeta(
                source=daily.meta.source if daily.meta else "hybrid_daily",
                trade_date=match.date,
                fetched_at=daily.meta.fetched_at if daily.meta else None,
                status="fallback",
                is_stale=daily.meta.is_stale if daily.meta else False,
                fallback_reason="realtime amount unavailable; using same-session daily amount",
            )
        else:
            realtime.amount_meta = SectionMeta(
                source="realtime+daily",
                trade_date=quote_date,
                status="unavailable",
                is_stale=False,
                fallback_reason="no amount is available for the exact quote trade date",
            )
        return realtime

    def _recent_confirmed_sessions(self, count: int = 5) -> list:
        for available_date in self.daily_store.available_dates():
            self.trading_calendar.add_trading_day(available_date)
        return self.trading_calendar.recent_confirmed_sessions(taipei_now().date(), count)

    def _aggregate_institutional(self, sym: TaiwanSymbol) -> TaiwanInstitutionalData:
        """Fetch institutional data for latest trading day, with safe timeout."""
        source = "tpex:daily_trade" if sym.exchange.value.upper() == "TPEX" else "twse:t86"
        try:
            sessions = self._recent_confirmed_sessions()
        except Exception as exc:
            logger.debug("Confirmed institutional sessions unavailable for %s: %s", sym.canonical, exc)
            sessions = []
        store = self.institutional_store
        if store is not None and sessions:
            try:
                persisted = store.read_range([sym.canonical], min(sessions), max(sessions))
                rows = [
                    row
                    for row in persisted.iter_rows(named=True)
                    if row.get("date") in set(sessions)
                ]
                if rows:
                    rows_by_date = {row["date"]: row for row in rows}
                    latest_date = next(session for session in sessions if session in rows_by_date)
                    latest = rows_by_date[latest_date]
                    rolling = [rows_by_date[d] for d in sessions if d in rows_by_date]

                    def _rolling_sum(field: str) -> int | None:
                        values = [row.get(field) for row in rolling]
                        return sum(value for value in values if value is not None) if any(
                            value is not None for value in values
                        ) else None

                    computed = latest.get("computed_net")
                    total = computed if computed is not None else latest.get("official_net")
                    is_stale = latest_date != sessions[0]
                    return TaiwanInstitutionalData(
                        status="available",
                        foreign_net=latest.get("foreign_net"),
                        investment_trust_net=latest.get("investment_trust_net"),
                        dealer_net=latest.get("dealer_net"),
                        total_net=total,
                        foreign_net_5d=_rolling_sum("foreign_net"),
                        investment_trust_net_5d=_rolling_sum("investment_trust_net"),
                        dealer_net_5d=_rolling_sum("dealer_net"),
                        trend=rolling,
                        meta=SectionMeta(
                            source=str(latest.get("source") or source),
                            trade_date=latest_date.isoformat(),
                            status="stale" if is_stale else "available",
                            is_stale=is_stale,
                            fallback_reason=(
                                "latest persisted institutional row predates the newest confirmed session"
                                if is_stale
                                else None
                            ),
                        ),
                    )
            except Exception as exc:
                logger.debug("Persisted institutional data unavailable for %s: %s", sym.canonical, exc)
        attempted: list = []
        failed = False
        try:
            flows = []
            trade_dt = None
            for check_d in sessions:
                attempted.append(check_d)
                try:
                    flows = self.institutional_provider.fetch_live_day(
                        exchange=sym.exchange.value.upper(),
                        trade_date=check_d,
                        target_code=sym.code,
                        timeout=3.0,
                    )
                    if flows:
                        trade_dt = check_d
                        break
                except Exception:
                    failed = True
                    continue

            if flows:
                f = flows[0]
                total = f.computed_net if f.computed_net is not None else f.official_net
                is_stale = bool(f.meta and f.meta.is_stale)
                meta = SectionMeta(
                    source=f.meta.source if f.meta else source,
                    trade_date=trade_dt.isoformat() if trade_dt else None,
                    fetched_at=f.meta.fetched_at.isoformat() if f.meta and f.meta.fetched_at else None,
                    status="stale" if is_stale else "available",
                    is_stale=is_stale,
                )
                return TaiwanInstitutionalData(
                    status="available",
                    foreign_net=f.foreign_net,
                    investment_trust_net=f.investment_trust_net,
                    dealer_net=f.dealer_net,
                    total_net=total,
                    # A single-session provider result is not a 5-session sum.
                    # Keep rolling values unavailable until an authoritative
                    # local rolling dataset supplies them.
                    foreign_net_5d=None,
                    investment_trust_net_5d=None,
                    dealer_net_5d=None,
                    meta=meta,
                )
        except Exception as e:
            logger.debug("Institutional aggregation skipped for %s: %s", sym.canonical, e)
            failed = True

        if not sessions:
            reason = "no confirmed Taiwan trading session is available in the persisted daily store"
        elif failed:
            reason = (
                f"official institutional flow lookup failed or returned no row for {sym.code} "
                f"across {len(attempted)} confirmed sessions"
            )
        else:
            reason = (
                f"official institutional flow source returned no row for {sym.code} "
                f"across {len(attempted)} confirmed sessions"
            )

        return TaiwanInstitutionalData(
            status="unavailable",
            meta=SectionMeta(
                source=source,
                trade_date=attempted[0].isoformat() if attempted else None,
                status="unavailable",
                is_stale=False,
                fallback_reason=reason,
            ),
        )

    def _aggregate_margin(self, sym: TaiwanSymbol) -> TaiwanMarginData:
        """Fetch margin data for latest trading day, with safe timeout."""
        source = "tpex:margin_balance" if sym.exchange.value.upper() == "TPEX" else "twse:mi_margn"
        try:
            sessions = self._recent_confirmed_sessions()
        except Exception as exc:
            logger.debug("Confirmed margin sessions unavailable for %s: %s", sym.canonical, exc)
            sessions = []
        store = self.margin_store
        if store is not None and sessions:
            try:
                persisted = store.read_range([sym.canonical], min(sessions), max(sessions))
                rows = [
                    row
                    for row in persisted.iter_rows(named=True)
                    if row.get("date") in set(sessions)
                ]
                if rows:
                    rows_by_date = {row["date"]: row for row in rows}
                    latest_date = next(session for session in sessions if session in rows_by_date)
                    latest = rows_by_date[latest_date]
                    rolling = [rows_by_date[d] for d in sessions if d in rows_by_date]
                    is_stale = latest_date != sessions[0]
                    return TaiwanMarginData(
                        status="available",
                        margin_balance=latest.get("margin_balance"),
                        margin_change=latest.get("margin_change"),
                        short_balance=latest.get("short_balance"),
                        short_change=latest.get("short_change"),
                        short_margin_ratio=latest.get("short_margin_ratio"),
                        trend=rolling,
                        meta=SectionMeta(
                            source=str(latest.get("source") or source),
                            trade_date=latest_date.isoformat(),
                            status="stale" if is_stale else "available",
                            is_stale=is_stale,
                            fallback_reason=(
                                "latest persisted margin row predates the newest confirmed session"
                                if is_stale
                                else None
                            ),
                        ),
                    )
            except Exception as exc:
                logger.debug("Persisted margin data unavailable for %s: %s", sym.canonical, exc)
        attempted: list = []
        failed = False
        try:
            margins = []
            trade_dt = None
            for check_d in sessions:
                attempted.append(check_d)
                try:
                    margins = self.margin_provider.fetch_live_day(
                        exchange=sym.exchange.value.upper(),
                        trade_date=check_d,
                        target_code=sym.code,
                        timeout=3.0,
                    )
                    if margins:
                        trade_dt = check_d
                        break
                except Exception:
                    failed = True
                    continue

            if margins:
                m = margins[0]
                is_stale = bool(m.meta and m.meta.is_stale)
                meta = SectionMeta(
                    source=m.meta.source if m.meta else source,
                    trade_date=trade_dt.isoformat() if trade_dt else None,
                    fetched_at=m.meta.fetched_at.isoformat() if m.meta and m.meta.fetched_at else None,
                    status="stale" if is_stale else "available",
                    is_stale=is_stale,
                )
                return TaiwanMarginData(
                    status="available",
                    margin_balance=m.margin_balance,
                    margin_change=m.margin_change,
                    short_balance=m.short_balance,
                    short_change=m.short_change,
                    short_margin_ratio=m.short_margin_ratio,
                    meta=meta,
                )
        except Exception as e:
            logger.debug("Margin aggregation skipped for %s: %s", sym.canonical, e)
            failed = True

        if not sessions:
            reason = "no confirmed Taiwan trading session is available in the persisted daily store"
        elif failed:
            reason = (
                f"official margin/short lookup failed or returned no row for {sym.code} "
                f"across {len(attempted)} confirmed sessions"
            )
        else:
            reason = (
                f"official margin/short source returned no row for {sym.code} "
                f"across {len(attempted)} confirmed sessions"
            )

        return TaiwanMarginData(
            status="unavailable",
            meta=SectionMeta(
                source=source,
                trade_date=attempted[0].isoformat() if attempted else None,
                status="unavailable",
                is_stale=False,
                fallback_reason=reason,
            ),
        )

    def _aggregate_factors(
        self,
        inst: TaiwanInstitutionalData,
        margin: TaiwanMarginData,
    ) -> TaiwanFactorsData:
        """Collate factors from institutional and margin sections."""
        has_any = (
            inst.status == "available"
            or margin.status == "available"
        )
        if not has_any:
            return TaiwanFactorsData(
                status="unavailable",
                meta=SectionMeta(
                    source="factors_pipeline",
                    status="unavailable",
                    is_stale=False,
                    fallback_reason=(
                        "institutional and margin inputs are unavailable; deterministic factors were not computed"
                    ),
                ),
            )

        return TaiwanFactorsData(
            status="available",
            foreign_net_5d=inst.foreign_net_5d,
            investment_trust_net_5d=inst.investment_trust_net_5d,
            dealer_net_5d=inst.dealer_net_5d,
            margin_balance_change=margin.margin_change,
            short_margin_ratio=margin.short_margin_ratio,
            meta=SectionMeta(
                source="factors_pipeline",
                trade_date=inst.meta.trade_date if inst.meta else None,
                status="available",
                is_stale=False,
            ),
        )

    def _aggregate_market_context(self, exchange: str) -> TaiwanMarketContext:
        """Read the exchange benchmark from the existing persisted index store."""
        ex = exchange.upper()
        if ex == "TPEX":
            symbol = "TPEX_INDEX"
            name = "櫃買指數"
        else:
            symbol = "TAIEX"
            name = "發行量加權股價指數"

        from app.taiwan.benchmark_store import latest_benchmark
        from app.taiwan.daily_update import resolve_target_latest_trading_date

        official = latest_benchmark(symbol)
        if official:
            return TaiwanMarketContext(
                benchmark_symbol=symbol,
                benchmark_name=name,
                close=official["close"],
                change=official["change"],
                # This context reports percent points, not fractions.
                change_pct=official["change_pct"] * 100 if official["change_pct"] is not None else None,
                meta=SectionMeta(
                    source=official["source"],
                    trade_date=official["date"].isoformat(),
                    status="available",
                    is_stale=official["date"] < resolve_target_latest_trading_date(),
                ),
            )

        return TaiwanMarketContext(
            benchmark_symbol=symbol,
            benchmark_name=name,
            close=None,
            change=None,
            change_pct=None,
            meta=SectionMeta(
                source="persisted:kline_index_daily",
                status="unavailable",
                is_stale=False,
                fallback_reason=f"persisted benchmark {symbol} is unavailable",
            ),
        )

    def _aggregate_monitor_summary(self, symbol_str: str) -> TaiwanMonitorSummary:
        """Find active rules configured for this symbol."""
        try:
            all_rules = self.monitor_engine.list_rules()
            matched = [r for r in all_rules if r.symbol == symbol_str]
            active = [r for r in matched if r.enabled]
            return TaiwanMonitorSummary(
                rule_count=len(matched),
                active_count=len(active),
                rules=[
                    {
                        "rule_id": r.rule_id,
                        "name": r.name,
                        "rule_type": r.rule_type.value,
                        "threshold": r.threshold,
                        "enabled": r.enabled,
                        "severity": r.severity.value,
                    }
                    for r in matched
                ],
            )
        except Exception as e:
            logger.warning("Monitor summary error for %s: %s", symbol_str, e)
            return TaiwanMonitorSummary()

    def _aggregate_recent_alerts(self, symbol_str: str) -> list[TaiwanRecentAlert]:
        """Fetch recent alerts for this symbol."""
        from app.config import settings
        from app.services import alert_store
        alerts: list[TaiwanRecentAlert] = []
        try:
            raw_alerts = alert_store.list_recent(settings.data_dir, days=7, limit=200)
            for a in raw_alerts:
                if a.get("symbol") == symbol_str or a.get("rule_symbol") == symbol_str:
                    ts = a.get("ts", 0)
                    dt_str = datetime.fromtimestamp(ts / 1000.0, tz=taipei_now().tzinfo).isoformat() if ts else ""
                    alerts.append(
                        TaiwanRecentAlert(
                            alert_id=str(a.get("alert_id", a.get("id", ""))),
                            rule_id=str(a.get("rule_id", "")),
                            rule_name=str(a.get("rule_name", a.get("name", ""))),
                            rule_type=str(a.get("rule_type", a.get("type", ""))),
                            severity=str(a.get("severity", "warning")),
                            trigger_price=a.get("trigger_price", a.get("price")),
                            trigger_value=a.get("trigger_value"),
                            message=str(a.get("message", "")),
                            triggered_at=dt_str,
                        )
                    )
            # Limit to 10
            return alerts[:10]
        except Exception as e:
            logger.debug("Recent alerts aggregation error for %s: %s", symbol_str, e)
            return []


# Global singleton instance
_detail_service: TaiwanStockDetailService | None = None


def get_taiwan_stock_detail_service() -> TaiwanStockDetailService:
    global _detail_service
    if _detail_service is None:
        _detail_service = TaiwanStockDetailService()
    return _detail_service
