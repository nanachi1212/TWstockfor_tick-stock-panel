"""Local research snapshot; no HTTP, strategy admission or current-master join."""

from __future__ import annotations

import threading
from collections import OrderedDict
from datetime import date, timedelta
from functools import cache
from pathlib import Path
from typing import Any, Literal

import polars as pl
from pydantic import BaseModel, Field

from app.taiwan.benchmark_store import TaiwanBenchmarkStore
from app.taiwan.corporate_actions import CorporateActionEvent, CorporateActionStore
from app.taiwan.daily_store import TaiwanDailyStore
from app.taiwan.daily_update import resolve_target_latest_trading_date
from app.taiwan.fundamentals import TaiwanFundamentalStore
from app.taiwan.market_breadth import (
    BreadthWindowCache,
    MarketBreadthStats,
    PriceMatrix,
    accumulate_ad_line,
    calculate_breadth,
)
from app.taiwan.market_valuation import MarketValuationStats, calculate_valuation
from app.taiwan.pit_universe import PitUniverse, classification_since
from app.taiwan.realtime.calendar import TaiwanTradingCalendar, taipei_now

Market = Literal["TWSE", "TPEX", "composite"]
Sections = Literal["breadth", "valuation", "all"]
#: Calendar days read before the requested date: 60 sessions of history, each with a
#: 52-week window. Corporate-action coverage is kept at least this long.
BREADTH_HISTORY_DAYS = 550


class BreadthValuationResponse(BaseModel):
    contract_version: Literal[1] = 1
    generated_at: str
    requested_as_of: date
    as_of: date | None = None
    market: Market
    sections: Sections = "all"
    status: str
    stale: bool = False
    history: list[MarketBreadthStats] = Field(default_factory=list)
    latest: MarketBreadthStats | None = None
    valuation: MarketValuationStats | None = None
    warnings: list[str] = Field(default_factory=list)
    usage_scope: Literal["descriptive_history"] = "descriptive_history"
    strategy_lab_eligible: Literal[False] = False


_SNAPSHOT_LOCK = threading.Lock()
_SNAPSHOTS: OrderedDict[tuple[Any, ...], BreadthValuationResponse] = OrderedDict()
_SNAPSHOT_LIMIT = 8


def fundamental_store() -> TaiwanFundamentalStore:
    from app.config import settings

    return TaiwanFundamentalStore(Path(settings.data_dir))


