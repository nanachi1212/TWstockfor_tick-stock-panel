"""One current EOD freeze; this module has no historical date/model-fit CLI."""
from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

import polars as pl

from app.taiwan.benchmark_store import TaiwanBenchmarkStore
from app.taiwan.corporate_actions import CorporateActionEvent, CorporateActionStore
from app.taiwan.daily_store import TaiwanDailyStore
from app.taiwan.monthly_revenue_evidence import (
    MonthlyRevenueEvidenceStore,
    RevenueHistory,
    refresh_monthly_revenue_evidence,
)
from app.taiwan.observed_universe import ObservedUniverseCensus, ObservedUniverseStore
from app.taiwan.providers.corporate_actions import (
    SOURCE_URLS,
    CorporateActionProvider,
    CorporateActionSourceError,
)
from app.taiwan.quant import revenue_momentum
from app.taiwan.quant.baseline import (
    deterministic_percentiles,
    rank_equal_weight_features,
    shared_percentiles,
)
from app.taiwan.quant.data_health import current_live_readiness
from app.taiwan.quant.live_contract import (
    HORIZONS,
    LIVE_CONTRACT,
    LIVE_TIER,
    PRIMARY_LIVE_MODEL,
    SHADOW_LIVE_MODELS,
    LiveModel,
    LiveSignalBatch,
    TrendQualityModel,
    TrendRevenueModel,
    canonical_hash,
    signal_reason_metadata,
)
from app.taiwan.quant.live_store import LiveConflictError, LiveLedger, LiveRunBusyError
from app.taiwan.quant.live_universe import current_verified_universe
from app.taiwan.quant.panel import build_factor_panel
from app.taiwan.quant.regime import (
    RegimeThresholds,
    classify_market_regime,
    market_breadth_above_ma,
)
from app.taiwan.quant.revenue_momentum import build_revenue_factors
from app.taiwan.quant.trend_quality import build_trend_quality_panel
from app.taiwan.quant_eligibility import apply_policy_filters
from app.taiwan.realtime.calendar import (
    TaiwanTradingCalendar,
    TradingDayEvidence,
    taipei_now,
)
from app.taiwan.universe.service import TaiwanSecurityMaster

PRICE_COLUMNS = ("symbol", "date", "open", "high", "low", "close", "volume", "amount")
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LiveInputs:
    session: date
    cutoff: datetime
    master: pl.DataFrame
    observed: pl.DataFrame
    history: pl.DataFrame
    events: tuple[CorporateActionEvent, ...]
    action_coverage: dict[str, Any]
    session_evidence: tuple[TradingDayEvidence, ...]
    revenue: RevenueHistory | None = None
    #: TAIEX closes of the latest sessions; context only, never part of the ranking.
    index: pl.DataFrame | None = None


def _official_calendar(today: date, days: int = LiveModel.history_days) -> TaiwanTradingCalendar:
    """Seed closures from TWSE's official annual holiday schedule.

    Without it an official holiday on a weekday (e.g. 2026-10-09 National Day
    make-up holiday) stays "unresolved" and blocks every later live run. A failed
    schedule fetch keeps the old fail-closed behaviour.
    """
    from app.taiwan.trading_day_evidence import fetch_twse_closures

    holidays: set[date] = set()
    for year in range((today - timedelta(days=days)).year, today.year + 1):
        try:
            holidays |= fetch_twse_closures(year)
        except Exception as exc:
            logger.warning("TWSE holiday schedule %s unavailable: %s", year, type(exc).__name__)
    return TaiwanTradingCalendar(known_holidays=holidays)


