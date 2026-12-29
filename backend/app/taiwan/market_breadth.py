"""Descriptive breadth over observable bars, with independent eligibility evidence.

No current security master is consulted. Verified historical stock eligibility
does not certify a complete historical listing universe (suspended stocks may
be absent from the census). Price normalization remains owned by adjust.py.
"""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from copy import copy
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any, Literal

import numpy as np
import polars as pl
from pydantic import BaseModel, Field

from app.taiwan.adjust import adjust_prices_as_of
from app.taiwan.corporate_actions import CorporateActionEvent

OBSERVED_LABEL = "依可觀測日 K 計算的研究統計"
MetricStatus = Literal["available", "partial", "unavailable"]


@dataclass(frozen=True)
class _VerifiedWindow:
    start: date
    end: date
    columns: tuple[str, ...]


@dataclass
class BreadthWindowCache:
    """One immutable input snapshot only; never shared across requests/refreshes.

    Adjusted windows can extend only when no new event is effective; later
    anchors never serve earlier dates. Failed windows are not cached, so
    shorter windows retry.
    """

    normalized: dict[str, _VerifiedWindow] = field(default_factory=dict)
    #: Raw prices with the windows listed in ``normalized`` replaced by adjusted ones.
    adjusted: PriceMatrix | None = None


class PriceMatrix:
    """Raw high/low/close of one request as symbol x date arrays (NaN = no value)."""

    def __init__(self, daily: pl.DataFrame) -> None:
        symbols = daily.select(pl.col("symbol").unique().sort()).with_row_index("_row")
        dates = daily.select(pl.col("date").unique().sort()).with_row_index("_col")
        cells = daily.join(symbols, on="symbol", maintain_order="left").join(
            dates, on="date", maintain_order="left")
        rows, cols = cells["_row"].to_numpy(), cells["_col"].to_numpy()
        self._symbols: list[str] = symbols["symbol"].to_list()
        self._row = {symbol: i for i, symbol in enumerate(self._symbols)}
        self._col: dict[date, int] = {day: i for i, day in enumerate(dates["date"].to_list())}
        shape = (len(self._row), len(self._col))
        self._present = np.zeros(shape, dtype=bool)
        self._present[rows, cols] = True
        self._values: dict[str, np.ndarray] = {}
        for name in ("high", "low", "close"):
            self._values[name] = np.full(shape, np.nan)
            self._values[name][rows, cols] = cells[name].cast(pl.Float64).fill_null(float("nan")).to_numpy()
        self._first = dict(daily.group_by("symbol").agg(pl.col("date").min()).iter_rows())

    def copy(self) -> PriceMatrix:
        result = copy(self)
        result._values = {name: values.copy() for name, values in self._values.items()}
        return result

    def replace_window(self, symbol: str, raw: PriceMatrix, frame: pl.DataFrame,
                       columns: Sequence[str]) -> None:
        """Set ``columns`` of one symbol from ``frame``; every other cell returns to raw."""
        row, cols = self._row[symbol], [self._col[d] for d in frame["date"].to_list()]
        for name, values in self._values.items():
            values[row] = raw._values[name][row]
            if name in columns:
                values[row, cols] = frame[name].to_numpy()

    def symbols_on(self, day: date) -> list[str]:
        col = self._col.get(day)
        return [] if col is None else [self._symbols[i] for i in np.flatnonzero(self._present[:, col])]

    def window(self, name: str, symbols: Sequence[str], days: Sequence[date]) -> np.ndarray:
        return self._values[name][np.ix_([self._row[s] for s in symbols], [self._col[d] for d in days])]

    def bars(self, symbol: str, days: Sequence[date]) -> list[dict[str, Any]]:
        row = self._row[symbol]
        return [{"symbol": symbol, "date": d,
                 **{name: float(values[row, self._col[d]]) for name, values in self._values.items()}}
                for d in days]

    def check_window(self, symbols: Sequence[str], days: Sequence[date], columns: Sequence[str],
                     day: date) -> tuple[list[str], Counter[str]]:
        """Symbols with a usable bar in every session, and why the others were excluded."""
        reasons: Counter[str] = Counter()
        known = [s for s in symbols if s in self._row] if all(d in self._col for d in days) else []
        full = set()
        if known:
            grid = np.ix_([self._row[s] for s in known], [self._col[d] for d in days])
            full = {s for s, ok in zip(known, self._present[grid].all(axis=1), strict=True) if ok}
        for symbol in symbols:
            if symbol not in full:
                reasons["insufficient_history" if self._first.get(symbol, day) > days[0]
                        else "missing_session_price"] += 1
        complete = [s for s in known if s in full]
        if not complete:
            return [], reasons
        usable = np.ones(len(complete), dtype=bool)
        for name in columns:
            values = self.window(name, complete, days)
            usable &= (np.isfinite(values) & (values > 0)).all(axis=1)
        if not usable.all():
            reasons["invalid_price"] += int((~usable).sum())
        return [s for s, ok in zip(complete, usable, strict=True) if ok], reasons


