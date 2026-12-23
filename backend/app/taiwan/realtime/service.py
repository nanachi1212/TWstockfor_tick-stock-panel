"""Taiwan Realtime Market Data Service.

Orchestrates multi-tier real-time data fetching, in-memory caching,
rate limiting protection, freshness / stale detection, and fallback chain.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import replace
from datetime import date, datetime
from datetime import time as dt_time
from typing import Any

from app.taiwan.enrichment.models import SourceMeta
from app.taiwan.realtime.calendar import (
    TAIPEI_TZ,
    TaiwanTradingCalendar,
    taipei_now,
)
from app.taiwan.realtime.mis_provider import TwseMisRealtimeProvider
from app.taiwan.realtime.models import (
    MarketStatus,
    RealtimeFreshnessPolicy,
    RealtimeStatus,
    TaiwanRealtimeQuote,
)
from app.taiwan.realtime.yahoo_provider import YahooRealtimeProvider
from app.taiwan.symbol import TaiwanSymbol, parse_symbol

logger = logging.getLogger(__name__)

# Canonical close time for Taiwan market (13:30 Taipei)
_MARKET_CLOSE_TIME = dt_time(13, 30, 0)

# Yahoo runs at least 15 minutes behind, so it cannot improve on a price younger than this.
_YAHOO_DELAY_SECONDS = 900.0


class TaiwanRealtimeService:
    """Thread-safe Real-time Quotation Service with 3-level Fallback Chain."""

    def __init__(
        self,
        cache_ttl_seconds: float = 3.0,
        freshness_policy: RealtimeFreshnessPolicy | None = None,
        trading_calendar: TaiwanTradingCalendar | None = None,
        mis_provider: TwseMisRealtimeProvider | None = None,
        yahoo_provider: YahooRealtimeProvider | None = None,
    ) -> None:
        self.cache_ttl_seconds = cache_ttl_seconds
        self.freshness_policy = freshness_policy or RealtimeFreshnessPolicy()
        self.trading_calendar = trading_calendar or TaiwanTradingCalendar()
        self.mis_provider = mis_provider or TwseMisRealtimeProvider()
        self.yahoo_provider = yahoo_provider or YahooRealtimeProvider()

        # In-memory hot cache: (canonical, market_session) -> (monotonic_expiry, quote)
        self._cache: dict[tuple[str, str], tuple[float, TaiwanRealtimeQuote]] = {}
        self._lock = threading.Lock()

        # Metrics
        self.cache_hits = 0
        self.cache_misses = 0
        self.provider_requests = 0


    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()

    def health_metadata(self) -> list[dict[str, Any]]:
        """Read observed quote provenance without triggering provider requests."""
        with self._lock:
            # Cache keys are session-scoped; only the newest observation per
            # symbol describes the current state (an intraday stale entry must
            # not outlive a newer post-close quote).
            latest: dict[str, TaiwanRealtimeQuote] = {}
            for _, quote in self._cache.values():
                seen = latest.get(quote.symbol)
                if seen is None or str(quote.source_meta.fetched_at) >= str(seen.source_meta.fetched_at):
                    latest[quote.symbol] = quote
            quotes = list(latest.values())
        now = taipei_now()
        # Same rule as get_quotes(): quote age only matters during the open
        # session; after the close the last match time is the latest price.
        session = self.trading_calendar.get_market_status(now, require_verified_trading_day=True)
        in_session = session in (MarketStatus.OPEN, MarketStatus.SCHEDULED_OPEN_UNVERIFIED)
        result = []
        for quote in quotes:
            meta = quote.source_meta.to_dict()
            stamp = quote.quote_time
            if stamp is not None and in_session:
                stamp = stamp.replace(tzinfo=TAIPEI_TZ) if stamp.tzinfo is None else stamp
                age = (now - stamp).total_seconds()
                meta["is_stale"] = meta["is_stale"] or (
                    age > self.freshness_policy.get_threshold_for_source(meta["source"])
                )
            result.append(meta)
        return result

    def _quote_at(self, quote: TaiwanRealtimeQuote, now: datetime, session: MarketStatus) -> TaiwanRealtimeQuote:
        meta = quote.source_meta
        if session not in (MarketStatus.OPEN, MarketStatus.SCHEDULED_OPEN_UNVERIFIED) or not quote.quote_time:
            return quote
        age = (now - quote.quote_time).total_seconds()
        if meta.is_stale or age <= self.freshness_policy.get_threshold_for_source(meta.source):
            return quote
        status = RealtimeStatus.STALE.value if meta.status == RealtimeStatus.REALTIME.value else meta.status
        return replace(quote, source_meta=replace(meta, is_stale=True, is_realtime=False, status=status))

    @staticmethod
    def _supersedes(previous: TaiwanRealtimeQuote, new: TaiwanRealtimeQuote, today: date) -> bool:
        """Whether an already delivered price of today is later than the one just fetched.

        A slow MIS answers with older snapshots, or times out and leaves the ~20 min delayed
        Yahoo price; neither may turn the shown price back.
        """
        if previous.last_price is None or previous.quote_time is None or previous.quote_time.date() != today:
            return False
        return new.quote_time is None or previous.quote_time > new.quote_time

    def get_quotes(
        self,
        symbols: list[TaiwanSymbol | str],
        force_refresh: bool = False,
        daily_kline_fallback_fn: Any | None = None,
    ) -> dict[str, TaiwanRealtimeQuote]:
        """Fetch quotes in batch for specified symbols adhering to fallback chain.

        Fallback Order:
          1. In-memory Hot Cache (if fresh and not force_refresh)
          2. Primary Provider: TWSE MIS (Live L1/L2)
          3. Secondary Provider: Yahoo Finance
          4. Latest Daily K-Line (if daily_kline_fallback_fn provided)
        """
        if not symbols:
            return {}

        now_mono = time.monotonic()
        now_tpe = taipei_now()
        cur_market_status = self.trading_calendar.get_market_status(
            now_tpe, require_verified_trading_day=True,
        )
        parsed_symbols = [s if isinstance(s, TaiwanSymbol) else parse_symbol(s) for s in symbols]
        cache_hits: dict[str, TaiwanRealtimeQuote] = {}
        to_fetch: list[TaiwanSymbol] = []

        # 1. Check in-memory cache (scoped by market session to prevent cross-session leakage)
        with self._lock:
            for ts in parsed_symbols:
                canonical = ts.canonical
                cache_key = (canonical, cur_market_status.value)
                if not force_refresh and cache_key in self._cache:
                    expiry, cached_quote = self._cache[cache_key]
                    if now_mono < expiry:
                        cache_hits[canonical] = cached_quote
                        self.cache_hits += 1
                        continue
                self.cache_misses += 1
                to_fetch.append(ts)

        if not to_fetch:
            return {sym: self._quote_at(q, now_tpe, cur_market_status) for sym, q in cache_hits.items()}

        results: dict[str, TaiwanRealtimeQuote] = {}
        # 2. Primary Provider: TWSE MIS
        self.provider_requests += 1
        fetched_quotes: dict[str, TaiwanRealtimeQuote] = {}
        try:
            fetched_quotes = self.mis_provider.fetch_quotes(to_fetch)
        except Exception as e:
            logger.warning("Primary MIS provider failed: %s", e)

        # Confirm today as trading day if first-party MIS provides verified quotes for today
        has_first_party_today = any(
            q.trade_date == now_tpe.date() and not q.source_meta.is_stale
            for q in fetched_quotes.values()
        )
        if has_first_party_today and now_tpe.weekday() < 5 and now_tpe.date() not in self.trading_calendar.known_holidays:
            self.trading_calendar.add_trading_day(now_tpe.date())
            cur_market_status = self.trading_calendar.get_market_status(
                now_tpe, require_verified_trading_day=True,
            )

        for sym, q in fetched_quotes.items():
            q.market_status = cur_market_status.value
            results[sym] = q

        missing_after_primary = []
        with self._lock:
            for ts in to_fetch:
                if ts.canonical in results:
                    continue
                _, previous = self._cache.get((ts.canonical, cur_market_status.value), (0.0, None))
                if (previous is not None and previous.last_price is not None and previous.quote_time is not None
                        and (now_tpe - previous.quote_time).total_seconds() < _YAHOO_DELAY_SECONDS):
                    results[ts.canonical] = previous  # Its age is judged again on delivery.
                else:
                    missing_after_primary.append(ts)

        # 3. Secondary Provider: Yahoo Finance
        if missing_after_primary:
            self.provider_requests += 1
            try:
                yahoo_quotes = self.yahoo_provider.fetch_quotes(missing_after_primary)
                for sym, q in yahoo_quotes.items():
                    q.market_status = cur_market_status.value
                    results[sym] = q
            except Exception as e:
                logger.warning("Secondary Yahoo provider failed: %s", e)

        missing_after_secondary = [ts for ts in to_fetch if ts.canonical not in results]

        # 4. Latest Daily K-Line Fallback
        if missing_after_secondary and daily_kline_fallback_fn:
            for ts in missing_after_secondary:
                try:
                    daily_row = daily_kline_fallback_fn(ts.canonical)
                    if daily_row:
                        now_tpe = taipei_now()
                        raw_date = daily_row.get("date")

                        # Timestamp safety: derive from daily row date, never use fetch time
                        if isinstance(raw_date, date):
                            t_date = raw_date
                            # Derive quote_time at canonical 13:30 close
                            daily_quote_time = datetime.combine(
                                t_date, _MARKET_CLOSE_TIME, tzinfo=TAIPEI_TZ,
                            )
                            fallback_reason = "All realtime & snapshot sources failed; fell back to latest Daily K"
                        else:
                            # Date missing or unreliable — refuse to fake
                            t_date = now_tpe.date()
                            daily_quote_time = None
                            fallback_reason = (
                                "All realtime & snapshot sources failed; fell back to latest Daily K; "
                                "daily row date missing, refused to fake quote timestamp"
                            )

                        meta = SourceMeta(
                            source="daily_kline",
                            source_url="",
                            fetched_at=now_tpe.isoformat(),
                            trade_date=t_date,
                            status=RealtimeStatus.DAILY_FALLBACK.value,
                            is_realtime=False,
                            fallback_reason=fallback_reason,
                            available_fields=("last_price", "prev_close", "volume"),
                            is_stale=True,
                            source_type="local_store",
                            freshness_class="daily_cached",
                            is_best_effort=False,
                            documented_sla=False,
                        )
                        results[ts.canonical] = TaiwanRealtimeQuote(
                            symbol=ts.canonical,
                            name=ts.canonical,
                            exchange=ts.exchange,
                            last_price=daily_row.get("close"),
                            prev_close=daily_row.get("prev_close"),
                            open=daily_row.get("open"),
                            high=daily_row.get("high"),
                            low=daily_row.get("low"),
                            change=daily_row.get("change"),
                            change_pct=daily_row.get("change_pct"),
                            volume=daily_row.get("volume"),
                            amount=daily_row.get("amount"),
                            quote_time=daily_quote_time,
                            trade_date=t_date,
                            market_status=cur_market_status.value,
                            source_meta=meta,
                        )
                except Exception as e:
                    logger.debug("Daily fallback failed for %s: %s", ts.canonical, e)

        delivered_at = taipei_now()
        with self._lock:
            for sym, new in results.items():
                _, previous = self._cache.get((sym, cur_market_status.value), (0.0, None))
                if previous is not None and self._supersedes(previous, new, delivered_at.date()):
                    results[sym] = previous
        quotes = {sym: self._quote_at(q, delivered_at, cur_market_status) for sym, q in (cache_hits | results).items()}
        with self._lock:
            expiry = time.monotonic() + self.cache_ttl_seconds
            for sym in results:
                self._cache[(sym, cur_market_status.value)] = (expiry, quotes[sym])
        return quotes


_default_service: TaiwanRealtimeService | None = None


def get_realtime_service() -> TaiwanRealtimeService:
    """Get or instantiate global singleton TaiwanRealtimeService."""
    global _default_service
    if _default_service is None:
        _default_service = TaiwanRealtimeService()
    return _default_service