def _history_evidence(
    history: pl.DataFrame, start: date, end: date, calendar: TaiwanTradingCalendar,
) -> tuple[list[TradingDayEvidence], list[tuple[date, str]]]:
    """Session facts for ``start``..``end``, plus the days whose sources contradict each other.

    A stored nonempty raw market observation proves a session, but a missing weekday
    never proves closure. Optional existing calendar evidence can fill a closure
    without waiting for historical backfill.
    """
    evidence, conflicts = [], []
    census_store = ObservedUniverseStore()
    for exchange in ("TWSE", "TPEX"):
        observed_days = set(history.filter(
            pl.col("symbol").str.ends_with("." + exchange) & (pl.col("close") > 0)
            & (pl.col("volume") > 0))["date"].to_list())
        cursor = start
        while cursor <= end:
            fact = census_store.day_evidence(exchange, cursor, calendar=calendar)
            if cursor in observed_days:
                if fact.status == "non_trading":
                    conflicts.append((cursor, exchange))
                    fact = TradingDayEvidence(cursor, exchange, "unresolved", "taiwan_daily_store",
                                              "conflicting_feature_session_evidence")
                else:
                    fact = TradingDayEvidence(cursor, exchange, "trading", "taiwan_daily_store",
                                              "raw_market_observation")
            evidence.append(fact)
            cursor += timedelta(days=1)
    return evidence, conflicts


def _regime_sessions(evidence: Iterable[TradingDayEvidence], session: date) -> list[date]:
    """The latest TWSE sessions the index trend needs, oldest first."""
    days = sorted(e.date for e in evidence
                  if e.exchange == "TWSE" and e.status == "trading" and e.date <= session)
    return days[-RegimeThresholds().min_sessions:]


def _market_index(evidence: Iterable[TradingDayEvidence], session: date) -> pl.DataFrame | None:
    """Index closes for the regime context. A failure here must never cost the day's list."""
    try:
        return TaiwanBenchmarkStore().taiex_closes(_regime_sessions(evidence, session))
    except Exception:
        logger.exception("TAIEX history could not be read; the market regime stays partial")
        return None


def _market_regime(inputs: LiveInputs, breadth: float | None) -> dict[str, Any]:
    """Frozen market context: verified only with an unbroken index window and breadth.

    The index carries no turnover, so that component always abstains. A window with a missing
    session is not shortened: the index components then stay data_insufficient.
    """
    sessions = _regime_sessions(inputs.session_evidence, inputs.session)
    index = inputs.index
    complete = (index is not None and len(sessions) == RegimeThresholds().min_sessions
                and sessions[-1] == inputs.session and index["date"].to_list() == sessions)
    if complete:
        history, source = index.select("date", "close"), "twse:MI_5MINS_HIST"
    else:
        history = pl.DataFrame({"date": [inputs.session], "close": [None]},
                               schema={"date": pl.Date, "close": pl.Float64})
        source = "index_history_unavailable"
    regime = classify_market_regime(
        history, as_of=inputs.session, breadth_above_ma20=breadth, source=source).describe()
    if complete:
        regime["index_history"] = {"symbol": "TAIEX", "start": sessions[0], "end": sessions[-1],
                                   "closes_hash": canonical_hash(history.to_dicts())}
    if complete and breadth is not None:
        regime["status"] = "verified"
    elif complete or breadth is not None:
        regime["status"] = "partial"
    else:
        regime.update(regime=None, status="data_insufficient")
    return regime


class StoredSessionEvidence:
    """Session evidence for read-only request paths: stored census partitions and local calendar rules.

    Unlike CurrentLiveSource.evidence it never fetches from the exchanges, so a dashboard
    poll cannot reach the network. A day with no stored proof stays "unresolved".
    """

    def __init__(self, store: ObservedUniverseStore | None = None,
                 calendar: TaiwanTradingCalendar | None = None) -> None:
        self.store = store or ObservedUniverseStore()
        self.calendar = calendar or TaiwanTradingCalendar()

    def evidence(self, day: date, exchange: str) -> TradingDayEvidence:
        return self.store.day_evidence(exchange, day, calendar=self.calendar)

    def close(self) -> None:
        """Nothing to release; mirrors CurrentLiveSource so callers can swap the two."""


