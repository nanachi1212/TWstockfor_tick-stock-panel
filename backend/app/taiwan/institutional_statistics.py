"""Current institutional statistics over canonical stores; no estimated amounts."""
from __future__ import annotations

from datetime import date
from math import isfinite
from typing import Literal

import polars as pl
from pydantic import BaseModel

from app.taiwan.daily_store import TaiwanDailyStore
from app.taiwan.daily_update import resolve_target_latest_trading_date
from app.taiwan.enrichment.factors import INVESTORS, compute_institutional_window
from app.taiwan.institutional_store import TaiwanInstitutionalStore
from app.taiwan.observed_universe import ObservedUniverseStore
from app.taiwan.realtime.calendar import TaiwanTradingCalendar
from app.taiwan.research_metrics import ResearchMetric, research_metric, research_sessions
from app.taiwan.snapshot_cache import SnapshotCache, input_generation
from app.taiwan.universe import TaiwanSecurityMaster, get_security_master

InstitutionalWindow = Literal[5, 10, 20, 45, 60]
VALID_FLOW_STATUSES = ["official", "available"]
PAGE_SIZE = 50


class InvestorStatistics(BaseModel):
    net_shares: ResearchMetric
    net_lots: ResearchMetric
    net_volume_ratio: ResearchMetric
    buy_streak: ResearchMetric
    sell_streak: ResearchMetric
    streak_capped: bool


class InstitutionalStatisticsRow(BaseModel):
    symbol: str
    name: str
    exchange: str
    investors: dict[str, InvestorStatistics]


class InstitutionalStatisticsSnapshot(BaseModel):
    date: str
    window: InstitutionalWindow
    sessions: list[str]
    universe: str = "active_supported_stocks_and_etfs"
    aggregates: list[InstitutionalStatisticsRow]
    securities: list[InstitutionalStatisticsRow]
    #: Matching securities before paging; ``page`` is None when all of them are included.
    total: int
    page: int | None = None


class InstitutionalFlowDay(BaseModel):
    date: str
    foreign: float | None
    investment_trust: float | None
    dealer: float | None


class InstitutionalFlowSeries(BaseModel):
    date: str
    window: InstitutionalWindow
    unit: str = "lots"
    universe: str = "active_supported_stocks_and_etfs"
    days: list[InstitutionalFlowDay]


_SNAPSHOTS: SnapshotCache[InstitutionalStatisticsSnapshot] = SnapshotCache(2)


