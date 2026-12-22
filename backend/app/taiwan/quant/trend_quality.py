"""Trend-quality factors for one decision session, from raw bars and explicit events.

Three price factors, each read over the same 241 confirmed trading sessions:

* ``high_proximity_240d``: adjusted close / highest adjusted high of 240 sessions.
* ``risk_adjusted_momentum_120d``: 120-session return / (daily std x sqrt(120)).
* ``low_volatility_60d``: minus the 60-session daily standard deviation.

Higher is better for all three. Standard deviations are population values.
"""
from __future__ import annotations

import math
from collections.abc import Iterable
from datetime import date

import polars as pl

from app.taiwan.adjust import adjust_indicator_history, reject_presentation
from app.taiwan.corporate_actions import PRICE_COLUMNS, CorporateActionEvent
from app.taiwan.providers.taiwan_values import market_close

FACTOR_VERSION = "tw-trend-quality-factors-v1"
FEATURES = ("high_proximity_240d", "risk_adjusted_momentum_120d", "low_volatility_60d")
WARMUP_SESSIONS = 241
_REQUIRED = {"symbol", "date", *PRICE_COLUMNS, "amount"}


def build_trend_quality_panel(
    history: pl.DataFrame, *, events: Iterable[CorporateActionEvent], as_of: date,
) -> pl.DataFrame:
    """One row per symbol quoted on ``as_of``; an unprovable factor is null, never zero.

    The caller proves that a symbol's bars are the exchange's consecutive sessions.
    ``factor_status`` names why the ranking factors are missing.
    """
    reject_presentation(history)
    if not set(history.columns) >= _REQUIRED or history.schema["date"] != pl.Date:
        raise ValueError("trend quality requires raw daily OHLC and amount")
    if history.select(pl.struct("symbol", "date").is_duplicated().any()).item():
        raise ValueError("daily dates must be unique per symbol")
    raw = history.filter(pl.col("date") <= as_of).select("symbol", "date", *PRICE_COLUMNS, "amount")
    raw = raw.sort("symbol", "date").group_by("symbol", maintain_order=True).tail(WARMUP_SESSIONS)
    window, unverified = adjust_indicator_history(raw, events, as_of)
    window = window.with_columns(
        (pl.col("close") / pl.col("close").shift(1).over("symbol") - 1).alias("_return"),
        pl.all_horizontal((pl.col(c).is_finite() & (pl.col(c) > 0)).fill_null(False)
                          for c in PRICE_COLUMNS).alias("_priced"))

    def mean(column: str, sessions: int) -> pl.Expr:
        values = pl.col(column).tail(sessions)
        return pl.when((values.count() == sessions) & values.is_finite().all()).then(values.mean())

    rows = window.group_by("symbol", maintain_order=True).agg(
        pl.col("date").last(), pl.len().alias("_sessions"), pl.col("_priced").all(),
        (pl.col("close").last() / pl.col("high").tail(240).max()).alias("high_proximity_240d"),
        (pl.col("close").last() / pl.col("close").tail(121).first() - 1).alias("momentum_120d"),
        (pl.col("close").last() / pl.col("close").tail(21).first() - 1).alias("momentum_20d"),
        pl.col("_return").tail(120).std(ddof=0).alias("volatility_120d"),
        pl.col("_return").tail(60).std(ddof=0).alias("volatility_60d"),
        mean("close", 20).alias("ma20"), mean("amount", 20).alias("adv20_twd"),
    ).filter(pl.col("date") == as_of)
    verified = ~pl.col("symbol").is_in(list(unverified))
    ready = verified & pl.col("_priced") & (pl.col("_sessions") == WARMUP_SESSIONS)
    price_columns = ("high_proximity_240d", "momentum_120d", "momentum_20d", "volatility_120d", "volatility_60d")
    return rows.with_columns(
        (pl.col("momentum_120d") / (pl.col("volatility_120d") * math.sqrt(120))).alias("risk_adjusted_momentum_120d"),
        (-pl.col("volatility_60d")).alias("low_volatility_60d"),
    ).with_columns(
        *(pl.when(ready & pl.col(c).is_finite()).then(pl.col(c)).alias(c)
          for c in (*price_columns, "risk_adjusted_momentum_120d", "low_volatility_60d")),
        pl.when(verified).then(pl.col("ma20")).alias("ma20"),
        pl.when(verified).then(pl.lit("verified")).otherwise(pl.lit("data_insufficient")).alias("adjustment_status"),
        pl.when(~verified).then(pl.lit("adjustment_unverified"))
        .when(pl.col("_sessions") < WARMUP_SESSIONS).then(pl.lit("insufficient_history"))
        .when(~pl.col("_priced")).then(pl.lit("session_without_price"))
        .otherwise(pl.lit("available")).alias("factor_status"),
        pl.lit("pit_feature").alias("usage_scope"),
        pl.lit(market_close(as_of).isoformat()).alias("adjustment_as_of"),
        pl.lit(FACTOR_VERSION).alias("factor_version"),
    ).drop("_sessions", "_priced").sort("symbol")