class CurrentLiveSource:
    """Reuse official adapters without running/writing the historical worker.

    Fresh official market observations prove the current session and membership.
    Local raw history provides prior feature bars; current official bars replace
    the target date only in memory. Complete action range responses (including
    verified empty responses) are required before adjustment is attempted.
    """
    def __init__(self, *, daily: TaiwanDailyStore | None = None,
                 calendar: TaiwanTradingCalendar | None = None,
                 clock: Callable[[], datetime] = taipei_now) -> None:
        self.daily = daily or TaiwanDailyStore()
        self.clock = clock
        self.calendar = calendar or _official_calendar(clock().date())
        self.census = ObservedUniverseCensus()
        self.observations: dict[tuple[date, str], list[dict[str, Any]]] = {}
        self.action_cache: dict[tuple[date, date], tuple] = {}
        self.inputs: LiveInputs | None = None

    def close(self) -> None:
        self.census.close()

    def evidence(self, day: date, exchange: str) -> TradingDayEvidence:
        known = self.calendar.day_evidence(day, exchange)
        if known.status == "non_trading":
            return known
        key = (day, exchange)
        if key not in self.observations:
            rows = self._stored_observations(day, exchange)
            if rows is None:
                fetch = self.census.fetch_twse if exchange == "TWSE" else self.census.fetch_tpex
                rows = fetch(day)
            self.observations[key] = rows
        rows = self.observations[key]
        return TradingDayEvidence(day, exchange, "trading" if rows else "unresolved",
                                  "official_current_snapshot", "valid_market_rows" if rows else "unexplained_empty",
                                  self.clock())

    def _stored_observations(self, day: date, exchange: str) -> list[dict[str, Any]] | None:
        """The same official response the census already keeps, once a later session is known.

        The latest session is always read from the exchange: it has to prove itself.
        """
        if not any(later > day and rows for (later, _), rows in self.observations.items()):
            return None
        store = ObservedUniverseStore()
        if not store.has(exchange, day) or store.day_evidence(exchange, day).status != "trading":
            return None
        return store.read_range(exchange, day, day).to_dicts() or None

    def load(self, session: date) -> LiveInputs:
        """Collect once per session; comparison models build on the same evidence."""
        if self.inputs is None or self.inputs.session != session:
            self.inputs = self._collect(session)
        return self.inputs

    def _collect(self, session: date) -> LiveInputs:
        # Do not call ensure_loaded(): a stale local cache is not current evidence.
        master = TaiwanSecurityMaster()
        master.load_from_adapters()
        records = []
        for exchange in ("TWSE", "TPEX"):
            if self.evidence(session, exchange).status != "trading":
                raise ValueError("current_market_evidence_unavailable")
            records.extend({**r, "symbol": f'{r["raw_code"]}.{exchange}'}
                           for r in self.observations[(session, exchange)])
        observed = pl.DataFrame(records, infer_schema_length=None)
        # The window every model shares; see ExtendedSource for longer ones.
        start = session - timedelta(days=LiveModel.history_days)
        history = self.daily.read_range(None, start, session - timedelta(days=1))
        current = observed.select(PRICE_COLUMNS)
        history = pl.concat([history.select(PRICE_COLUMNS), current], how="diagonal_relaxed")
        evidence, conflicts = _history_evidence(history, start, session, self.calendar)
        if conflicts:
            raise ValueError("conflicting_feature_session_evidence")
        events, coverage = self.actions(start, session)
        index = _market_index(evidence, session)
        return LiveInputs(session, self.clock(), master.to_dataframe(), observed, history,
                          events, coverage, tuple(evidence), index=index)

    def actions(self, start: date, end: date):
        for (first, last), (known, known_coverage) in self.action_cache.items():
            if first <= start and end <= last:  # already read in this run
                return (tuple(e for e in known if start <= e.effective_date <= end),
                        {**known_coverage, "start": start, "end": end})
        coverage = {"status": "verified", "start": start, "end": end, "sources": sorted(SOURCE_URLS),
                    "retrieved_at": self.clock()}
        provider = CorporateActionProvider()
        events: list[CorporateActionEvent] = []
        try:
            for source in SOURCE_URLS:
                events.extend(provider.fetch(source, start, end))
        except CorporateActionSourceError:
            # The after-close refresh has just extended the digest-checked official snapshot; an
            # exchange that stops answering now must not cost the day's list.
            stored = CorporateActionStore().read_verified_window(start, end)
            if stored is None:
                raise
            logger.warning("Corporate actions read from the stored official snapshot", exc_info=True)
            events = list(stored)
            coverage.update(origin="stored_official_snapshot", retrieved_at=None)
        finally:
            provider.close()
        result = tuple(events), coverage
        self.action_cache[(start, end)] = result
        return result

    def outcome_prices(self, symbol: str, sessions: list[date]) -> pl.DataFrame:
        exchange = symbol.split(".")[1]
        rows = []
        for day in sessions:
            self.evidence(day, exchange)
            matches = [r for r in self.observations.get((day, exchange), ())
                       if f'{r["raw_code"]}.{exchange}' == symbol]
            if len(matches) == 1:
                rows.append({"symbol": symbol, "date": day, "close": matches[0]["close"]})
        return pl.DataFrame(rows, schema={"symbol": pl.String, "date": pl.Date, "close": pl.Float64})