class TaiwanInstitutionalStatisticsService:
    def __init__(
        self, institutional_store: TaiwanInstitutionalStore | None = None,
        daily_store: TaiwanDailyStore | None = None,
        security_master: TaiwanSecurityMaster | None = None,
        calendar: TaiwanTradingCalendar | None = None,
        evidence_store: ObservedUniverseStore | None = None,
    ) -> None:
        self.store = institutional_store or TaiwanInstitutionalStore()
        self.daily = daily_store or TaiwanDailyStore()
        self.master = security_master or get_security_master()
        self.calendar = calendar or TaiwanTradingCalendar()
        self.evidence = evidence_store or ObservedUniverseStore()

    def get_snapshot(
        self, target_date: date | None = None, window: InstitutionalWindow = 5,
    ) -> InstitutionalStatisticsSnapshot:
        target = target_date or resolve_target_latest_trading_date(self.calendar)
        sessions, master, flows, daily, complete_dates = self._load(target, window)
        symbols = master["symbol"].to_list()
        grouped_flows = {key[0]: frame for key, frame in flows.partition_by("symbol", as_dict=True).items()} if not flows.is_empty() else {}
        grouped_daily = {key[0]: frame for key, frame in daily.partition_by("symbol", as_dict=True).items()} if not daily.is_empty() else {}
        securities = [self._row(
            r["symbol"], r["name"], r["exchange"], [r["symbol"]],
            grouped_flows.get(r["symbol"], pl.DataFrame()),
            grouped_daily.get(r["symbol"], pl.DataFrame()), sessions, target, complete_dates,
        ) for r in master.sort("symbol").iter_rows(named=True)]
        aggregates = []
        for exchange in ("ALL", "TWSE", "TPEX"):
            scope = symbols if exchange == "ALL" else master.filter(pl.col("exchange") == exchange)["symbol"].to_list()
            sub = flows.filter(pl.col("symbol").is_in(scope)) if not flows.is_empty() else flows
            prices = daily.filter(pl.col("symbol").is_in(scope)) if not daily.is_empty() else daily
            aggregates.append(self._row(exchange, exchange, exchange, scope, sub, prices, sessions, target, complete_dates))
        return InstitutionalStatisticsSnapshot(
            date=str(target), window=window, sessions=[str(d) for d in sessions],
            aggregates=aggregates, securities=securities, total=len(securities),
        )

    def get_page(
        self, target_date: date | None, window: InstitutionalWindow, *, page: int,
        investor: str, exchange: str = "ALL", query: str = "",
    ) -> InstitutionalStatisticsSnapshot:
        """One page of the snapshot, largest net buy of ``investor`` first, unknown values last."""
        target = target_date or resolve_target_latest_trading_date(self.calendar)
        full = _SNAPSHOTS.get(
            lambda: (target, window, input_generation([
                self.store._data_dir, self.daily._data_dir, self.evidence._data_dir, self.master.cache_path])),
            lambda: self.get_snapshot(target, window))
        needle = query.strip()
        rows = [row for row in full.securities
                if exchange in ("ALL", row.exchange) and needle in f"{row.symbol} {row.name}"]

        def order(row: InstitutionalStatisticsRow) -> tuple[bool, float, str]:
            value = row.investors[investor].net_shares.value
            return value is None, -(value or 0.0), row.symbol

        rows.sort(key=order)
        page = min(page, max(1, -(-len(rows) // PAGE_SIZE)))
        return full.model_copy(update={
            "securities": rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE], "total": len(rows), "page": page})

    def get_chip_ranking_inputs(
        self, target_date: date, *, flow_window: int = 5, streak_window: int = 20,
    ) -> tuple[list[date], dict[str, dict[str, float | None]]]:
        """Return only the shared flow metrics consumed by chip ranking.

        Building public research snapshots also creates coverage models and
        aggregate rows that this internal consumer does not use. Keep the same
        canonical load, validity filters, window calculation, and completeness
        rules while avoiding that unused model construction.
        """
        window = max(flow_window, streak_window)
        sessions, master, flows, _, complete_dates = self._load(target_date, window)
        flow_sessions = sessions[-flow_window:]
        grouped_flows = {
            key[0]: frame for key, frame in flows.partition_by("symbol", as_dict=True).items()
        } if not flows.is_empty() else {}
        metrics: dict[str, dict[str, float | None]] = {}
        for symbol in master["symbol"].to_list():
            security_flows = grouped_flows.get(symbol, pl.DataFrame())
            flow = compute_institutional_window(security_flows, flow_sessions, complete_dates)
            streak = compute_institutional_window(security_flows, sessions[-streak_window:], complete_dates)
            nets = [flow[investor]["net_shares"] for investor in INVESTORS]
            metrics[symbol] = {
                "institutional_net_5d": sum(nets) if None not in nets else None,
                "foreign_buy_streak": streak["foreign"]["buy_streak"],
                "trust_buy_streak": streak["investment_trust"]["buy_streak"],
            }
        return flow_sessions, metrics

    def get_market_flow_series(
        self, target_date: date | None = None, window: InstitutionalWindow = 20,
    ) -> InstitutionalFlowSeries:
        """Daily net lots per investor summed over the current stock/ETF universe.

        The master holds only currently listed securities, so the universe is
        today's, not each day's. A session is None unless both exchanges
        published and no stored row for the universe was rejected; a total
        that silently drops a row would look complete.
        """
        # Expected session first: a missing latest refresh stays a None bar.
        target = target_date or resolve_target_latest_trading_date(self.calendar)
        sessions, master, flows, _, complete_dates = self._load(target, window)
        raw = self.store.read_range(master["symbol"].to_list(), sessions[0], target)
        rejected = set(raw.filter(pl.col("date").is_in(sessions) & ~(
            pl.col("status").is_in(VALID_FLOW_STATUSES) & (pl.col("trade_date") == pl.col("date"))
            & ~pl.col("has_discrepancy").fill_null(False)
            & pl.all_horizontal([pl.col(f"{i}_net").is_not_null() for i in INVESTORS])
        ).fill_null(True))["date"].to_list()) if not raw.is_empty() else set()
        totals = {r["date"]: r for r in flows.group_by("date").agg(
            [pl.col(f"{i}_net").sum() for i in INVESTORS]).iter_rows(named=True)} if not flows.is_empty() else {}
        usable = complete_dates - rejected
        return InstitutionalFlowSeries(date=str(target), window=window, days=[InstitutionalFlowDay(
            date=str(d), **{i: totals[d][f"{i}_net"] / 1000 if d in usable else None for i in INVESTORS},
        ) for d in sessions])

    def _load(
        self, target: date, window: int,
    ) -> tuple[list[date], pl.DataFrame, pl.DataFrame, pl.DataFrame, set[date]]:
        known = set(self.store.available_dates()) | set(self.daily.available_dates())
        sessions = research_sessions(target, window, known, self.calendar, self.evidence)
        master = self.master.to_dataframe(supported_only=True).filter(
            (pl.col("listing_status") == "active")
            & pl.col("instrument_type").is_in(["stock", "etf"])
        )
        symbols = master["symbol"].to_list()
        flows = self.store.read_range(symbols, sessions[0], target)
        daily = self.daily.read_range(symbols, sessions[0], target)
        if not flows.is_empty():
            flows = flows.filter(
                pl.col("date").is_in(sessions)
                & pl.col("status").is_in(VALID_FLOW_STATUSES)
                & (pl.col("trade_date") == pl.col("date"))
                & ~pl.col("has_discrepancy").fill_null(False)
            )
        if not daily.is_empty():
            daily = daily.filter(pl.col("date").is_in(sessions))
        complete_dates: set[date] = set()
        # T86 / TPEx dailyTrade omit securities without institutional trades, so
        # per-symbol coverage never proves completeness. The refresh stores a date
        # only when both exchanges publish; a date is complete once each exchange
        # has valid rows. A symbol's own missing row still breaks its streak.
        exchanges = {"TWSE", "TPEX"}
        if not flows.is_empty() and set(master["exchange"].unique().to_list()) == exchanges:
            valid = flows.filter(pl.all_horizontal(
                [pl.col(f"{i}_net").is_not_null() for i in INVESTORS]
            )).join(master.select("symbol", "exchange"), on="symbol")
            published = valid.group_by("date").agg(pl.col("exchange").n_unique().alias("n"))
            complete_dates = set(published.filter(pl.col("n") == len(exchanges))["date"].to_list())
        return sessions, master, flows, daily, complete_dates

    def _row(
        self, symbol: str, name: str, exchange: str, symbols: list[str],
        flows: pl.DataFrame, daily: pl.DataFrame, sessions: list[date],
        target: date, complete_dates: set[date],
    ) -> InstitutionalStatisticsRow:
        daily_aggregate = flows if len(symbols) == 1 else flows.group_by("date").agg([
            pl.when(pl.col(f"{i}_net").count() > 0).then(pl.col(f"{i}_net").sum())
            .otherwise(None).alias(f"{i}_net") for i in INVESTORS
        ]) if not flows.is_empty() else pl.DataFrame()
        calculated = compute_institutional_window(daily_aggregate, sessions, complete_dates)
        flow_rows = flows.to_dicts()
        volumes = {(r["symbol"], r["date"]): float(r["volume"]) for r in daily.iter_rows(named=True)
                   if r.get("volume") is not None and isfinite(float(r["volume"])) and r["volume"] >= 0}
        sources = sorted({r["source"] for r in flow_rows if r.get("source")}) or ["taiwan_institutional_store"]
        investors = {}
        for investor in INVESTORS:
            stats = calculated[investor]
            valid = [r for r in flow_rows if r.get(f"{investor}_net") is not None]
            days = stats["coverage_dates"]
            complete = set(sessions) <= complete_dates
            net = research_metric(stats["net_shares"], "shares", target, sessions, days, len(symbols), len(valid), sources, complete=complete)
            lots = net.model_copy(update={"value": net.value / 1000 if net.value is not None else None, "unit": "lots"})
            # Numerator and denominator use exactly the same security-date pairs.
            matched = [r for r in valid if (r["symbol"], r["date"]) in volumes]
            volume = sum(volumes[(r["symbol"], r["date"])] for r in matched)
            ratio = sum(r[f"{investor}_net"] for r in matched) / volume if volume > 0 else None
            ratio_dates = {r["date"] for r in matched}
            ratio_metric = research_metric(ratio, "ratio", target, sessions, ratio_dates, len(symbols), len(matched), [*sources, "taiwan_daily_store:volume_shares"], complete=complete)
            streak_args = (target, sessions, days, len(symbols), len(valid), sources)
            investors[investor] = InvestorStatistics(
                net_shares=net, net_lots=lots, net_volume_ratio=ratio_metric,
                buy_streak=research_metric(stats["buy_streak"], "sessions", *streak_args, complete=complete),
                sell_streak=research_metric(stats["sell_streak"], "sessions", *streak_args, complete=complete),
                streak_capped=stats["streak_capped"],
            )
        return InstitutionalStatisticsRow(symbol=symbol, name=name, exchange=exchange, investors=investors)