class MarketBreadthValuationService:
    def __init__(self, *, daily: TaiwanDailyStore | None = None,
                 universe: PitUniverse | None = None,
                 benchmarks: TaiwanBenchmarkStore | None = None,
                 actions: CorporateActionStore | None = None,
                 fundamentals: TaiwanFundamentalStore | None = None,
                 calendar: TaiwanTradingCalendar | None = None) -> None:
        self.daily = daily or TaiwanDailyStore()
        self.universe = universe or PitUniverse()
        self.benchmarks = benchmarks or TaiwanBenchmarkStore()
        self.actions = actions or CorporateActionStore()
        self.fundamentals = fundamentals or fundamental_store()
        self.calendar = calendar or TaiwanTradingCalendar()

    def cached_snapshot(self, as_of: date | None = None, market: Market = "composite",
                        days: int = 20, sections: Sections = "all") -> BreadthValuationResponse:
        """Reuse a computed snapshot until a stored input or the expected session changes.

        The identity is taken before computing, so a write during the computation
        makes the next request recompute. Callers must not mutate the response.
        """
        if sections == "valuation":
            return self.snapshot(as_of, market, days, sections)
        with _SNAPSHOT_LOCK:  # concurrent requests wait for one computation
            now = taipei_now()
            key = (as_of or now.date(), resolve_target_latest_trading_date(
                calendar=self.calendar, as_of_dt=now, evidence_store=self.universe.census),
                as_of is None, market, days, sections, self._input_generation(sections))
            cached = _SNAPSHOTS.get(key)
            if cached is None:
                cached = _SNAPSHOTS[key] = self.snapshot(as_of, market, days, sections)
                while len(_SNAPSHOTS) > _SNAPSHOT_LIMIT:
                    _SNAPSHOTS.popitem(last=False)
            _SNAPSHOTS.move_to_end(key)
            return cached

    def _input_generation(self, sections: Sections) -> tuple[Any, ...]:
        from app.taiwan.beginner_selection import _path_generation

        paths = [self.daily._data_dir, self.universe.census._data_dir,
                 self.universe.classification._data_dir, self.benchmarks.path,
                 self.actions.path, self.actions.path.with_name("coverage.json")]
        if sections == "all":
            paths.append(self.fundamentals.path)
        return tuple(_path_generation(path) for path in paths)

    def snapshot(self, as_of: date | None = None, market: Market = "composite",
                 days: int = 20, sections: Sections = "all") -> BreadthValuationResponse:
        now = taipei_now()
        requested = as_of or now.date()
        if not 1 <= days <= 60:
            raise ValueError("history must be between 1 and 60 sessions")
        if sections not in {"breadth", "valuation", "all"}:
            raise ValueError("unsupported research sections")
        # Share daily-update's publication cutoff and census/calendar evidence.
        # Unknown weekdays remain expected; only verified closures are skipped.
        freshness_target = as_of or resolve_target_latest_trading_date(
            calendar=self.calendar, as_of_dt=now, evidence_store=self.universe.census)
        if sections == "valuation":
            return self._valuation_snapshot(requested, market, explicit_date=as_of is not None,
                                            freshness_target=freshness_target)
        start = requested - timedelta(days=BREADTH_HISTORY_DAYS)
        prices = self.daily.read_range(None, start, requested).select(
            "symbol", "date", "high", "low", "close")
        benchmark = self.benchmarks.read().filter(pl.col("date") <= requested)
        exchanges = ("TWSE", "TPEX") if market == "composite" else (market,)
        sessions: dict[str, list[date]] = {}
        unresolved: dict[str, set[date]] = {}
        for exchange in exchanges:
            index_symbol = "TAIEX" if exchange == "TWSE" else "TPEX_INDEX"
            dates = set(prices.filter(pl.col("symbol").str.ends_with(f".{exchange}"))["date"].to_list())
            dates.update(benchmark.filter(pl.col("symbol") == index_symbol)["date"].to_list())
            dates.update(self.universe.sessions(exchange, start, requested))
            sessions[exchange] = sorted(d for d in dates if start <= d <= requested)
            unresolved[exchange] = set()
            cursor = start
            while cursor <= requested:
                if cursor not in dates:
                    evidence = self.universe.census.day_evidence(exchange, cursor, calendar=self.calendar)
                    if evidence.status == "trading":
                        sessions[exchange].append(cursor)
                    elif evidence.status == "unresolved":
                        unresolved[exchange].add(cursor)
                cursor += timedelta(days=1)
            sessions[exchange] = sorted(set(sessions[exchange]))
        targets = sorted(set(d for dates in sessions.values() for d in dates))[-days:]
        warnings = ["依可觀測日 K 計算的研究統計；已驗證個股資格仍不證明完整歷史普通股 universe。",
                    "無可驗證首次發布時間，僅供描述性歷史研究，不可接 Strategy Lab。",
                    "估值為個股中位數；composite 合併同交易日樣本，不等於官方指數本益比。",
                    "A/D Line 以本次查詢首個可比較交易日為起點，資料中斷後另起區段。"]
        response = BreadthValuationResponse(generated_at=taipei_now().isoformat(),
                                           requested_as_of=requested, market=market,
                                           sections=sections, status="unavailable", warnings=warnings)
        if not targets:
            return response

        action_coverage = self.actions.read_verified_coverage()

        @cache
        def actions_for_window(first: date, last: date) -> tuple[CorporateActionEvent, ...] | None:
            if action_coverage is None or action_coverage[0] > first or action_coverage[1] < last:
                return None
            events = tuple(e for e in action_coverage[2] if first <= e.effective_date <= last)
            # A covered source with an unusable identified event invalidates
            # that symbol only; normalization owns the per-symbol exclusion.
            return events

        census = self.universe.census.read_range(None, targets[0], targets[-1])
        classification = classification_since(self.universe.classification.read(), targets[0])
        window_cache = BreadthWindowCache()
        matrix = PriceMatrix(prices)
        for day in targets:
            truth = self.universe.as_of(day, observed=census, classification=classification)
            eligibility = {r["market_symbol"]: (r["instrument_type"], r["instrument_type_status"])
                           for r in truth.iter_rows(named=True)}
            verified_stocks = [s for s, state in eligibility.items() if state == ("stock", "verified")]
            stamps = census.filter(pl.col("date") == day)["retrieved_at"].drop_nulls().to_list()
            response.history.append(calculate_breadth(
                prices, day=day, market=market, sessions=sessions,
                prices=matrix,
                window_cache=window_cache,
                eligibility=eligibility, verified_observed_stocks=verified_stocks,
                unresolved_days=unresolved, actions_for_window=actions_for_window,
                source=["taiwan_daily_store", "historical_classification", "official_daily_snapshot",
                        "taiwan_benchmark_store", "corporate_action_store"],
                retrieved_at=max(stamps, default=None),
            ))
        accumulate_ad_line(response.history)
        response.latest = response.history[-1]
        response.as_of = targets[-1]
        # As-of is never silently substituted: old snapshots remain visibly stale.
        response.stale = response.as_of < freshness_target
        expected = set(prices.filter(pl.col("date") == response.as_of)["symbol"].to_list())
        if sections == "all":
            response.valuation = calculate_valuation(self.fundamentals.load(), day=response.as_of,
                                                    market=market, expected_symbols=expected)
        metrics = list(response.latest.metrics.values())
        if response.valuation is not None:
            metrics += list(response.valuation.metrics.values())
        response.status = "unavailable" if all(m.value is None for m in metrics) else (
            "partial" if any(m.status != "available" for m in metrics) else "available")
        return response

    def _valuation_snapshot(self, requested: date, market: Market, *,
                            explicit_date: bool, freshness_target: date) -> BreadthValuationResponse:
        """Valuation reads saved fundamentals and one raw session, never breadth."""
        records = self.fundamentals.load()
        exchanges = {"TWSE", "TPEX"} if market == "composite" else {market}
        dates = [date.fromisoformat(r.period_end) for r in records
                 if r.dataset == "valuation" and r.period_end <= requested.isoformat()
                 and r.symbol.rsplit(".", 1)[-1] in exchanges]
        target = requested if explicit_date else max(dates, default=None)
        response = BreadthValuationResponse(
            generated_at=taipei_now().isoformat(), requested_as_of=requested, as_of=target,
            market=market, sections="valuation", status="unavailable",
            stale=target is not None and target < freshness_target,
            warnings=["無可驗證首次發布時間，僅供描述性歷史研究，不可接 Strategy Lab。",
                      "估值為同交易日個股中位數，不等於官方指數本益比。"])
        if target is not None:
            prices = self.daily.read_range(None, target, target)
            response.valuation = calculate_valuation(records, day=target, market=market,
                                                    expected_symbols=set(prices["symbol"].to_list()))
            response.status = response.valuation.status
        return response