class ExtendedSource:
    """The shared evidence plus the older days and official revenue one model needs.

    A missing older day, a slow page or a damaged local file blocks only that model.
    """
    def __init__(self, base: CurrentLiveSource, days: int) -> None:
        self.base = base
        self.days = days
        self.evidence = base.evidence

    def load(self, session: date) -> LiveInputs:
        inputs = self.base.load(session)
        start = session - timedelta(days=self.days)
        end = inputs.action_coverage["start"] - timedelta(days=1)
        if start > end:
            return replace(inputs, revenue=self.revenue_history(session), cutoff=self.base.clock())
        history = self.base.daily.read_range(None, start, end).select(PRICE_COLUMNS)
        # An older contradiction stays "unresolved": it blocks only a window that contains it.
        evidence, _ = _history_evidence(history, start, end, _official_calendar(session, self.days))
        # A year of exchange detail requests takes minutes; settled events come from the
        # digest-checked official local snapshot, the recent ones were just re-read.
        events = CorporateActionStore().read_verified_window(start, end)
        if events is None:
            events = self.base.actions(start, end)[0]
        revenue = self.revenue_history(session)
        return replace(
            inputs, cutoff=self.base.clock(), revenue=revenue,
            history=pl.concat([history, inputs.history], how="diagonal_relaxed"),
            events=(*events, *inputs.events),
            action_coverage={**inputs.action_coverage, "start": start},
            session_evidence=(*evidence, *inputs.session_evidence))

    def revenue_history(self, session: date) -> RevenueHistory | None:
        """Stored official history; fetch the missing pages when it is not complete yet."""
        try:
            store = MonthlyRevenueEvidenceStore()
            history = store.history_as_of(self.base.clock(), session=session)
            if history.status != "available":
                refresh_monthly_revenue_evidence(store)
                history = store.history_as_of(self.base.clock(), session=session)
            return history
        except Exception:
            logger.exception("Official revenue history could not be read")
            return None


def _factor_rows(
    raw: pl.DataFrame, inputs: LiveInputs, model: LiveModel,
) -> tuple[pl.DataFrame, list[dict[str, Any]]]:
    """Current factor rows of the model, plus the reasons for missing ones."""
    if isinstance(model, TrendQualityModel):
        rows = build_trend_quality_panel(raw, events=inputs.events, as_of=inputs.session).with_columns(
            pl.lit(model.policy_version).alias("policy_version"), pl.lit(LIVE_TIER).alias("universe_tier"))
        if isinstance(model, TrendRevenueModel):
            if inputs.revenue is None:
                raise ValueError("revenue_history_unavailable")
            if inputs.revenue.cutoff > inputs.cutoff:
                raise ValueError("revenue_history_after_cutoff")
            factors = build_revenue_factors(inputs.revenue, rows["symbol"].to_list())
            no_revenue = pl.any_horizontal(pl.col(feature).is_null() for feature in revenue_momentum.FEATURES)
            rows = rows.join(factors, on="symbol", how="left").with_columns(
                pl.when((pl.col("factor_status") == "available") & no_revenue)
                .then(pl.lit("revenue_history_incomplete")).otherwise(pl.col("factor_status")).alias("factor_status"))
        missing = rows.filter(pl.col("factor_status") != "available")
        return rows, missing.select("symbol", "date", pl.col("factor_status").alias("reason")).to_dicts()
    panel = build_factor_panel(raw, events=inputs.events, policy_version=model.policy_version,
                               factor_version=model.factor_version, universe_tier=LIVE_TIER,
                               as_of=inputs.session)
    return panel.values, panel.coverage.to_dicts()


