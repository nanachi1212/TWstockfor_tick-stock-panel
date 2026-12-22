"""Deterministic equal-weight percentile scorer shared by live and evaluation runs."""
from __future__ import annotations

import itertools
import math
from collections.abc import Callable
from typing import TypedDict


class CompositeRank(TypedDict):
    score: float
    feature_percentiles: dict[str, float]


def deterministic_percentiles(values: dict[str, float]) -> dict[str, float]:
    ordered = sorted(values, key=lambda symbol: (values[symbol], symbol))
    return {symbol: (index + 1) / len(ordered) for index, symbol in enumerate(ordered)}


def shared_percentiles(values: dict[str, float]) -> dict[str, float]:
    """Like ``deterministic_percentiles``, but equal values share their average rank."""
    ordered = sorted(values, key=values.__getitem__)
    result: dict[str, float] = {}
    first = 1
    for _, tied in itertools.groupby(ordered, key=values.__getitem__):
        symbols = list(tied)
        result.update(dict.fromkeys(symbols, (first + (len(symbols) - 1) / 2) / len(ordered)))
        first += len(symbols)
    return result


def rank_equal_weight_features(
    rows: list[dict[str, object]], features: tuple[str, ...],
    percentile_rule: Callable[[dict[str, float]], dict[str, float]] = deterministic_percentiles,
) -> dict[str, CompositeRank]:
    """Apply the live deterministic equal-weight percentile scorer to one day."""
    if not features:
        raise ValueError("composite scorer requires at least one feature")
    symbols: set[str] = set()
    values: dict[str, dict[str, float]] = {feature: {} for feature in features}
    for row in rows:
        symbol = row.get("symbol")
        if not isinstance(symbol, str) or symbol in symbols:
            raise ValueError("composite scorer requires unique string symbols")
        symbols.add(symbol)
        for feature in features:
            value = row.get(feature)
            if (not isinstance(value, int | float) or isinstance(value, bool)
                    or not math.isfinite(float(value))):
                raise ValueError(f"composite scorer requires finite {feature}")
            values[feature][symbol] = float(value)
    percentiles = {feature: percentile_rule(values[feature]) for feature in features}
    return {
        symbol: {
            "score": sum(percentiles[feature][symbol] for feature in features) / len(features),
            "feature_percentiles": {
                feature: percentiles[feature][symbol] for feature in features
            },
        }
        for symbol in sorted(symbols)
    }