def _window_values(name: str, prices: PriceMatrix, symbols: Sequence[str],
                   days: Sequence[date]) -> list[float]:
    """Each symbol's contribution to one metric from complete, comparable windows."""
    if not symbols:
        return []
    column = {"new_high_52w": "high", "new_low_52w": "low"}.get(name, "close")
    window = prices.window(column, symbols, days)
    current = window[:, -1]
    if name == "new_high_52w":
        result = current > window[:, :-1].max(axis=1)
    elif name == "new_low_52w":
        result = current < window[:, :-1].min(axis=1)
    elif name.startswith("ma"):
        mean = window.mean(axis=1)
        result = current > mean
        # An array sum can round a flat stock's average below its own price; decide
        # such ties with Python's compensated sum.
        for i in np.flatnonzero(np.abs(current - mean) <= 1e-9 * current):
            result[i] = current[i] > sum(window[i].tolist()) / len(days)
    else:
        result = np.sign(current - window[:, -2])
    return result.astype(float).tolist()


class ResearchMetric(BaseModel):
    value: float | None = None
    included_count: int = 0
    excluded_count: int = 0
    excluded_reason_counts: dict[str, int] = Field(default_factory=dict)
    coverage: float | None = None
    status: MetricStatus = "unavailable"
    unit: str
    numerator: int | None = None


class MarketBreadthStats(BaseModel):
    as_of: date
    market: str
    source: list[str]
    retrieved_at: str | None = None
    price_retrieved_at_status: Literal["unavailable_in_legacy_daily_store"] = "unavailable_in_legacy_daily_store"
    eligibility_retrieved_at: str | None = None
    missing_markets: list[str] = Field(default_factory=list)
    available_at: str | None = None
    usage_scope: Literal["descriptive_history"] = "descriptive_history"
    strategy_lab_eligible: Literal[False] = False
    universe_status: Literal["observed"] = "observed"
    universe_label: str = OBSERVED_LABEL
    historical_eligibility_status: str
    eligibility_verified_count: int
    eligibility_unknown_count: int
    universe_complete: Literal[False] = False
    coverage_denominator: str = "observable_bars_and_verified_observed_stocks"
    metrics: dict[str, ResearchMetric]
    advances: int | None = None
    declines: int | None = None
    unchanged: int | None = None
    ad_segment_start: date | None = None


def metric(values: list[float], reasons: Counter[str], *, unit: str,
           ratio: bool = False) -> ResearchMetric:
    included, excluded = len(values), sum(reasons.values())
    total = included + excluded
    return ResearchMetric(
        value=(sum(values) / included if ratio else sum(values)) if included else None,
        included_count=included, excluded_count=excluded,
        excluded_reason_counts=dict(sorted(reasons.items())),
        coverage=included / total if total else None,
        status="partial" if included and excluded else "available" if included else "unavailable",
        unit=unit, numerator=int(sum(values)) if ratio and included else None,
    )