def build_live_batch(inputs: LiveInputs, model: LiveModel) -> LiveSignalBatch:
    if not isinstance(inputs, LiveInputs):
        raise TypeError("live runner requires current source evidence, not OOS predictions")
    session = inputs.session
    coverage = inputs.action_coverage
    if (coverage.get("status") != "verified" or set(coverage.get("sources", ())) != set(SOURCE_URLS)
            or coverage["end"] < session or coverage["start"] > inputs.history["date"].min()):
        raise ValueError("corporate_action_coverage_unavailable")
    if inputs.cutoff.utcoffset() is None:
        raise ValueError("data cutoff must be timezone-aware")
    if any(e.retrieved_at > inputs.cutoff for e in inputs.events):
        raise ValueError("corporate_action_after_cutoff")
    universe = current_verified_universe(inputs.master, inputs.observed,
                                        session=session, cutoff=inputs.cutoff)
    if universe.is_empty():
        raise ValueError("current_verified_universe_unavailable")
    symbols = universe["symbol"].to_list()
    raw = inputs.history.filter(pl.col("symbol").is_in(symbols) & (pl.col("date") <= session))
    if not raw.filter(pl.col("date") == session).select(PRICE_COLUMNS).sort("symbol").equals(
            inputs.observed.filter(pl.col("symbol").is_in(symbols)).select(PRICE_COLUMNS).sort("symbol"),
            null_equal=True):
        raise ValueError("current prices differ from verified market evidence")
    if raw.select(pl.struct("symbol", "date").is_duplicated().any()).item():
        raise ValueError("duplicate feature history")
    latest, factor_coverage = _factor_rows(raw, inputs, model)
    if latest.is_empty():
        raise ValueError("current_factor_data_unavailable")
    rankable = (pl.col("adjustment_status") == "verified") & pl.all_horizontal(
        pl.col(f).is_not_null() & pl.col(f).is_finite() for f in model.features)
    warmup_sessions = model.min_warmup_sessions
    if latest.filter(rankable).is_empty():
        raise ValueError(
            f"ranking_features_data_insufficient:requires_{warmup_sessions}_verified_price_sessions")
    warmup = dict(raw.group_by("symbol").len().select("symbol", "len").iter_rows())
    adv = {r["symbol"]: r["adv20_twd"] for r in latest.to_dicts() if r["adv20_twd"] is not None}
    eligible = apply_policy_filters(
        universe, min_warmup_sessions=model.min_warmup_sessions, min_adv20_twd=model.min_adv20_twd,
        warmup_sessions=warmup, adv20_twd=adv)
    eligible_symbols = eligible["symbol"].to_list()
    features = latest.filter(pl.col("symbol").is_in(eligible_symbols))
    usable = features.filter(rankable)
    # Reject gapped symbol windows: suspensions/missing bars do not silently
    # change the session horizon. Compare with observed exchange-wide raw dates.
    complete = []
    exclusions = {}
    windows: dict[str, list[date]] = {}
    for exchange in sorted({symbol.split(".")[1] for symbol in usable["symbol"].to_list()}):
        facts = {e.date: e for e in inputs.session_evidence if e.exchange == exchange and e.date <= session}
        expected = sorted(day for day, e in facts.items() if e.status == "trading")[-warmup_sessions:]
        if expected:
            cursor = expected[0]
            while cursor <= session:
                if cursor not in facts or facts[cursor].status == "unresolved":
                    raise ValueError(f"feature_session_evidence_unresolved:{exchange}:{cursor}")
                cursor += timedelta(days=1)
        windows[exchange] = expected
    actual_sessions = dict(raw.sort("symbol", "date").group_by("symbol").agg(
        pl.col("date").tail(warmup_sessions)).iter_rows())
    for symbol in usable["symbol"].to_list():
        actual = actual_sessions[symbol]
        if actual == windows[symbol.split(".")[1]] and len(actual) == warmup_sessions:
            complete.append(symbol)
        else:
            exclusions[symbol] = "incomplete_trading_session_window"
    if isinstance(model, TrendQualityModel):
        pinned = set(usable.filter(pl.col("volatility_60d") < model.min_volatility_60d)["symbol"].to_list())
        exclusions.update(dict.fromkeys(sorted(pinned.intersection(complete)), "price_pinned"))
        complete = [symbol for symbol in complete if symbol not in pinned]
    usable = usable.filter(pl.col("symbol").is_in(complete))
    composite = rank_equal_weight_features(
        usable.sort("symbol").to_dicts(), model.features,
        shared_percentiles if model.share_tied_ranks else deterministic_percentiles)
    rows = []
    for row in usable.sort("symbol").to_dicts():
        ranked = composite[row["symbol"]]
        score = ranked["score"]
        rows.append({"symbol": row["symbol"], "score": score,
                     "momentum_20d": row["momentum_20d"], model.trend_feature: row[model.trend_feature],
                     "feature_percentiles": ranked["feature_percentiles"],
                     "selected": score >= model.min_rank and row[model.trend_feature] > 0})
    ordered = sorted(rows, key=lambda row: (-row["score"], row["symbol"]))
    for index, row in enumerate(ordered):
        row["rank"] = index + 1
    reference = dict(raw.filter(pl.col("date") == session).select("symbol", "close").iter_rows())
    names = {
        row["symbol"]: str(row.get("name") or "").strip()
        for row in inputs.master.to_dicts()
        if row.get("symbol")
    }
    signals = [{**row, "name": names.get(row["symbol"], ""),
                "reference_close": reference[row["symbol"]],
                "confidence": None, "confidence_status": "not_implemented",
                "probability": None, "risk_assessment": None, "risk_status": "not_implemented"}
               for row in ordered if row["selected"]][:model.top_n]
    if any(not signal.get("name") for signal in signals):
        raise ValueError("security_master_name_unavailable")
    signals = [{**signal, **signal_reason_metadata(signal, model)} for signal in signals]
    # A year of events is most of a snapshot; ineligible symbols cannot move this ranking.
    eligible_set = set(eligible_symbols)
    events = [event for event in inputs.events
              if not isinstance(model, TrendQualityModel) or event.symbol in eligible_set]
    breadth_rows = usable.join(raw.filter(pl.col("date") == session).select("symbol", "close"), on="symbol")
    regime = _market_regime(inputs, market_breadth_above_ma(breadth_rows, session))
    snapshot = {
        "contract": LIVE_CONTRACT, "signal_session": session, "data_cutoff": inputs.cutoff,
        "model": model.describe(), "feature_price_anchor": session,
        "verified_universe": universe.to_dicts(), "eligible_universe": eligible.to_dicts(),
        "ranking_universe": sorted(complete),
        "ranking_exclusions": exclusions,
        "session_evidence": [e.describe() for e in inputs.session_evidence],
        "features": features.to_dicts(), "factor_coverage": factor_coverage,
        "feature_snapshot_hash": canonical_hash(features.to_dicts()),
        "ranking": ordered, "signals": signals, "regime": regime,
        "raw_history_hash": canonical_hash(raw.to_dicts()),
        "raw_history_source": "taiwan_daily_store_raw+official_current_snapshot",
        "corporate_action_coverage": coverage,
        "corporate_actions": [event.to_dict() for event in events],
        "live_readiness": current_live_readiness(
            "verified",
            checks={
                "market_data": "verified",
                "factor_data": "verified",
                "trading_day": "verified",
                "corporate_actions": "verified",
                "session_completeness": "verified",
            },
        ),
        "usage_scope": "experimental_live", "validation_state": "unvalidated",
        "horizons": list(HORIZONS),
    }
    if isinstance(model, TrendRevenueModel):
        snapshot["revenue_history"] = {"due_period": inputs.revenue.due_period, "digest": inputs.revenue.digest,
                                       "observed_before": inputs.revenue.cutoff}
    return LiveSignalBatch(model, session, snapshot)


