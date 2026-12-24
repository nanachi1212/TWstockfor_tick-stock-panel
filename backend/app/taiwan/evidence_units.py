"""Unit conversion for numbers handed to the AI.

Stores keep share counts in shares and money in TWD. Given 1,147,558 with no unit, the model wrote
"114.8 萬張" (1,000 times too large). Convert in code and spell the unit out; never ask the model to.
"""

from __future__ import annotations

from typing import Any

LOTS_NOTE = "單位為張（1 張 = 1,000 股，已換算完成，直接加上「張」即可，不可再換算）"
TWD_100M_NOTE = "單位為億元（已換算完成，直接加上「億元」即可，不可再換算）"


def shares_to_lots(shares: float | None) -> float | None:
    """Shares -> board lots; three decimals keep a single share, so a small count never reads as zero."""
    return None if shares is None else round(float(shares) / 1000.0, 3)


def twd_to_100m(amount: float | None) -> float | None:
    """TWD -> 億元 (1e8); four decimals keep small companies' revenue readable."""
    return None if amount is None else round(float(amount) / 1e8, 4)


def twd_text(amount: float | None) -> str | None:
    """TWD -> "12,608 億元", ready to copy. Given the bare number, models added their own comma and wrote
    "1,260.80 億元" (ten times too small)."""
    if amount is None:
        return None
    value = float(amount) / 1e8
    decimals = 0 if abs(value) >= 1000 else 2 if abs(value) >= 1 else 4
    return f"{value:,.{decimals}f} 億元"


# Share-count fields of the beginner technical panel, by section.
_PANEL_SHARE_FIELDS = {
    "volume": ("today_volume", "average_20d"),
    "institutional": ("total_net_5d", "foreign_net_5d", "investment_trust_net_5d", "dealer_net_5d"),
    "margin": ("margin_balance", "margin_change", "short_balance", "short_change"),
}


def technical_panel_for_ai(panel: dict[str, Any] | None) -> dict[str, Any] | None:
    """Copy of a dumped technical panel with share counts in lots and their unit stated."""
    if panel is None:
        return None
    converted = dict(panel)
    for section, fields in _PANEL_SHARE_FIELDS.items():
        values = panel.get(section)
        if isinstance(values, dict):
            converted[section] = {
                **values,
                **{field: shares_to_lots(values[field]) for field in fields if field in values},
                "units": f"{'、'.join(fields)} {LOTS_NOTE}。",
            }
    flow = panel.get("inner_outer")
    if isinstance(flow, dict):
        converted["inner_outer"] = {
            **flow,
            "trade_volume": shares_to_lots(flow.get("trade_volume")),
            "trade_value": twd_to_100m(flow.get("trade_value")),
            **{side: [(price, shares_to_lots(size)) for price, size in flow.get(side) or []] for side in ("bids", "asks")},
            "units": f"trade_volume 與 bids、asks 的委託量{LOTS_NOTE}；trade_value {TWD_100M_NOTE}；inner_pct、outer_pct 已是百分比數值。",
        }
    return converted


# Unit of observed / baseline (and delta) for each abnormal signal type.
_LOT_SIGNALS = {"VOLUME_SPIKE", "FOREIGN_FLOW_SPIKE", "TRUST_FLOW_SPIKE", "MARGIN_SURGE", "SHORT_SURGE"}
_SIGNAL_UNITS = {
    "TURNOVER_SPIKE": f"observed、baseline {TWD_100M_NOTE}；ratio 為倍數。",
    "PRICE_MOVE": "observed 為當日漲跌幅，已是百分比數值（例如 3 代表 3%）。",
    "SHORT_MARGIN_RATIO_SPIKE": "observed、baseline 為券資比，已是百分比數值（例如 3 代表 3%）；delta 為百分點。",
    "PRICE_FLOW_DIVERGENCE": f"observed 為當日漲跌幅，已是百分比數值（例如 3 代表 3%）；baseline 為外資買賣超，{LOTS_NOTE}。",
    "RELATIVE_STRENGTH_OUTLIER": (
        "observed 為個股近 5 日報酬減同產業平均的百分點；baseline 為同產業近 5 日平均報酬，已是百分比數值（例如 3 代表 3%）。"
    ),
    **dict.fromkeys(_LOT_SIGNALS, f"observed、baseline {LOTS_NOTE}；ratio 為倍數。"),
}


def signal_values_for_ai(
    signal_type: str, observed: float | None, baseline: float | None,
) -> dict[str, Any]:
    """observed / baseline of one abnormal signal in readable units, plus the unit text."""
    if signal_type in _LOT_SIGNALS:
        observed, baseline = shares_to_lots(observed), shares_to_lots(baseline)
    elif signal_type == "TURNOVER_SPIKE":
        observed, baseline = twd_to_100m(observed), twd_to_100m(baseline)
    elif signal_type == "PRICE_FLOW_DIVERGENCE":
        baseline = shares_to_lots(baseline)
    values: dict[str, Any] = {"observed": observed, "baseline": baseline}
    if unit := _SIGNAL_UNITS.get(signal_type):
        values["units"] = unit
    return values