def calculate_breadth(
    daily: pl.DataFrame, *, day: date, market: str,
    sessions: Mapping[str, Sequence[date]],
    eligibility: Mapping[str, tuple[str | None, str]],
    verified_observed_stocks: Sequence[str],
    unresolved_days: Mapping[str, set[date]],
    actions_for_window: Callable[[date, date], tuple[CorporateActionEvent, ...] | None],
    source: list[str] | None = None, retrieved_at: str | None = None,
    prices: PriceMatrix | None = None,
    window_cache: BreadthWindowCache | None = None,
) -> MarketBreadthStats:
    if prices is None:
        prices = PriceMatrix(daily)
    exchanges = ("TWSE", "TPEX") if market == "composite" else (market,)
    candidates = {s for s in prices.symbols_on(day) if s.rsplit(".", 1)[-1] in exchanges}
    candidates.update(s for s in verified_observed_stocks if s.rsplit(".", 1)[-1] in exchanges)
    unknown = sum(eligibility.get(s, (None, "unknown"))[1] != "verified" for s in candidates)
    verified = sum(eligibility.get(s, (None, "unknown")) == ("stock", "verified") for s in candidates)
    candidates_by_exchange = {ex: sorted(s for s in candidates if s.rsplit(".", 1)[-1] == ex)
                              for ex in exchanges}
    metrics: dict[str, ResearchMetric] = {}
    signs: list[float] = []
    missing_markets = [ex for ex in exchanges if not any(s.endswith(f".{ex}") for s in candidates)]
    event_windows: dict[date, dict[str, list[CorporateActionEvent]] | None] = {}
    cache = window_cache if window_cache is not None else BreadthWindowCache()
    calendars = {ex: [d for d in sessions.get(ex, ()) if d <= day] for ex in exchanges}
    # A verified larger window at the same date anchor can serve a smaller
    # descriptive window. Failed windows never enter this per-request cache.
    for name, length in (("new_high_52w", 0), ("new_low_52w", 0), ("ma240", 240),
                         ("ma60", 60), ("ma20", 20), ("ad_net", 2)):
        values: list[float] = []
        reasons: Counter[str] = Counter()
        expected_by_exchange: dict[str, list[date]] = {}
        window_reasons: dict[str, str] = {}
        for exchange, calendar in calendars.items():
            if not calendar or calendar[-1] != day:
                window_reasons[exchange] = "missing_target_session"
                continue
            if length:
                expected = calendar[-length:]
                if len(expected) < length:
                    window_reasons[exchange] = "insufficient_history"
                    continue
            else:
                boundary = day - timedelta(weeks=52)
                prior = [d for d in calendar if d <= boundary]
                if not prior:
                    window_reasons[exchange] = "insufficient_history"
                    continue
                expected = [d for d in calendar if d >= prior[-1]]
            if any(expected[0] <= d <= day for d in unresolved_days.get(exchange, set())):
                window_reasons[exchange] = "calendar_unverified"
            else:
                expected_by_exchange[exchange] = expected
        for exchange, members in candidates_by_exchange.items():
            ordinary = [s for s in members if eligibility.get(s, (None, "unknown"))[1] != "verified"
                        or eligibility[s][0] == "stock"]
            if len(members) > len(ordinary):
                reasons["not_ordinary_stock"] += len(members) - len(ordinary)
            if not ordinary:
                continue
            if exchange in window_reasons:
                reasons[window_reasons[exchange]] += len(ordinary)
                continue
            expected = expected_by_exchange[exchange]
            start = expected[0]
            columns = ("close",) if length else ("high", "low", "close")
            complete, reasons_by_symbol = prices.check_window(ordinary, expected, columns, day)
            reasons.update(reasons_by_symbol)
            if not complete:
                continue
            if start not in event_windows:
                actions = actions_for_window(start, day)
                grouped: dict[str, list[CorporateActionEvent]] = {}
                if actions is not None:
                    for event in actions:
                        if start < event.effective_date <= day:
                            grouped.setdefault(event.symbol, []).append(event)
                event_windows[start] = grouped if actions is not None else None
            grouped_events = event_windows[start]
            if grouped_events is None:
                reasons["corporate_action_coverage_unavailable"] += len(complete)
                continue
            comparable = [s for s in complete if s not in grouped_events]
            values += _window_values(name, prices, comparable, expected)
            if cache.adjusted is None:
                cache.adjusted = prices.copy()
            normalized = []
            for symbol in complete:
                relevant = grouped_events.get(symbol)
                if not relevant:
                    continue
                cached = cache.normalized.get(symbol)
                if (cached is not None and cached.start <= start and cached.end <= day
                        and set(columns) <= set(cached.columns)
                        and not any(cached.end < e.effective_date <= day for e in relevant)):
                    # New raw bars after the last anchor need no adjustment when
                    # no event became effective. Existing rows keep that anchor's
                    # verified values, never values normalized at a future date.
                    cache.normalized[symbol] = replace(cached, end=day)
                else:
                    adjusted = adjust_prices_as_of(pl.DataFrame(prices.bars(symbol, expected)), as_of=day,
                                                   events=relevant, price_columns=columns)
                    if adjusted.status != "verified":
                        reasons["incomparable_corporate_action"] += 1
                        continue
                    cache.adjusted.replace_window(symbol, prices, adjusted.to_frame(), columns)
                    cache.normalized[symbol] = _VerifiedWindow(start, day, columns)
                normalized.append(symbol)
            values += _window_values(name, cache.adjusted, normalized, expected)
        metrics[name] = metric(values, reasons, unit="ratio" if name.startswith("ma") else "stocks",
                               ratio=name.startswith("ma"))
        if missing_markets and metrics[name].value is not None:
            metrics[name].status = "partial"
        if name == "ad_net":
            signs = values
    metrics["ad_line"] = metrics["ad_net"].model_copy(update={"value": None, "status": "unavailable"})
    metrics = {key: metrics[key] for key in ("ma20", "ma60", "ma240", "new_high_52w", "new_low_52w", "ad_net", "ad_line")}
    return MarketBreadthStats(
        as_of=day, market=market, source=source or ["taiwan_daily_store"],
        eligibility_retrieved_at=retrieved_at,
        missing_markets=missing_markets,
        historical_eligibility_status="verified" if candidates and not unknown else "unverified",
        eligibility_verified_count=verified, eligibility_unknown_count=unknown, metrics=metrics,
        advances=signs.count(1.0) if signs else None,
        declines=signs.count(-1.0) if signs else None,
        unchanged=signs.count(0.0) if signs else None,
    )


def accumulate_ad_line(history: list[MarketBreadthStats]) -> None:
    """Restart after gaps; never silently carry an A/D line across missing days."""
    running: float | None = None
    segment: date | None = None
    partial = False
    for item in history:
        net = item.metrics["ad_net"]
        if net.value is None:
            running, segment = None, None
            partial = False
        else:
            if running is None:
                running, segment = 0.0, item.as_of
            running += net.value
            partial = partial or net.status != "available"
        item.ad_segment_start = segment
        item.metrics["ad_line"] = net.model_copy(update={
            "value": running, "status": "partial" if partial and running is not None else net.status,
        })