def run_current_live(*, source=None, ledger: LiveLedger | None = None,
                     model: LiveModel | None = None, record: bool = True) -> dict[str, Any]:
    own_source = source is None
    source = source or CurrentLiveSource()
    ledger = ledger or LiveLedger(evidence=source.evidence)
    model = model or PRIMARY_LIVE_MODEL
    loader = (ExtendedSource(source, model.history_days)
              if isinstance(source, CurrentLiveSource) and model.history_days > LiveModel.history_days else source)
    try:
        with ledger.construction_lock(model):
            metadata = ledger.activate(model)
            session = ledger.current_session()
            existing = ledger.read_run(model.key, session.isoformat())
            if existing:
                if existing["audit_status"] == "conflict":
                    raise LiveConflictError("existing signal identity has an unresolved conflict")
                result = {"status": "noop", "session": session.isoformat(),
                          "snapshot_hash": existing["snapshot_hash"]}
            else:
                inputs = loader.load(session)
                if inputs.session != session or inputs.cutoff > ledger.clock():
                    raise ValueError("live source session/cutoff mismatch")
                result = ledger.freeze(build_live_batch(inputs, model))
            result["model"] = metadata
    except LiveRunBusyError as exc:
        result = {"status": "skipped", "reason": str(exc)}
    except LiveConflictError as exc:
        result = {"status": "conflict", "reason": str(exc)}
    except ValueError as exc:
        result = {"status": "blocked", "reason": str(exc)}
    except Exception as exc:
        result = {"status": "blocked", "reason": f"live_source_or_storage_error:{type(exc).__name__}"}
    finally:
        if own_source:
            source.close()
    if record:
        ledger.record_operation(result)
    return result


