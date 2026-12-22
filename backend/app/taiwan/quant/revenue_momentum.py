"""Monthly-revenue factors from the official 24-month history; higher is better.

* ``revenue_high_12m``: latest due month / highest month of the last twelve.
* ``revenue_acceleration``: YoY growth of the last 3 months minus that of the last 12.

Both are null when a month they need is missing or their denominator is not positive. An
official zero or negative latest month is kept: it ranks last instead of being excluded.
"""
from __future__ import annotations

from collections.abc import Iterable

import polars as pl

from app.taiwan.monthly_revenue_evidence import RevenueHistory, shift_period

FACTOR_VERSION = "tw-revenue-momentum-factors-v1"
FEATURES = ("revenue_high_12m", "revenue_acceleration")


def _factors(months: dict[str, int], due: str) -> dict[str, float | None]:
    revenue = [months.get(shift_period(due, back)) for back in range(24)]

    def growth(count: int) -> float | None:
        now, before = revenue[:count], revenue[12:12 + count]
        if None in now or None in before or sum(before) <= 0:
            return None
        return sum(now) / sum(before) - 1

    year = revenue[:12]
    high = None if None in year or max(year) <= 0 else year[0] / max(year)
    recent, annual = growth(3), growth(12)
    return {"revenue_high_12m": high,
            "revenue_acceleration": None if recent is None or annual is None else recent - annual}


def build_revenue_factors(history: RevenueHistory, symbols: Iterable[str]) -> pl.DataFrame:
    """One row per symbol; an issuer without a complete history has null factors."""
    if history.status != "available":
        raise ValueError(f"revenue_history_{history.status}")
    return pl.DataFrame(
        [{"symbol": symbol, **_factors(history.values.get(symbol.split(".")[0], {}), history.due_period)}
         for symbol in sorted(symbols)],
        schema={"symbol": pl.String, **dict.fromkeys(FEATURES, pl.Float64)},
    ).with_columns(pl.lit(history.due_period).alias("revenue_period"))
