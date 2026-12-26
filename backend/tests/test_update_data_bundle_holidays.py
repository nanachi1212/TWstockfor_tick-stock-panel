"""The data bundle job must treat official weekday holidays as closed days."""
from __future__ import annotations

import importlib.util
from datetime import date
from pathlib import Path

from app.taiwan import trading_day_evidence

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "update_data_bundle.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("update_data_bundle", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_official_holiday_is_not_a_session(monkeypatch):
    monkeypatch.setattr(
        trading_day_evidence,
        "fetch_twse_closures",
        lambda year: frozenset({date(2026, 12, 25)}) if year == 2026 else frozenset(),
    )
    calendar = _load_script().official_calendar(date(2026, 12, 26))
    assert calendar.is_trading_day(date(2026, 12, 25)) is False
    assert calendar.is_trading_day(date(2026, 12, 24)) is None


def test_early_january_also_loads_last_year(monkeypatch):
    years: list[int] = []
    monkeypatch.setattr(
        trading_day_evidence,
        "fetch_twse_closures",
        lambda year: years.append(year) or frozenset(),
    )
    _load_script().official_calendar(date(2027, 1, 2))
    assert years == [2026, 2027]


def test_schedule_failure_keeps_weekdays_unresolved(monkeypatch):
    def boom(year):
        raise OSError("offline")

    monkeypatch.setattr(trading_day_evidence, "fetch_twse_closures", boom)
    calendar = _load_script().official_calendar(date(2026, 12, 26))
    assert calendar.is_trading_day(date(2026, 12, 25)) is None