def live_list_missing(session: str) -> bool:
    """Whether a configured model still has no list for this session (blocked or never run).

    Later sessions cannot rebuild it, so the after-close retries ask this until it exists.
    An unreadable ledger answers no: it must not stop the market-data catch-up asking.
    """
    try:
        ledger = LiveLedger()
        return not all(ledger.has_run(model.key, session)
                       for model in (PRIMARY_LIVE_MODEL, *SHADOW_LIVE_MODELS))
    except (OSError, sqlite3.Error):
        logger.exception("Live Quant ledger unreadable; cannot tell whether %s needs a retry", session)
        return False


def run_live_after_refresh(result, *, app_state=None) -> dict[str, Any]:
    """Scheduler seam: never changes the refresh result or its success status."""
    if result.daily.status != "success":
        status = {"status": "skipped", "reason": "daily_refresh_not_ready"}
        LiveLedger().record_operation(status)
        return status
    return run_live_cycle(app_state=app_state)


def _evaluate_live_quant_alerts(freeze: dict[str, Any], ledger: LiveLedger, app_state=None) -> dict[str, Any]:
    """Evaluate alerts only after the current audited live batch was frozen."""
    if freeze.get("status") not in {"frozen", "noop"}:
        return {"status": "unavailable", "reason": "live_freeze_not_current", "appended": 0}
    session = freeze.get("session")
    if not isinstance(session, str) or not session:
        return {"status": "unavailable", "reason": "live_session_missing", "appended": 0}

    run = ledger.read_run(PRIMARY_LIVE_MODEL.key, session)
    if (run is None or run.get("audit_status") != "ok"
            or run.get("session") != session):
        return {"status": "unavailable", "reason": "live_snapshot_not_audited", "appended": 0}
    signals = (run.get("snapshot") or {}).get("signals")
    if not isinstance(signals, list):
        return {"status": "unavailable", "reason": "live_signals_missing", "appended": 0}

    from app.config import settings
    from app.services import alert_store
    from app.taiwan.realtime.monitor_engine import get_monitor_engine

    quote_service = getattr(app_state, "quote_service", None)
    persisted_events = []

    def format_notifications(pending):
        formatter = getattr(quote_service, "_format_extension_notifications", None)
        return formatter(pending) if callable(formatter) else pending

    def persist_events(pending):
        formatted = format_notifications(pending)
        accepted_ids = alert_store.append_many(settings.data_dir, formatted)
        accepted_id_set = set(accepted_ids)
        persisted_events.extend(
            event for event in formatted if event.get("alert_id") in accepted_id_set
        )
        return accepted_ids

    events = get_monitor_engine().evaluate_quant_top10(
        signals,
        session,
        persist_events=persist_events,
        model_key=PRIMARY_LIVE_MODEL.key,
    )
    if persisted_events:
        output_events = persisted_events
        if quote_service is not None:
            try:
                quote_service.push_alerts(output_events)
            except Exception as exc:
                logger.warning("Failed to push Quant Top 10 alerts to SSE (%s)", type(exc).__name__)
            try:
                quote_service._maybe_send_webhook(output_events, None)
            except Exception as exc:
                logger.warning("Failed to dispatch Quant Top 10 external alerts (%s)", type(exc).__name__)
    return {"status": "available", "appended": len(events)}


def seed_quant_exit_rule_from_latest_snapshot(
    rule, engine=None, *, force: bool = False,
) -> bool:
    """Baseline an exit reminder only from the current audited Live freeze."""
    if engine is None:
        from app.taiwan.realtime.monitor_engine import get_monitor_engine

        engine = get_monitor_engine()
    source = None
    try:
        source = CurrentLiveSource()
        ledger = LiveLedger(evidence=source.evidence)
        session = ledger.current_session().isoformat()
        run = ledger.read_run(PRIMARY_LIVE_MODEL.key, session)
        operation = ledger.latest_operation()
    except Exception as exc:
        logger.warning("Quant exit reminder baseline lookup failed: %s", exc)
        return False
    finally:
        if source is not None:
            try:
                source.close()
            except Exception as exc:
                logger.warning("Quant exit reminder evidence source close failed: %s", exc)
    freeze = operation.get("freeze", operation) if operation else {}
    if (
        run is None
        or run.get("audit_status") != "ok"
        or run.get("session") != session
        or freeze.get("status") not in {"frozen", "noop"}
        or freeze.get("session") != session
    ):
        return False
    signals = (run.get("snapshot") or {}).get("signals")
    if not isinstance(signals, list):
        return False
    return engine.seed_quant_exit_rule(rule, signals, force=force)


def run_live_cycle(*, app_state=None) -> dict[str, Any]:
    """Freeze latest completed session, then independently mature prior signals."""
    from app.taiwan.quant.live_outcomes import mature_live_outcomes

    source = CurrentLiveSource()
    ledger = LiveLedger(evidence=source.evidence)
    try:
        freeze = run_current_live(source=source, ledger=ledger)
        try:
            alerts = _evaluate_live_quant_alerts(freeze, ledger, app_state)
        except Exception as exc:
            logger.exception("Live Quant reminder evaluation failed")
            alerts = {"status": "blocked", "reason": type(exc).__name__, "appended": 0}
        try:
            maturation = mature_live_outcomes(ledger, source)
        except Exception as exc:
            maturation = {"status": "blocked", "reason": f"maturation_error:{type(exc).__name__}"}
        combined = {"freeze": freeze, "quant_alerts": alerts, "maturation": maturation}
        ledger.record_operation(combined)
        # Last on purpose: the primary list, alerts, outcomes and operation record are final here.
        shadow = [run_current_live(source=source, ledger=ledger, model=model, record=False)
                  for model in SHADOW_LIVE_MODELS]
        for model, result in zip(SHADOW_LIVE_MODELS, shadow, strict=True):
            if result["status"] not in {"frozen", "noop"}:
                logger.warning("Comparison model %s: %s %s", model.model_id, result["status"], result.get("reason"))
        return {**combined, "shadow": shadow}
    finally:
        source.close()


if __name__ == "__main__":
    import argparse
    import json

    # Operational retry only; deliberately no --date, --from or import flag.
    argparse.ArgumentParser(description="Freeze the latest completed experimental live session").parse_args()
    print(json.dumps(run_live_cycle(), ensure_ascii=False, default=str))
