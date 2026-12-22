"""Taiwan Selection Review Service (A12).

Manages selection snapshots and point-in-time horizon tracking (1D, 5D, 20D).
Strict Guarantees:
- Snapshots are immutable and never updated with future lookback data.
- Horizons evaluated across actual trading days via TaiwanDailyStore.
- Transparent status: 'pending' when horizon not yet reached, 'unavailable' if stock price missing (no fake zeros).
- Benchmark comparison against 0050.TWSE / TAIEX, calculating excess return (without claiming alpha).
- Descriptive condition analytics without causal claims or automated weight changes.
- Stored exclusively in user_data/taiwan_selection_snapshots.json (private, non-bundled).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import threading
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from statistics import median
from typing import TYPE_CHECKING, Any

import polars as pl

from app.config import settings
from app.taiwan.adjust import adjust_prices_as_of
from app.taiwan.corporate_actions import (
    CorporateActionEvent,
    CorporateActionStore,
    event_market_open,
)
from app.taiwan.daily_store import TaiwanDailyStore
from app.taiwan.observed_universe import ObservedUniverseStore
from app.taiwan.providers.taiwan_values import market_close
from app.taiwan.realtime.calendar import TaiwanTradingCalendar, taipei_now
from app.taiwan.selection_review_models import (
    ConditionReviewStats,
    ForwardBatchStats,
    ForwardBatchTimeline,
    ForwardCohortStats,
    ForwardTimelineMetric,
    HorizonReviewItem,
    HorizonStatus,
    SaveSelectionSnapshotRequest,
    SelectionSnapshot,
    SelectionSnapshotItem,
    SnapshotListItem,
    SnapshotReviewDetail,
    StrategyReviewStats,
)
from app.taiwan.selection_v2 import is_supported_strategy, strategy_metadata

if TYPE_CHECKING:
    from app.taiwan.weekly_selection_review import SessionPlan

logger = logging.getLogger(__name__)

DEFAULT_BENCHMARK_SYMBOL = "0050.TWSE"
DEFAULT_BENCHMARK_NAME = "台灣50"
FORWARD_RULE_VERSION = "trend_liquidity_v1"
FORWARD_PRICE_ADJUSTMENT = "pit_price_normalized_cash_and_share_actions_not_total_return"
SAMPLE_SUFFICIENT_THRESHOLD = 5
_REQUEST_MEMO: ContextVar[dict | None] = ContextVar("selection_review_request_memo", default=None)


@contextlib.contextmanager
def request_memo():
    """Resolve file-derived lookups (session lists, input versions) once per call.

    Many snapshots share a source date; nothing is kept after the outermost call returns,
    so a later request always sees the files as they are then.
    """
    if _REQUEST_MEMO.get() is not None:
        yield
        return
    token = _REQUEST_MEMO.set({})
    try:
        yield
    finally:
        _REQUEST_MEMO.reset(token)


def _storage_path() -> Path:
    p = settings.data_dir / "user_data" / "taiwan_selection_snapshots.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


_ENTRY_RECHECK_WINDOW = timedelta(days=4)


def _first_time(seen: set, key: tuple) -> bool:
    if key in seen:
        return False
    seen.add(key)
    return True


class TaiwanSelectionReviewService:
    """Service for managing screener snapshots and calculating review horizons."""

    def __init__(
        self,
        path: Path | None = None,
        daily_store: TaiwanDailyStore | None = None,
        calendar: TaiwanTradingCalendar | None = None,
        action_store: CorporateActionStore | None = None,
        census_store: ObservedUniverseStore | None = None,
    ) -> None:
        self.path = path or _storage_path()
        self.daily_store = daily_store or TaiwanDailyStore()
        self.calendar = calendar or TaiwanTradingCalendar()
        self.action_store = action_store or CorporateActionStore()
        self.census_store = census_store if census_store is not None else (
            ObservedUniverseStore() if daily_store is None else None
        )
        self._lock = threading.Lock()
        self._completed_forward_reviews: dict[str, tuple[tuple, SnapshotReviewDetail]] = {}
        self._action_window_cache: dict[tuple, tuple | None] = {}
        self._action_window_version: tuple = ()

    def _read_snapshots_raw(self) -> list[SelectionSnapshot]:
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [SelectionSnapshot(**item) for item in raw]
            raise ValueError("選股快照檔案格式錯誤")
        except Exception as e:
            logger.warning("Failed to load selection snapshots from %s: %s", self.path, e)
            raise ValueError("選股快照檔案無法讀取。已停止寫入以保留原檔") from e

    def _save_snapshots_raw(self, snapshots: list[SelectionSnapshot]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self.path.with_suffix(".tmp")
        payload = [s.model_dump() for s in snapshots]
        temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_path.replace(self.path)

    @contextlib.contextmanager
    def _write_guard(self):
        """Serialize read-modify-write across API worker processes."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.path.with_suffix(".lock")
        # Keep the sidecar inode: unlinking it could split concurrent locks.
        # The OS releases the byte/flock automatically if a worker is killed.
        with lock_path.open("a+b") as stream:
            stream.seek(0, os.SEEK_END)
            if stream.tell() == 0:
                stream.write(b"0")
                stream.flush()
            os.set_inheritable(stream.fileno(), False)
            for attempt in range(40):
                try:
                    stream.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError:
                    if attempt == 39:
                        raise RuntimeError("選股快照檔案寫入忙碌") from None
                    time.sleep(0.05)
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == "nt":
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    # ── Snapshot CRUD ───────────────────────────────────────────────

    def save_snapshot(
        self, req: SaveSelectionSnapshotRequest, *, buy_point_definition: dict | None = None,
    ) -> SelectionSnapshot:
        """Save a new screener result snapshot. Guaranteed immutable once written."""
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        now_tag = now_dt.strftime("%Y%m%d_%H%M%S")
        snapshot_id = f"snap_{now_tag}_{uuid.uuid4().hex[:6]}"

        symbols = [item.symbol for item in req.items]

        snapshot = SelectionSnapshot(
            snapshot_id=snapshot_id,
            created_at=now_iso,
            strategy_id=req.strategy_id.strip(),
            strategy_version=(req.strategy_id.strip().rsplit("_", 1)[-1]
                              if req.strategy_id.strip().rsplit("_", 1)[-1].startswith("v") else None),
            strategy_name=req.strategy_name.strip() or "未命名策略",
            as_of_date=req.as_of_date.strip(),
            market_context_summary=req.market_context_summary.strip(),
            selected_symbols=symbols,
            items=req.items,
            source=req.source,
            cost_assumption=("未扣成本與滑價；訊號日參考收盤觀察報酬"
                             if buy_point_definition is not None else
                             "未扣成本與滑價；紙上開盤價不保證成交"),
            observation_origin="a13_server_observed" if buy_point_definition is not None else None,
            strategy_definition_digest=(hashlib.sha256(json.dumps(
                buy_point_definition, sort_keys=True, ensure_ascii=False,
                separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")).hexdigest() if buy_point_definition is not None else None),
        )

        with self._lock, self._write_guard():
            existing = self._read_snapshots_raw()
            # Guard immutability: snapshot_id cannot collide
            for s in existing:
                if s.snapshot_id == snapshot_id:
                    raise ValueError(f"Snapshot ID already exists: {snapshot_id}")
            existing.append(snapshot)
            self._save_snapshots_raw(existing)

        logger.info("Saved selection snapshot %s for strategy %s (%d items)", snapshot_id, snapshot.strategy_id, len(symbols))
        return snapshot

    def health_metadata(self) -> dict[str, dict[str, Any]]:
        """Project the latest immutable snapshot and existing horizon evaluation only."""
        from app.taiwan.daily_update import resolve_target_latest_trading_date
        with self._lock:
            snapshots = self._read_snapshots_raw()
        if not snapshots:
            return {key: {"status": "unavailable", "source": "Selection Review",
                          "reason": "尚未儲存選股快照"}
                    for key in ("selection_snapshot", "selection_outcome")}
        latest = max(snapshots, key=lambda item: item.created_at)
        common = {"source": "Selection Review", "data_date": latest.as_of_date,
                  "freshness": "手動鎖定的快照；日期為最新快照基準日"}
        target = resolve_target_latest_trading_date(self.calendar, evidence_store=self.census_store)
        # Snapshots are locked by the user on demand, never by a scheduler: an
        # older snapshot is "not run today", not stale data.
        behind = date.fromisoformat(latest.as_of_date) < target
        snapshot = {**common, "status": "not_run" if behind else "current", "last_success": latest.created_at,
                    "reason": f"今日（{target}）尚未手動鎖定選股快照；既有快照保留" if behind
                    else "已儲存不可變快照"}
        try:
            review = self.get_snapshot_review(latest.snapshot_id)
        except Exception:
            return {"selection_snapshot": snapshot,
                    "selection_outcome": {**common, "status": "error",
                                          "reason": "既有 outcome metadata 無法讀取，原有快照保留"}}
        states = [getattr(item, f"h{horizon}d{kind}_status")
                  for item in review.evaluated_items for horizon in (1, 5, 20) for kind in ("", "_bm")
                  ] if review else []
        pending = sum(state == "pending" for state in states)
        codes = sorted({code for item in (review.evaluated_items if review else [])
                        for code in item.status_reasons.values()})
        if states and all(state == "pending" for state in states):
            status, reason = "current", "所有 horizon 尚未到期，到期後自動計算"
        elif not states or all(state in {"unavailable", "pending"} for state in states):
            status, reason = "unavailable", "已到期 horizon 缺少價格或基準資料"
        elif "unavailable" not in states:
            status = "current"
            reason = "已到期 horizon 均已完成" + (f"；{pending} 項尚未到期" if pending else "")
        else:
            status, reason = "partial", "部分已到期 horizon 缺少價格或基準資料"
        return {"selection_snapshot": snapshot,
                "selection_outcome": {**common, "status": status, "reason": reason,
                                      "reason_codes": codes}}

    def get_snapshot(self, snapshot_id: str) -> SelectionSnapshot | None:
        """Find raw snapshot by ID without horizon recalculation."""
        with self._lock:
            for s in self._read_snapshots_raw():
                if s.snapshot_id == snapshot_id:
                    return s
        return None

    def read_snapshots(self) -> list[SelectionSnapshot]:
        """Read one immutable selection set without calculating list-page metrics."""
        with self._lock:
            return self._read_snapshots_raw()

    @staticmethod
    def _first_by_id(snapshots: list[SelectionSnapshot]) -> dict[str, SelectionSnapshot]:
        """get_snapshot() over an already read file: the first stored copy of an id wins."""
        found: dict[str, SelectionSnapshot] = {}
        for snapshot in snapshots:
            found.setdefault(snapshot.snapshot_id, snapshot)
        return found

    def lock_forward_batch(self, screener=None, strategy_id: str = FORWARD_RULE_VERSION) -> SelectionSnapshot:
        """Run the canonical screener server-side and lock one batch per source session."""
        from app.taiwan.screener import TaiwanScreenerService
        from app.taiwan.weekly_selection_review import finish_week, resolve_session

        if not is_supported_strategy(strategy_id):
            raise ValueError(f"不支援的正式前瞻策略: {strategy_id}")
        official_schedule = screener is None
        if screener is not None and not hasattr(screener, "run_with_weekly_output"):
            return self._lock_daily_output(screener, strategy_id)
        day = self.daily_store.latest_date()
        plan = None
        calendar = self.calendar
        if day is not None and taipei_now() >= market_close(day):
            ledger = self.path.parent / "weekly_selection" / day.strftime("%G-W%V") / f"{strategy_id}.jsonl"
            batch_id = f"forward_{strategy_id}_{day:%Y%m%d}"
            with self._lock, self._write_guard():
                existing = next((s for s in self._read_snapshots_raw() if s.snapshot_id == batch_id), None)
                if existing and (existing.weekly_records_sha256 or existing.weekly_capture_error or ledger.exists()):
                    finish_week(ledger, existing, calendar, self.census_store)
                    return existing
            plan = resolve_session(day, calendar, self.census_store, use_official_schedule=official_schedule)
            if existing and plan.closes_week:
                finish_week(ledger, existing, calendar, self.census_store)
                return existing
            calendar = calendar.with_resolved_session(day, plan.following)
        screener = screener or TaiwanScreenerService(
            daily_store=self.daily_store, calendar=calendar,
            census_store=self.census_store, action_store=self.action_store,
        )
        try:
            return self._lock_daily_output(screener, strategy_id, session_plan=plan, use_official_schedule=official_schedule)
        except OSError as exc:
            raise ValueError(f"weekly_capture_io_failure ({type(exc).__name__})") from exc

    def _lock_daily_output(self, screener, strategy_id: str, *,
                           session_plan: SessionPlan | None = None,
                           use_official_schedule: bool = False) -> SelectionSnapshot:
        from app.taiwan.screener import TaiwanScreenerRequest
        from app.taiwan.weekly_selection_review import (
            WeeklyCandidates,
            capture_week,
            file_sha256,
            finish_week,
        )

        metadata = strategy_metadata(strategy_id)
        weekly_output = None
        weekly_window = session_plan is not None and session_plan.closes_week
        if weekly_window:
            week_day, deadline = session_plan.source_day, event_market_open(session_plan.following)
            root = self.path.parent / "weekly_selection"
            ledger = root / week_day.strftime("%G-W%V") / f"{strategy_id}.jsonl"
            if taipei_now() >= deadline:
                raise ValueError("outside_weekly_capture_window")
            weekly_output = WeeklyCandidates()
            flow_generation = self._partition_generation(screener.institutional_store._data_dir)
            if week_day not in screener.institutional_store.available_dates():
                raise ValueError("weekly_institutional_session_pending：當日法人資料尚未入庫，可於截止前重試")

        daily_generation = self._daily_generation()
        census_generation = self._census_generation()
        action_evidence = self._action_coverage_evidence()
        req = TaiwanScreenerRequest(preset=strategy_id)
        screen = screener.run(req) if weekly_output is None else screener.run_with_weekly_output(req, weekly_output)
        if strategy_id == FORWARD_RULE_VERSION and (
            screen.trend_indicator_basis != "pit_adjusted"
            or screen.trend_adjustment_status != "verified"
        ):
            raise ValueError("公司行動來源覆蓋不足。不能鎖定正式批次")
        if screen.quote_coverage_status != "verified":
            raise ValueError("來源行情覆蓋無法驗證。不能鎖定正式批次")
        if screen.risk_source_status != "available" or screen.risk_unknown_count:
            raise ValueError("監管事件來源覆蓋不足。不能鎖定正式批次")
        if strategy_id != FORWARD_RULE_VERSION and screen.strategy_readiness != "ready":
            reason = "、".join(screen.strategy_readiness_reasons) or "策略資料覆蓋不足"
            raise ValueError(f"策略 readiness 未達可鎖定狀態: {reason}")
        if action_evidence is None or self._action_coverage_evidence() != action_evidence:
            raise ValueError("公司行動證據在選股期間已更新。不能鎖定正式批次")
        if self._census_generation() != census_generation:
            raise ValueError("官方觀測資料在選股期間已更新。不能鎖定正式批次")
        if not screen.data_dates.daily_as_of:
            raise ValueError("沒有可鎖定的行情資料日期")
        source_day = date.fromisoformat(screen.data_dates.daily_as_of)
        if session_plan and source_day != session_plan.source_day:
            raise ValueError("weekly_source_session_changed")
        now = taipei_now()
        if now < market_close(source_day):
            raise ValueError("來源交易日尚未收盤。不能鎖定正式批次")
        completed_dates = [d for d in self.daily_store.available_dates() if market_close(d) <= now]
        if source_day != max(completed_dates, default=None):
            raise ValueError("選股來源日期與評估行情庫不一致")
        batch_id = f"forward_{strategy_id}_{source_day:%Y%m%d}"
        with self._lock, self._write_guard():
            existing = self._read_snapshots_raw()
            for snapshot in existing:
                if snapshot.snapshot_id == batch_id:
                    if weekly_window:
                        finish_week(ledger, snapshot, self.calendar, self.census_store)
                    return snapshot
            if self._daily_generation() != daily_generation:
                raise ValueError("選股期間行情資料已更新。請重新執行鎖定")
            if self._census_generation() != census_generation:
                raise ValueError("官方觀測資料在選股期間已更新。不能鎖定正式批次")
            if self._action_coverage_evidence() != action_evidence:
                raise ValueError("公司行動證據在選股期間已更新。不能鎖定正式批次")
            # A queued writer can cross 09:00 while waiting for the process lock.
            now = taipei_now()
            items = [SelectionSnapshotItem(
                symbol=row.symbol, name=row.name, rank=index, price=row.close,
                quant_score=row.quant_score, match_reasons=row.match_reasons,
                strategy_conditions={
                    "preset": strategy_id,
                    "strategy_version": metadata["version"],
                    "signals": row.strategy_signals,
                    "consensus_hit_count": row.consensus_hit_count,
                    "consensus_strategy_names": row.consensus_strategy_names,
                },
                risk_status=row.risk_status, quote_status="available",
            ) for index, row in enumerate(screen.items[:20], start=1) if row.close is not None and row.close > 0]
            target = session_plan.following if session_plan else self._next_potential_session(source_day)
            if screen.risk_target_date != target.isoformat():
                raise ValueError("選股風險檢查日期與預定進場日不一致")
            if now >= event_market_open(target):
                raise ValueError("預定進場日已開盤。不能事後建立正式前瞻批次")
            snapshot = SelectionSnapshot(
                snapshot_id=batch_id, created_at=now.astimezone(UTC).isoformat(),
                locked_at=now.isoformat(),
                strategy_id=strategy_id, strategy_version=metadata["version"],
                strategy_name=metadata["name"],
                as_of_date=source_day.isoformat(), source_data_date=source_day.isoformat(),
                target_trade_date=target.isoformat(), rule_version=strategy_id,
                target_trade_date_status=(
                    "confirmed" if self.calendar.day_evidence(target, "TWSE").status == "trading"
                    else "scheduled_unverified"
                ),
                evaluation_basis="next_open", record_type="forward_batch",
                price_adjustment=FORWARD_PRICE_ADJUSTMENT,
                market_context_summary="正式前瞻批次。以鎖定後下一交易日開盤作紙上進場基準",
                selected_symbols=[item.symbol for item in items], items=items,
                eligible_total=screen.total, primary_observation_count=min(len(items), 10),
                missing_quote_count=screen.missing_quote_count,
                quote_coverage_status=screen.quote_coverage_status,
                risk_unknown_count=screen.risk_unknown_count,
                risk_source_status=screen.risk_source_status,
                risk_source_as_of=screen.risk_source_as_of,
                risk_target_date=screen.risk_target_date,
                selection_indicator_basis=screen.trend_indicator_basis,
                trend_adjustment_status=screen.trend_adjustment_status,
                selection_action_coverage_start=action_evidence["start"],
                selection_action_coverage_end=action_evidence["end"],
                selection_action_events_sha256=action_evidence["events_sha256"],
                selection_action_coverage_saved_at=action_evidence["saved_at"],
                revenue_evidence_status=(screen.revenue_evidence or {}).get("status"),
                revenue_evidence_cutoff=(screen.revenue_evidence or {}).get("cutoff"),
                revenue_evidence_digest=(screen.revenue_evidence or {}).get("digest"),
            )
            existing.append(snapshot)
            if weekly_window:
                # Stage the same run's complete observations before committing its daily
                # selection. After a crash, a retry can publish only these exact bytes.
                try:
                    pending = capture_week(
                        root, source_day, strategy_id, weekly_output, existing,
                        self.daily_store, screener.institutional_store, self.calendar, self.census_store,
                        use_official_schedule=use_official_schedule, stage_for_batch=True,
                    )
                except FileExistsError:
                    # A previous writer could freeze an all-no-signal ledger before
                    # a formal batch existed. Keep that artifact untouched.
                    snapshot.weekly_capture_error = "weekly_unbound_ledger_exists"
                except ValueError as exc:
                    # Saturday evidence is valid for a Friday daily lock until the
                    # next open, but cannot describe Friday's closing observation.
                    if str(exc) not in {"future_snapshot_date", "source_timestamp_missing_timezone",
                                        "invalid_formal_batch_provenance"}:
                        raise
                    snapshot.weekly_capture_error = str(exc)
                else:
                    snapshot.weekly_records_sha256 = file_sha256(pending)
                if (self._daily_generation() != daily_generation
                        or self._partition_generation(screener.institutional_store._data_dir) != flow_generation
                        or self._census_generation() != census_generation):
                    raise ValueError("weekly_sources_changed_before_commit")
                if taipei_now() >= deadline:
                    raise ValueError("outside_weekly_capture_window")
            self._save_snapshots_raw(existing)
            if weekly_window:
                finish_week(ledger, snapshot, self.calendar, self.census_store)
            return snapshot

    def _action_coverage_evidence(self) -> dict[str, str] | None:
        """Capture the exact local action snapshot identity used for selection."""
        marker = self.action_store.path.with_name("coverage.json")
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
            start, end = date.fromisoformat(record["start"]), date.fromisoformat(record["end"])
            digest = record["events_sha256"]
            if (start > end or not isinstance(digest, str)
                    or digest != self.action_store.snapshot_digest()):
                return None
            saved_at = datetime.fromtimestamp(marker.stat().st_mtime, UTC).isoformat()
            return {"start": start.isoformat(), "end": end.isoformat(),
                    "events_sha256": digest, "saved_at": saved_at}
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def _next_potential_session(self, after: date) -> date:
        def observed(day: date):
            return self.census_store.day_evidence("TWSE", day, calendar=self.calendar)

        return self.calendar.next_potential_session(
            after, observed if self.census_store is not None else None
        )

    def delete_snapshot(self, snapshot_id: str) -> bool:
        """Delete a snapshot by ID."""
        with self._lock, self._write_guard():
            existing = self._read_snapshots_raw()
            if any(s.snapshot_id == snapshot_id and (s.record_type == "forward_batch"
                   or s.observation_origin == "a13_server_observed") for s in existing):
                raise PermissionError("前瞻觀察已鎖定。不能刪除")
            initial_len = len(existing)
            filtered = [s for s in existing if s.snapshot_id != snapshot_id]
            if len(filtered) < initial_len:
                self._save_snapshots_raw(filtered)
                logger.info("Deleted snapshot %s", snapshot_id)
                return True
        return False

    # ── Horizon Evaluation & Review ────────────────────────────────

    def _get_forward_trading_days(self, as_of: date) -> list[date]:
        """Resolve sessions from calendar evidence, never slide over missing prices."""
        memo = _REQUEST_MEMO.get()
        if memo is not None and (self, as_of) in memo:
            return memo[(self, as_of)]
        partitions = set(self.daily_store.available_dates())
        observed: dict[date, bool] = {}

        def has_observation(day: date) -> bool:
            if day not in observed:
                if day not in partitions:
                    observed[day] = False
                else:
                    frame = self.daily_store.read_range(None, day, day)
                    observed[day] = bool(not frame.is_empty() and frame.filter(
                        pl.col("symbol").str.ends_with(".TWSE")
                        & (pl.col("close") > 0) & (pl.col("volume") > 0)
                    ).height)
            return observed[day]

        days: list[date] = []
        cursor = as_of + timedelta(days=1)
        for _ in range(100):
            evidence = self.calendar.day_evidence(cursor, "TWSE")
            if evidence.status == "unresolved" and self.census_store is not None:
                evidence = self.census_store.day_evidence("TWSE", cursor, calendar=self.calendar)
            elif (evidence.status == "non_trading"
                  and evidence.evidence_source == "calendar_rule"
                  and self.census_store is not None):
                observed_evidence = self.census_store.day_evidence(
                    "TWSE", cursor, calendar=self.calendar
                )
                if observed_evidence.status == "trading":
                    evidence = observed_evidence
            if evidence.status == "non_trading":
                if has_observation(cursor) and evidence.evidence_source == "calendar_rule":
                    days.append(cursor)
                    if len(days) == 20:
                        break
                    cursor += timedelta(days=1)
                    continue
                if has_observation(cursor):
                    break
                cursor += timedelta(days=1)
                continue
            if evidence.status == "trading" or has_observation(cursor):
                days.append(cursor)
                if len(days) == 20:
                    break
            else:
                # Unknown weekday could be a closure. Subsequent observed bars
                # must not silently reassign horizon N to date N+1.
                break
            cursor += timedelta(days=1)
        if memo is not None:
            memo[(self, as_of)] = days
        return days

    def _potential_horizon_due(self, as_of: date, horizon: int) -> date:
        """Earliest scheduled due date when some weekday evidence is unresolved."""
        cursor = as_of
        count = 0
        for _ in range(120):
            cursor += timedelta(days=1)
            if self.calendar.day_evidence(cursor, "TWSE").status != "non_trading":
                count += 1
                if count == horizon:
                    return cursor
        raise ValueError("評估交易日超出支援範圍")

    def _get_close_prices(self, symbols: list[str], target_date: date) -> dict[str, float]:
        """Query close prices for a list of symbols on a given trade date."""
        df = self.daily_store.read_range(symbols, target_date, target_date)
        if df.is_empty():
            return {}
        result: dict[str, float] = {}
        for row in df.select(["symbol", "close"]).iter_rows(named=True):
            sym = row.get("symbol")
            close_val = row.get("close")
            if sym and close_val is not None:
                with contextlib.suppress(ValueError, TypeError):
                    result[sym] = float(close_val)
        return result

    def _verified_action_events(self, start: date, end: date):
        """Read the existing audited action snapshot without request-time downloads."""
        paths = (self.action_store.path, self.action_store.path.with_name("coverage.json"))
        try:
            version = tuple((p.stat().st_mtime_ns, p.stat().st_size) for p in paths)
        except FileNotFoundError:
            return None
        with self._lock:
            if version != self._action_window_version:
                self._action_window_version = version
                self._action_window_cache.clear()
            if (start, end) in self._action_window_cache:
                return self._action_window_cache[(start, end)]
        events = self.action_store.read_verified_window(start, end)
        with self._lock:
            if version == self._action_window_version:
                self._action_window_cache[(start, end)] = events
        return events

    def _get_forward_batch_review(self, snapshot: SelectionSnapshot) -> SnapshotReviewDetail:
        source = date.fromisoformat(snapshot.source_data_date or snapshot.as_of_date)
        target = date.fromisoformat(snapshot.target_trade_date or snapshot.as_of_date)
        sessions = self._get_forward_trading_days(source)
        symbols = [*(item.symbol for item in snapshot.items), DEFAULT_BENCHMARK_SYMBOL]
        entry_valid = bool(sessions and sessions[0] == target)
        target_closed = (
            not entry_valid and self.calendar.day_evidence(target, "TWSE").status == "non_trading"
        )
        today = taipei_now()
        needed = [target, *(sessions[index - 1] for index in (5, 20) if len(sessions) >= index)]
        prices: dict[date, dict[str, dict]] = {}
        for session in set(needed):
            frame = self.daily_store.read_range(symbols, session, session)
            prices[session] = {row["symbol"]: row for row in frame.iter_rows(named=True)}
        events_by_end = {
            end: self._verified_action_events(target, end)
            for end in set(needed) if entry_valid and today >= market_close(end)
        }
        reference_events_by_end = {
            end: self._verified_action_events(source, end)
            for end in set(needed) if today >= market_close(end)
        }
        bm_returns: dict[date, float | None] = {}
        for end, events in events_by_end.items():
            bm_entry = prices.get(target, {}).get(DEFAULT_BENCHMARK_SYMBOL)
            bm_end = prices.get(end, {}).get(DEFAULT_BENCHMARK_SYMBOL)
            bm_returns[end] = (
                self._paper_return(DEFAULT_BENCHMARK_SYMBOL, target, end,
                                   bm_entry, bm_end, events)
                if bm_entry is not None and bm_end is not None and events is not None
                else None
            )
        evaluated: list[HorizonReviewItem] = []
        for pick in snapshot.items:
            entry_row = prices.get(target, {}).get(pick.symbol) if entry_valid else None
            entry_open = entry_row.get("open") if entry_row else None
            entry_open = float(entry_open) if entry_open is not None else None
            if entry_open is not None and entry_open <= 0:
                entry_open = None
            entry_status: HorizonStatus = (
                "unavailable" if target_closed else
                "unavailable" if not entry_valid and today >= market_close(target) else
                "pending" if not entry_valid or today < market_close(target)
                else "completed" if entry_open is not None else "unavailable"
            )
            result = HorizonReviewItem(
                symbol=pick.symbol, name=pick.name, rank=pick.rank,
                entry_price=pick.price, paper_entry_price=entry_open,
                entry_date=target.isoformat(), entry_status=entry_status,
                price_adjustment=FORWARD_PRICE_ADJUSTMENT,
                quant_score=pick.quant_score, match_reasons=pick.match_reasons,
                fundamental_summary=pick.fundamental_summary,
                chips_summary=pick.chips_summary,
                event_risk_summary=pick.event_risk_summary,
            )
            if entry_status == "unavailable":
                result.status_reasons["entry"] = (
                    "scheduled_entry_day_closed" if target_closed else
                    "trading_day_unverified" if not entry_valid else "missing_entry_open"
                )
            for horizon in (1, 5, 20):
                end = sessions[horizon - 1] if len(sessions) >= horizon and entry_valid else None
                prefix = f"h{horizon}d"
                setattr(result, f"{prefix}_outcome_date", end.isoformat() if end else None)
                due = end or self._potential_horizon_due(source, horizon)
                reference_key = f"{prefix}_reference_close"
                reference_end = prices.get(end, {}).get(pick.symbol) if end else None
                reference_events = reference_events_by_end.get(end) if end else None
                reference_expired = end is None and today >= market_close(due)
                if target_closed or reference_expired:
                    setattr(result, f"{reference_key}_status", "unavailable")
                    result.status_reasons[reference_key] = (
                        "scheduled_entry_day_closed" if target_closed else "trading_day_unverified"
                    )
                elif end is None or today < market_close(end):
                    setattr(result, f"{reference_key}_status", "pending")
                elif reference_end is None or reference_events is None:
                    setattr(result, f"{reference_key}_status", "unavailable")
                    result.status_reasons[reference_key] = (
                        "missing_horizon_close" if reference_end is None
                        else "corporate_action_coverage_unavailable"
                    )
                else:
                    reference_return = self._reference_close_return(
                        pick.symbol, source, end, pick.price, reference_end, reference_events,
                    )
                    setattr(result, f"{reference_key}_return_pct", reference_return)
                    setattr(result, f"{reference_key}_status",
                            "completed" if reference_return is not None else "unavailable")
                    if reference_return is None:
                        result.status_reasons[reference_key] = "price_adjustment_unavailable"
                if target_closed or end is None or today < market_close(end):
                    unresolved_expired = end is None and today >= market_close(due)
                    setattr(result, f"{prefix}_status",
                            "unavailable" if entry_status == "unavailable" or target_closed
                            or unresolved_expired else "pending")
                    setattr(result, f"{prefix}_bm_status",
                            "unavailable" if target_closed or unresolved_expired else "pending")
                    if entry_status == "unavailable":
                        result.status_reasons[prefix] = result.status_reasons["entry"]
                    elif target_closed or unresolved_expired:
                        result.status_reasons[prefix] = (
                            "scheduled_entry_day_closed" if target_closed
                            else "trading_day_unverified"
                        )
                    continue
                end_row = prices.get(end, {}).get(pick.symbol)
                events = events_by_end.get(end)
                bm_raw = bm_returns.get(end)
                setattr(result, f"{prefix}_bm_status", "unavailable")
                if bm_raw is not None:
                    setattr(result, f"{prefix}_bm_status", "completed")
                    setattr(result, f"{prefix}_raw_bm_return_pct", bm_raw)
                    setattr(result, f"{prefix}_bm_return_pct", round(bm_raw, 2))
                else:
                    result.status_reasons[f"{prefix}_benchmark"] = (
                        "corporate_action_coverage_unavailable" if events is None
                        else "missing_or_invalid_benchmark_price"
                    )
                if entry_open is None or end_row is None or events is None:
                    setattr(result, f"{prefix}_status", "unavailable")
                    result.status_reasons[prefix] = (
                        "missing_entry_open" if entry_open is None else
                        "missing_horizon_close" if end_row is None else
                        "corporate_action_coverage_unavailable"
                    )
                    continue
                raw = self._paper_return(pick.symbol, target, end, entry_row, end_row, events)
                if raw is None:
                    setattr(result, f"{prefix}_status", "unavailable")
                    result.status_reasons[prefix] = "price_adjustment_unavailable"
                    continue
                setattr(result, f"{prefix}_status", "completed")
                setattr(result, f"{prefix}_price", float(end_row["close"]))
                setattr(result, f"{prefix}_raw_return_pct", raw)
                setattr(result, f"{prefix}_return_pct", round(raw, 2))
                if bm_raw is not None:
                    setattr(result, f"{prefix}_raw_excess_pct", raw - bm_raw)
                    setattr(result, f"{prefix}_excess_pct", round(raw - bm_raw, 2))
            evaluated.append(result)

        return self._summarize_forward_detail(
            SnapshotReviewDetail(snapshot=snapshot, evaluated_items=evaluated)
        )

    def _summarize_forward_detail(self, detail: SnapshotReviewDetail) -> SnapshotReviewDetail:
        evaluated = [item for item in detail.evaluated_items if not item.entry_restricted]
        detail.entry_restricted_count = len(detail.evaluated_items) - len(evaluated)
        for horizon in (1, 5, 20):
            prefix = f"h{horizon}d"
            returns = [getattr(item, f"{prefix}_raw_return_pct") for item in evaluated
                       if getattr(item, f"{prefix}_status") == "completed"]
            benchmark = [getattr(item, f"{prefix}_bm_return_pct") for item in evaluated
                         if getattr(item, f"{prefix}_bm_return_pct") is not None]
            excess = [getattr(item, f"{prefix}_excess_pct") for item in evaluated
                      if getattr(item, f"{prefix}_excess_pct") is not None]
            reference_returns = [getattr(item, f"{prefix}_reference_close_return_pct") for item in evaluated
                                 if getattr(item, f"{prefix}_reference_close_status") == "completed"]
            setattr(detail, f"{prefix}_reference_close_evaluated_count", len(reference_returns))
            setattr(detail, f"{prefix}_reference_close_avg_return_pct",
                    round(sum(reference_returns) / len(reference_returns), 2) if reference_returns else None)
            if horizon == 1:
                detail.h1d_evaluated_count = len(returns)
            if horizon == 1:
                detail.h1d_avg_return_pct = round(sum(returns) / len(returns), 2) if returns else None
                detail.h1d_bm_evaluated_count = len(benchmark)
                detail.h1d_bm_avg_return_pct = round(sum(benchmark) / len(benchmark), 2) if benchmark else None
                detail.h1d_excess_evaluated_count = len(excess)
                detail.h1d_avg_excess_pct = round(sum(excess) / len(excess), 2) if excess else None
            else:
                setattr(detail, f"{prefix}_evaluated_count", len(returns))
                setattr(detail, f"{prefix}_bm_evaluated_count", len(benchmark))
                setattr(detail, f"{prefix}_excess_evaluated_count", len(excess))
                setattr(detail, f"{prefix}_avg_return_pct",
                        round(sum(returns) / len(returns), 2) if returns else None)
                setattr(detail, f"{prefix}_bm_avg_return_pct",
                        round(sum(benchmark) / len(benchmark), 2) if benchmark else None)
                setattr(detail, f"{prefix}_avg_excess_pct",
                        round(sum(excess) / len(excess), 2) if excess else None)
            setattr(detail, f"{prefix}_pending_count",
                    sum(getattr(i, f"{prefix}_status") == "pending" for i in evaluated))
            setattr(detail, f"{prefix}_unavailable_count",
                    sum(getattr(i, f"{prefix}_status") == "unavailable" for i in evaluated))
        detail.cohorts = self._build_batch_cohorts(detail)
        return detail

    @staticmethod
    def _reference_close_return(symbol, start, end, reference_close, exit_row, events) -> float | None:
        """Adjusted price return from the locked source close to the horizon close."""
        try:
            exit_close = exit_row.get("close") if exit_row else None
            if (reference_close is None or exit_close is None
                    or float(reference_close) <= 0 or float(exit_close) <= 0):
                return None
            frame = pl.DataFrame({
                "symbol": [symbol, symbol], "date": [start, end],
                "close": [float(reference_close), float(exit_close)],
            }).with_columns(pl.col("date").cast(pl.Date))
            adjusted = adjust_prices_as_of(frame, as_of=end, events=events, price_columns=("close",))
            if adjusted.status != "verified":
                return None
            rows = adjusted.to_frame().sort("date")
            return (float(rows["close"][-1]) / float(rows["close"][0]) - 1) * 100
        except (ValueError, TypeError, ZeroDivisionError):
            return None

    @staticmethod
    def _paper_return(symbol, start, end, entry, exit_row, events) -> float | None:
        try:
            frame = pl.DataFrame({
                "symbol": [symbol] if start == end else [symbol, symbol],
                "date": [start] if start == end else [start, end],
                "open": [entry["open"]] if start == end else [entry["open"], exit_row["open"]],
                "close": [exit_row["close"]] if start == end else [entry["close"], exit_row["close"]],
            }).with_columns(pl.col("date").cast(pl.Date))
            adjusted = adjust_prices_as_of(frame, as_of=end, events=events,
                                           price_columns=("open", "close"))
            if adjusted.status != "verified":
                return None
            rows = adjusted.to_frame().sort("date")
            return (float(rows["close"][-1]) / float(rows["open"][0]) - 1) * 100
        except (ValueError, TypeError, ZeroDivisionError):
            return None

    @staticmethod
    def _cohort_items(items: list[HorizonReviewItem], cohort: str) -> list[HorizonReviewItem]:
        return items if cohort == "full_batch" else [item for item in items if item.rank <= 10]

    def _is_forward_horizon_matured(self, snapshot: SelectionSnapshot, horizon: int) -> bool:
        """Use the scheduled horizon date, independent of missing price data."""
        try:
            source = date.fromisoformat(snapshot.source_data_date or snapshot.as_of_date)
        except ValueError:
            # One damaged stored date must not fail the whole list; it simply never matures.
            return False
        sessions = self._get_forward_trading_days(source)
        return len(sessions) >= horizon and taipei_now() >= market_close(sessions[horizon - 1])

    def _cohort_stats(
        self,
        snapshots: list[SelectionSnapshot],
        reviews: list[SnapshotReviewDetail],
        horizon: int,
        cohort: str,
        maturity_by_snapshot: dict[str, bool] | None = None,
    ) -> ForwardCohortStats:
        prefix = f"h{horizon}d"
        picks = pending = unavailable = positive = restricted = 0
        matured_batches = 0
        returns: list[float] = []
        benchmark: list[float] = []
        excess: list[float] = []
        beat_benchmark = 0
        for review in reviews:
            items = self._cohort_items(review.evaluated_items, cohort)
            restricted += sum(item.entry_restricted for item in items)
            items = [item for item in items if not item.entry_restricted]
            picks += len(items)
            pending += sum(getattr(item, f"{prefix}_status") == "pending" for item in items)
            unavailable += sum(getattr(item, f"{prefix}_status") == "unavailable" for item in items)
            matured = (maturity_by_snapshot[review.snapshot.snapshot_id]
                       if maturity_by_snapshot is not None
                       else self._is_forward_horizon_matured(review.snapshot, horizon))
            if items and matured:
                matured_batches += 1
            for item in items:
                raw_return = getattr(item, f"{prefix}_raw_return_pct")
                if getattr(item, f"{prefix}_status") == "completed" and raw_return is not None:
                    returns.append(raw_return)
                    positive += raw_return > 0
                raw_benchmark = getattr(item, f"{prefix}_raw_bm_return_pct")
                if getattr(item, f"{prefix}_bm_status") == "completed" and raw_benchmark is not None:
                    benchmark.append(raw_benchmark)
                raw_excess = getattr(item, f"{prefix}_raw_excess_pct")
                if raw_excess is not None:
                    excess.append(raw_excess)
                if raw_return is not None and raw_benchmark is not None:
                    beat_benchmark += raw_return > raw_benchmark

        def average(values: list[float]) -> float | None:
            return round(sum(values) / len(values), 2) if values else None

        def med(values: list[float]) -> float | None:
            return round(float(median(values)), 2) if values else None

        return ForwardCohortStats(
            batch_count=len(snapshots),
            matured_batch_count=matured_batches,
            pick_count=picks,
            evaluable_count=len(returns),
            pending_count=pending,
            unavailable_count=unavailable,
            positive_return_count=positive,
            hit_rate=round(positive / len(returns) * 100, 1) if returns else None,
            average_return_pct=average(returns),
            median_return_pct=med(returns),
            benchmark_evaluable_count=len(benchmark),
            average_benchmark_return_pct=average(benchmark),
            excess_evaluable_count=len(excess),
            average_excess_return_pct=average(excess),
            median_excess_return_pct=med(excess),
            beat_benchmark_count=beat_benchmark,
            beat_benchmark_rate=(round(beat_benchmark / len(excess) * 100, 1)
                                 if excess else None),
            entry_restricted_count=restricted,
        )

    def _build_batch_cohorts(self, review: SnapshotReviewDetail) -> dict[str, dict[str, ForwardCohortStats]]:
        snapshot = review.snapshot
        cohorts = {}
        for horizon in (1, 5, 20):
            maturity = {snapshot.snapshot_id: self._is_forward_horizon_matured(snapshot, horizon)}
            cohorts[f"{horizon}D"] = {
                "top10": self._cohort_stats([snapshot], [review], horizon, "top10", maturity),
                "full_batch": self._cohort_stats([snapshot], [review], horizon, "full_batch", maturity),
            }
        return cohorts

    def _timeline_metric(
        self, review: SnapshotReviewDetail, snapshot: SelectionSnapshot, horizon: int, cohort: str,
        matured: bool,
    ) -> ForwardTimelineMetric:
        summary = self._cohort_stats(
            [snapshot], [review], horizon, cohort, {snapshot.snapshot_id: matured},
        )
        return ForwardTimelineMetric(
            matured=summary.matured_batch_count == 1,
            evaluable_count=summary.evaluable_count,
            pending_count=summary.pending_count,
            unavailable_count=summary.unavailable_count,
            hit_rate=summary.hit_rate,
            average_return_pct=summary.average_return_pct,
            average_excess_return_pct=summary.average_excess_return_pct,
        )

    @request_memo()
    def get_forward_batch_stats(self, strategy_id: str | None = None) -> ForwardBatchStats:
        # An omitted selector is the frozen v1 compatibility view. Callers
        # that want another strategy must opt in explicitly, so no endpoint
        # silently combines hit rates across rule versions.
        strategy_id = strategy_id or FORWARD_RULE_VERSION
        with self._lock:
            batches = [s for s in self._read_snapshots_raw() if s.record_type == "forward_batch"]
        if not is_supported_strategy(strategy_id):
            raise ValueError(f"不支援的前瞻策略: {strategy_id}")
        batches = [s for s in batches if s.strategy_id == strategy_id]
        metadata = strategy_metadata(strategy_id)
        stats = ForwardBatchStats(
            strategy_id=strategy_id,
            strategy_name=metadata["name"],
            batches_count=len(batches),
            picks_count=sum(len(s.items) for s in batches),
        )
        if not batches:
            return stats

        inputs = self._forward_review_inputs()
        reviews = [self._cached_forward_review(snapshot, inputs) for snapshot in batches]
        checked = {review.entry_restriction_status for review in reviews}
        stats.entry_restriction_status = ("unavailable" if checked == {"unavailable"}
                                          else "available" if checked == {"available"} else "partial")
        stats.entry_restriction_unchecked_count = sum(
            review.entry_restriction_status == "unavailable" for review in reviews)
        stats.entry_restricted_count = sum(review.entry_restricted_count for review in reviews)
        maturity_by_horizon = {
            horizon: {
                snapshot.snapshot_id: self._is_forward_horizon_matured(snapshot, horizon)
                for snapshot in batches
            }
            for horizon in (1, 5, 20)
        }
        stats.horizons = {
            f"{horizon}D": {
                "top10": self._cohort_stats(
                    batches, reviews, horizon, "top10", maturity_by_horizon[horizon],
                ),
                "full_batch": self._cohort_stats(
                    batches, reviews, horizon, "full_batch", maturity_by_horizon[horizon],
                ),
            }
            for horizon in (1, 5, 20)
        }
        stats.timeline = [
            ForwardBatchTimeline(
                snapshot_id=snapshot.snapshot_id,
                source_date=snapshot.source_data_date or snapshot.as_of_date,
                target_entry_date=snapshot.target_trade_date,
                candidate_count=len(snapshot.items),
                top10={str(horizon) + "D": self._timeline_metric(
                           review, snapshot, horizon, "top10",
                           maturity_by_horizon[horizon][snapshot.snapshot_id],
                       )
                       for horizon in (1, 5, 20)},
                full_batch={str(horizon) + "D": self._timeline_metric(
                                review, snapshot, horizon, "full_batch",
                                maturity_by_horizon[horizon][snapshot.snapshot_id],
                            )
                            for horizon in (1, 5, 20)},
            )
            for snapshot, review in sorted(
                zip(batches, reviews, strict=True),
                key=lambda pair: (pair[0].source_data_date or pair[0].as_of_date,
                                  pair[0].snapshot_id),
            )
        ]
        for horizon in (1, 5, 20):
            prefix = f"h{horizon}d"
            full = stats.horizons[f"{horizon}D"]["full_batch"]
            items = [item for review in reviews for item in review.evaluated_items
                     if not item.entry_restricted]
            reference_returns = [getattr(item, f"{prefix}_reference_close_return_pct") for item in items
                                 if getattr(item, f"{prefix}_reference_close_status") == "completed"]
            setattr(stats, f"{prefix}_evaluated_count", full.evaluable_count)
            setattr(stats, f"{prefix}_pending_count", full.pending_count)
            setattr(stats, f"{prefix}_unavailable_count", full.unavailable_count)
            setattr(stats, f"{prefix}_hit_rate_pct", full.hit_rate)
            setattr(stats, f"{prefix}_avg_return_pct", full.average_return_pct)
            setattr(stats, f"{prefix}_bm_evaluated_count", full.benchmark_evaluable_count)
            setattr(stats, f"{prefix}_bm_avg_return_pct", full.average_benchmark_return_pct)
            setattr(stats, f"{prefix}_excess_evaluated_count", full.excess_evaluable_count)
            setattr(stats, f"{prefix}_avg_excess_pct", full.average_excess_return_pct)
            setattr(stats, f"{prefix}_reference_close_evaluated_count", len(reference_returns))
            setattr(stats, f"{prefix}_reference_close_avg_return_pct",
                    round(sum(reference_returns) / len(reference_returns), 2)
                    if reference_returns else None)
        return stats

    def _cached_forward_review(
        self, snapshot: SelectionSnapshot, inputs: tuple | None = None,
    ) -> SnapshotReviewDetail:
        """Share reviews; pending cache expires on price/evidence changes or market close."""
        fingerprint = self._forward_batch_fingerprint(
            snapshot, inputs if inputs is not None else self._forward_review_inputs()
        )
        with self._lock:
            cached = self._completed_forward_reviews.get(snapshot.snapshot_id)
        now = taipei_now()
        phase = (now.date(), now >= market_close(now.date()))
        if cached and cached[0] in (fingerprint, (fingerprint, phase)):
            return self._with_entry_restrictions(cached[1])
        review = self._get_forward_batch_review(snapshot)
        terminal = all(
            item.entry_status != "pending"
            and getattr(item, f"h{horizon}d_status") != "pending"
            and getattr(item, f"h{horizon}d_bm_status") != "pending"
            for item in review.evaluated_items for horizon in (1, 5, 20)
        )
        with self._lock:
            self._completed_forward_reviews[snapshot.snapshot_id] = (
                fingerprint if terminal else (fingerprint, phase), review,
            )
        return self._with_entry_restrictions(review)

    def _entry_regulatory_events(self) -> tuple[list, str, datetime | None]:
        """Read the saved official-event snapshot once per request, whatever its age; never fetches."""
        memo = _REQUEST_MEMO.get()
        if memo is not None and (self, "regulatory") in memo:
            return memo[(self, "regulatory")]
        from app.taiwan.events_service import get_event_service

        try:
            events, status, as_of = get_event_service().get_cached_regulatory_snapshot(any_age=True)
            saved_at = datetime.fromisoformat(as_of) if as_of else None
        except Exception as exc:
            logger.warning("Regulatory snapshot unavailable for forward review: %s", exc)
            events, status, saved_at = [], "unavailable", None
        if status not in ("available", "partial") or saved_at is None:
            events, status, saved_at = [], "unavailable", None
        if memo is not None:
            memo[(self, "regulatory")] = (events, status, saved_at)
        return events, status, saved_at

    @staticmethod
    def _announced_before_open(event, target: date) -> bool:
        if event.published_at:
            try:
                return datetime.fromisoformat(event.published_at) < event_market_open(target)
            except (ValueError, TypeError):
                pass  # unusable timestamp: fall back to the date rule below
        # Official regulatory feeds carry no announcement time, only a date (the
        # announcement/list date). Only a date strictly before the entry day provably
        # precedes the 09:00 open; same-day or later dates do not count. Wrongly
        # excluding a tradeable pick would drop exactly the bad-news names and flatter
        # the statistics, so an unprovable announcement time never marks a pick.
        return event.event_date < target.isoformat()

    def _with_entry_restrictions(self, review: SnapshotReviewDetail) -> SnapshotReviewDetail:
        """Re-check locked picks against events announced before the entry open.

        The cached review and the stored batch stay untouched; a copy is marked.
        """
        status, marks = self._entry_recheck(review.snapshot)
        return self._mark_entry_restrictions(review, status, marks)

    def record_entry_rechecks(self) -> int:
        """Check every unrecorded forward batch the current snapshot covers; returns how many.

        Runs after the lock refreshes the regulatory feed, so a batch is checked even when
        nobody opens the review page while a snapshot still covers its entry session.
        """
        recorded = self._entry_rechecks()
        with request_memo():  # read the regulatory snapshot once for the whole pass
            return sum(self._entry_recheck(batch)[0] != "unavailable" for batch in self.read_snapshots()
                       if batch.record_type == "forward_batch" and batch.snapshot_id not in recorded)

    def _entry_recheck(self, snapshot: SelectionSnapshot) -> tuple[str, dict[str, str]]:
        from app.taiwan.events_service import get_event_service

        recorded = self._entry_rechecks().get(snapshot.snapshot_id)
        if recorded is not None:
            return recorded["status"], recorded["marks"]
        events, status, saved_at = self._entry_regulatory_events()
        marks: dict[str, str] = {}
        target = date.fromisoformat(snapshot.target_trade_date) if snapshot.target_trade_date else None
        # The official feed lists events that are currently in force. A snapshot taken before
        # the entry open cannot hold later announcements, and one taken long after may have
        # dropped an expired disposition (periods run at least 5 sessions from entry at the
        # latest). Outside that window this batch is reported as not checked, never as clear.
        if target is None or saved_at is None or not (
                event_market_open(target) <= saved_at <= event_market_open(target) + _ENTRY_RECHECK_WINDOW):
            return "unavailable", {}
        try:
            known = [ev for ev in events if self._announced_before_open(ev, target)]
            event_svc = get_event_service()
            for item in snapshot.items:
                # Same rule as the screener's lock-time exclusion.
                risk = event_svc.check_symbol_risk_status(item.symbol, target_date=target, events=known)
                if risk["is_disposition"]:
                    marks[item.symbol] = "處置股"
                elif risk["is_suspended"] or risk.get("has_risk_event", False):
                    marks[item.symbol] = str(risk.get("risk_reason") or "監管限制")
        except Exception as exc:
            logger.warning("Entry restriction recheck failed for %s: %s", snapshot.snapshot_id, exc)
            return "unavailable", {}
        # Keep the in-window result: a later snapshot no longer covers this entry session.
        self._record_entry_recheck(snapshot.snapshot_id, status, marks, saved_at)
        return status, marks

    def _entry_recheck_path(self) -> Path:
        return self.path.with_name("forward_entry_rechecks.json")

    def _entry_rechecks(self) -> dict[str, dict]:
        try:
            return json.loads(self._entry_recheck_path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("Entry restriction recheck record unreadable: %s", exc)
            return {}

    def _record_entry_recheck(self, snapshot_id: str, status: str, marks: dict[str, str],
                              saved_at: datetime | None) -> None:
        try:
            with self._write_guard():
                records = self._entry_rechecks()
                if snapshot_id in records:
                    return
                records[snapshot_id] = {"status": status, "marks": marks,
                                        "events_saved_at": saved_at.isoformat() if saved_at else None}
                path = self._entry_recheck_path()
                temp = path.with_suffix(".tmp")
                temp.write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")
                temp.replace(path)
        except OSError as exc:
            logger.warning("Entry restriction recheck not recorded for %s: %s", snapshot_id, exc)

    def _mark_entry_restrictions(self, review: SnapshotReviewDetail, status: str,
                                 marks: dict[str, str]) -> SnapshotReviewDetail:
        detail = review.model_copy(update={
            "entry_restriction_status": status,
            "evaluated_items": [
                item.model_copy(update={"entry_restricted": item.symbol in marks,
                                        "entry_restriction_reason": marks.get(item.symbol)})
                for item in review.evaluated_items
            ],
        })
        return self._summarize_forward_detail(detail) if marks else detail

    def _forward_review_inputs(self) -> tuple:
        """Read local versions once; each batch selects its own date window below."""
        memo = _REQUEST_MEMO.get()
        if memo is not None and (self, "inputs") in memo:
            return memo[(self, "inputs")]

        def file_versions(paths) -> tuple:
            versions = []
            for path in paths:
                try:
                    stat = path.stat()
                    versions.append((path, stat.st_mtime_ns, stat.st_size))
                except FileNotFoundError:
                    continue
            return tuple(versions)

        daily = file_versions(self.daily_store._data_dir.glob("date=*/part.parquet"))
        census = file_versions(self.census_store._data_dir.glob("exchange=*/date=*/part.parquet")) if self.census_store else ()
        actions = file_versions((self.action_store.path,
                                self.action_store.path.with_name("coverage.json")))
        if memo is not None:
            memo[(self, "inputs")] = (daily, census, actions)
        return daily, census, actions

    def _forward_batch_fingerprint(self, snapshot: SelectionSnapshot, inputs: tuple) -> tuple:
        """A later unrelated daily refresh must not evict an old terminal batch."""
        source = date.fromisoformat(snapshot.source_data_date or snapshot.as_of_date)
        end = source + timedelta(days=100)  # _get_forward_trading_days scans this range.

        def in_window(path: Path) -> bool:
            try:
                day = date.fromisoformat(path.parent.name.removeprefix("date="))
                return source <= day <= end
            except ValueError:
                return False

        daily, census, actions = inputs
        versions = tuple(sorted(
            (str(path), mtime, size)
            for path, mtime, size in (*daily, *census) if in_window(path)
        ))
        action_versions = tuple(sorted((str(path), mtime, size) for path, mtime, size in actions))
        calendar = (tuple(sorted(d for d in self.calendar.known_holidays if source <= d <= end)),
                    tuple(sorted(d for d in self.calendar.known_trading_days if source <= d <= end)))
        snapshot_hash = hashlib.sha256(snapshot.model_dump_json().encode("utf-8")).hexdigest()
        return snapshot_hash, versions, action_versions, calendar

    def _daily_generation(self) -> tuple:
        """Fingerprint the partitions consumed by the canonical screener."""
        return self._partition_generation(self.daily_store._data_dir)

    @staticmethod
    def _partition_generation(data_dir: Path) -> tuple:
        versions = []
        for path in data_dir.glob("date=*/part.parquet"):
            try:
                stat = path.stat()
                versions.append((str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino))
            except FileNotFoundError:
                continue
        return tuple(sorted(versions))

    def _census_generation(self) -> tuple:
        if self.census_store is None:
            return ()
        versions = []
        for path in self.census_store._data_dir.glob("exchange=*/date=*/part.parquet"):
            try:
                stat = path.stat()
                versions.append((str(path), stat.st_mtime_ns, stat.st_size, stat.st_ino))
            except FileNotFoundError:
                continue
        return tuple(sorted(versions))

    def get_snapshot_review(self, snapshot_id: str) -> SnapshotReviewDetail | None:
        """Evaluate a snapshot across 1D, 5D, 20D horizons."""
        snapshot = self.get_snapshot(snapshot_id)
        if not snapshot:
            return None
        return self.review_snapshot(snapshot)

    @request_memo()
    def review_snapshot(self, snapshot: SelectionSnapshot) -> SnapshotReviewDetail:
        """Evaluate an already read immutable snapshot through the same review path."""
        if snapshot.record_type == "forward_batch":
            return self._cached_forward_review(snapshot)

        try:
            as_of_dt = date.fromisoformat(snapshot.as_of_date)
        except Exception:
            as_of_dt = datetime.fromisoformat(snapshot.created_at).date()

        forward_days = self._get_forward_trading_days(as_of_dt)

        # Horizons: 1D = index 0, 5D = index 4, 20D = index 19
        d_1d = forward_days[0] if len(forward_days) >= 1 else None
        d_5d = forward_days[4] if len(forward_days) >= 5 else None
        d_20d = forward_days[19] if len(forward_days) >= 20 else None
        now_tpe = taipei_now()
        d_1d = d_1d if d_1d and now_tpe >= market_close(d_1d) else None
        d_5d = d_5d if d_5d and now_tpe >= market_close(d_5d) else None
        d_20d = d_20d if d_20d and now_tpe >= market_close(d_20d) else None

        def missing_state(horizon: int, target: date | None) -> HorizonStatus:
            if target is not None:
                return "unavailable"
            due = self._potential_horizon_due(as_of_dt, horizon)
            return "unavailable" if now_tpe >= market_close(due) else "pending"

        symbols = [item.symbol for item in snapshot.items]
        all_symbols = list(set([*symbols, DEFAULT_BENCHMARK_SYMBOL]))

        # Read prices
        prices_entry = self._get_close_prices(all_symbols, as_of_dt)
        prices_1d = self._get_close_prices(all_symbols, d_1d) if d_1d else {}
        prices_5d = self._get_close_prices(all_symbols, d_5d) if d_5d else {}
        prices_20d = self._get_close_prices(all_symbols, d_20d) if d_20d else {}

        # Returns are measured on the exit session's price basis; an ex-date is not a loss.
        horizon_end = max((d for d in (d_1d, d_5d, d_20d) if d), default=as_of_dt)
        events_by_symbol: dict[str, list[CorporateActionEvent]] = {}
        for event in self.action_store.observed_events():
            if event.symbol in all_symbols and as_of_dt < event.effective_date <= horizon_end:
                events_by_symbol.setdefault(event.symbol, []).append(event)

        def realized(symbol: str, entry: float | None, end: date | None, prices: dict[str, float]) -> float | None:
            if end is None or symbol not in prices:
                return None
            return self._reference_close_return(symbol, as_of_dt, end, entry, {"close": prices[symbol]},
                                                events_by_symbol.get(symbol, ()))

        # Benchmark returns
        bm_entry = prices_entry.get(DEFAULT_BENCHMARK_SYMBOL)
        bm_raw_returns: dict[int, float] = {}

        for horizon, end, prices in ((1, d_1d, prices_1d), (5, d_5d, prices_5d), (20, d_20d, prices_20d)):
            value = realized(DEFAULT_BENCHMARK_SYMBOL, bm_entry, end, prices)
            if value is not None:
                bm_raw_returns[horizon] = value
        bm_ret_1d, bm_ret_5d, bm_ret_20d = (
            round(bm_raw_returns[h], 2) if h in bm_raw_returns else None for h in (1, 5, 20))

        evaluated_items: list[HorizonReviewItem] = []
        ret_5d_list: list[float] = []
        ret_20d_list: list[float] = []
        excess_5d_list: list[float] = []
        excess_20d_list: list[float] = []

        for item in snapshot.items:
            entry_p = item.price
            if entry_p <= 0 and item.symbol in prices_entry:
                entry_p = prices_entry[item.symbol]

            # 1D
            h1_price: float | None = None
            h1_ret: float | None = None
            h1_status: HorizonStatus = missing_state(1, d_1d)
            h1_excess: float | None = None
            h1_raw = realized(item.symbol, entry_p, d_1d, prices_1d)
            if h1_raw is not None:
                h1_price = prices_1d[item.symbol]
                h1_ret = round(h1_raw, 2)
                h1_status = "completed"
                if bm_ret_1d is not None:
                    h1_excess = round(h1_ret - bm_ret_1d, 2)

            # 5D
            h5_price: float | None = None
            h5_ret: float | None = None
            h5_status: HorizonStatus = missing_state(5, d_5d)
            h5_excess: float | None = None
            h5_raw = realized(item.symbol, entry_p, d_5d, prices_5d)
            if h5_raw is not None:
                h5_price = prices_5d[item.symbol]
                h5_ret = round(h5_raw, 2)
                h5_status = "completed"
                ret_5d_list.append(h5_raw)
                if bm_ret_5d is not None:
                    h5_excess = round(h5_ret - bm_ret_5d, 2)
                    excess_5d_list.append(h5_excess)

            # 20D
            h20_price: float | None = None
            h20_ret: float | None = None
            h20_status: HorizonStatus = missing_state(20, d_20d)
            h20_excess: float | None = None
            h20_raw = realized(item.symbol, entry_p, d_20d, prices_20d)
            if h20_raw is not None:
                h20_price = prices_20d[item.symbol]
                h20_ret = round(h20_raw, 2)
                h20_status = "completed"
                ret_20d_list.append(h20_raw)
                if bm_ret_20d is not None:
                    h20_excess = round(h20_ret - bm_ret_20d, 2)
                    excess_20d_list.append(h20_excess)

            evaluated_items.append(
                HorizonReviewItem(
                    symbol=item.symbol,
                    name=item.name,
                    rank=item.rank,
                    entry_price=entry_p,
                    entry_date=as_of_dt.isoformat(),
                    entry_status="completed" if entry_p > 0 else "unavailable",
                    quant_score=item.quant_score,
                    match_reasons=item.match_reasons,
                    fundamental_summary=item.fundamental_summary,
                    chips_summary=item.chips_summary,
                    event_risk_summary=item.event_risk_summary,
                    h1d_price=h1_price,
                    h1d_return_pct=h1_ret,
                    h1d_raw_return_pct=h1_raw,
                    h1d_status=h1_status,
                    h1d_outcome_date=d_1d.isoformat() if d_1d else None,
                    h1d_bm_return_pct=bm_ret_1d,
                    h1d_raw_bm_return_pct=bm_raw_returns.get(1),
                    h1d_raw_excess_pct=(h1_raw - bm_raw_returns[1] if h1_raw is not None and 1 in bm_raw_returns else None),
                    h1d_bm_status=("completed" if bm_ret_1d is not None else
                                   missing_state(1, d_1d)),
                    h1d_excess_pct=h1_excess,
                    h5d_price=h5_price,
                    h5d_return_pct=h5_ret,
                    h5d_raw_return_pct=h5_raw,
                    h5d_status=h5_status,
                    h5d_outcome_date=d_5d.isoformat() if d_5d else None,
                    h5d_bm_return_pct=bm_ret_5d,
                    h5d_raw_bm_return_pct=bm_raw_returns.get(5),
                    h5d_raw_excess_pct=(h5_raw - bm_raw_returns[5] if h5_raw is not None and 5 in bm_raw_returns else None),
                    h5d_bm_status=("completed" if bm_ret_5d is not None else
                                   missing_state(5, d_5d)),
                    h5d_excess_pct=h5_excess,
                    h20d_price=h20_price,
                    h20d_return_pct=h20_ret,
                    h20d_raw_return_pct=h20_raw,
                    h20d_status=h20_status,
                    h20d_outcome_date=d_20d.isoformat() if d_20d else None,
                    h20d_bm_return_pct=bm_ret_20d,
                    h20d_raw_bm_return_pct=bm_raw_returns.get(20),
                    h20d_raw_excess_pct=(h20_raw - bm_raw_returns[20] if h20_raw is not None and 20 in bm_raw_returns else None),
                    h20d_bm_status=("completed" if bm_ret_20d is not None else
                                    missing_state(20, d_20d)),
                    h20d_excess_pct=h20_excess,
                    benchmark_symbol=DEFAULT_BENCHMARK_SYMBOL,
                    benchmark_name=DEFAULT_BENCHMARK_NAME,
                )
            )

        avg_5d = round(sum(ret_5d_list) / len(ret_5d_list), 2) if ret_5d_list else None
        avg_20d = round(sum(ret_20d_list) / len(ret_20d_list), 2) if ret_20d_list else None
        avg_excess_5d = round(sum(excess_5d_list) / len(excess_5d_list), 2) if excess_5d_list else None
        avg_excess_20d = round(sum(excess_20d_list) / len(excess_20d_list), 2) if excess_20d_list else None

        return SnapshotReviewDetail(
            snapshot=snapshot,
            evaluated_items=evaluated_items,
            h1d_evaluated_count=sum(i.h1d_status == "completed" for i in evaluated_items),
            h5d_evaluated_count=len(ret_5d_list),
            h20d_evaluated_count=len(ret_20d_list),
            h5d_avg_return_pct=avg_5d,
            h20d_avg_return_pct=avg_20d,
            h5d_bm_avg_return_pct=bm_ret_5d,
            h20d_bm_avg_return_pct=bm_ret_20d,
            h5d_avg_excess_pct=avg_excess_5d,
            h20d_avg_excess_pct=avg_excess_20d,
            h1d_pending_count=sum(i.h1d_status == "pending" for i in evaluated_items),
            h1d_unavailable_count=sum(i.h1d_status == "unavailable" for i in evaluated_items),
            h5d_pending_count=sum(i.h5d_status == "pending" for i in evaluated_items),
            h5d_unavailable_count=sum(i.h5d_status == "unavailable" for i in evaluated_items),
            h20d_pending_count=sum(i.h20d_status == "pending" for i in evaluated_items),
            h20d_unavailable_count=sum(i.h20d_status == "unavailable" for i in evaluated_items),
        )

    @request_memo()
    def list_snapshots(
        self, record_type: str | None = None, strategy_id: str | None = None,
    ) -> list[SnapshotListItem]:
        """List snapshots with summarized evaluation metrics, optionally by record type."""
        with self._lock:
            raw_list = self._read_snapshots_raw()
        stored = self._first_by_id(raw_list)
        if record_type is not None:
            raw_list = [s for s in raw_list if s.record_type == record_type]
        if strategy_id is not None:
            raw_list = [s for s in raw_list if s.strategy_id == strategy_id]

        # Sort newest first
        raw_list.sort(key=lambda s: s.created_at, reverse=True)
        forward_inputs = self._forward_review_inputs() if any(
            s.record_type == "forward_batch" for s in raw_list
        ) else None

        result: list[SnapshotListItem] = []
        for s in raw_list:
            # The file was read once above; reviewing by id would re-parse it per snapshot.
            review = (self._cached_forward_review(s, forward_inputs)
                      if s.record_type == "forward_batch" else self.review_snapshot(stored[s.snapshot_id]))
            result.append(
                SnapshotListItem(
                    snapshot_id=s.snapshot_id,
                    created_at=s.created_at,
                    strategy_id=s.strategy_id,
                    strategy_version=s.strategy_version,
                    strategy_name=s.strategy_name,
                    source=s.source,
                    as_of_date=s.as_of_date,
                    selected_count=len(s.items),
                    record_type=s.record_type,
                    observation_origin=s.observation_origin,
                    locked_at=s.locked_at,
                    source_data_date=s.source_data_date,
                    target_trade_date=s.target_trade_date,
                    target_trade_date_status=s.target_trade_date_status,
                    rule_version=s.rule_version,
                    evaluation_basis=s.evaluation_basis,
                    risk_source_status=s.risk_source_status,
                    risk_source_as_of=s.risk_source_as_of,
                    risk_target_date=s.risk_target_date,
                    selection_indicator_basis=s.selection_indicator_basis,
                    trend_adjustment_status=s.trend_adjustment_status,
                    h5d_evaluated_count=review.h5d_evaluated_count,
                    h20d_evaluated_count=review.h20d_evaluated_count,
                    h1d_pending_count=review.h1d_pending_count,
                    h5d_pending_count=review.h5d_pending_count,
                    h20d_pending_count=review.h20d_pending_count,
                    h1d_matured=self._is_forward_horizon_matured(s, 1),
                    h5d_matured=self._is_forward_horizon_matured(s, 5),
                    h20d_matured=self._is_forward_horizon_matured(s, 20),
                    h5d_avg_return_pct=review.h5d_avg_return_pct,
                    h20d_avg_return_pct=review.h20d_avg_return_pct,
                    h5d_bm_return_pct=review.h5d_bm_avg_return_pct,
                    h20d_bm_return_pct=review.h20d_bm_avg_return_pct,
                    h5d_excess_pct=review.h5d_avg_excess_pct,
                    h20d_excess_pct=review.h20d_avg_excess_pct,
                )
            )
        return result

    # ── Strategy & Condition Analytics ──────────────────────────────

    @request_memo()
    def get_strategy_reviews(self, source: str | None = None) -> list[StrategyReviewStats]:
        """Aggregate performance for each saved strategy across all evaluated snapshots."""
        with self._lock:
            raw_list = self._read_snapshots_raw()
        stored = self._first_by_id(raw_list)

        by_strat: dict[str, list[SelectionSnapshot]] = {}
        strat_names: dict[str, str] = {}
        for s in raw_list:
            if s.record_type != "research" or (source is not None and s.source != source):
                continue
            by_strat.setdefault(s.strategy_id, []).append(s)
            strat_names[s.strategy_id] = s.strategy_name

        results: list[StrategyReviewStats] = []
        for strat_id, snapshots in by_strat.items():
            all_ret_5d: list[float] = []
            all_ret_20d: list[float] = []
            all_excess_5d: list[float] = []
            all_excess_20d: list[float] = []
            # Saving the same day's list again is not another observation of the same stock.
            counted: set[tuple[int, str, str]] = set()

            for s in snapshots:
                rev = self.review_snapshot(stored[s.snapshot_id])
                for item in rev.evaluated_items:
                    if (item.h5d_status == "completed" and item.h5d_raw_return_pct is not None
                            and _first_time(counted, (5, s.as_of_date, item.symbol))):
                        all_ret_5d.append(item.h5d_raw_return_pct)
                        if item.h5d_excess_pct is not None:
                            all_excess_5d.append(item.h5d_excess_pct)
                    if (item.h20d_status == "completed" and item.h20d_raw_return_pct is not None
                            and _first_time(counted, (20, s.as_of_date, item.symbol))):
                        all_ret_20d.append(item.h20d_raw_return_pct)
                        if item.h20d_excess_pct is not None:
                            all_excess_20d.append(item.h20d_excess_pct)

            ev_count_5d = len(all_ret_5d)
            ev_count_20d = len(all_ret_20d)

            avg_5d = round(sum(all_ret_5d) / ev_count_5d, 2) if ev_count_5d > 0 else None
            avg_20d = round(sum(all_ret_20d) / ev_count_20d, 2) if ev_count_20d > 0 else None

            # Hit rate definition: Return > 0
            hit_5d = round(len([r for r in all_ret_5d if r > 0]) / ev_count_5d * 100.0, 1) if ev_count_5d > 0 else None
            hit_20d = round(len([r for r in all_ret_20d if r > 0]) / ev_count_20d * 100.0, 1) if ev_count_20d > 0 else None

            bm_exc_5d = round(sum(all_excess_5d) / len(all_excess_5d), 2) if all_excess_5d else None
            bm_exc_20d = round(sum(all_excess_20d) / len(all_excess_20d), 2) if all_excess_20d else None

            results.append(
                StrategyReviewStats(
                    strategy_id=strat_id,
                    strategy_name=strat_names.get(strat_id, strat_id),
                    snapshots_count=len(snapshots),
                    evaluated_picks_5d=ev_count_5d,
                    evaluated_picks_20d=ev_count_20d,
                    avg_return_5d=avg_5d,
                    avg_return_20d=avg_20d,
                    hit_rate_5d=hit_5d,
                    hit_rate_20d=hit_20d,
                    bm_excess_5d=bm_exc_5d,
                    bm_excess_20d=bm_exc_20d,
                )
            )

        # Sort by snapshot count DESC, then evaluated_picks_5d DESC
        results.sort(key=lambda r: (r.snapshots_count, r.evaluated_picks_5d), reverse=True)
        return results

    @request_memo()
    def get_condition_reviews(self) -> list[ConditionReviewStats]:
        """Descriptive analytics grouping evaluated returns by match_reasons."""
        with self._lock:
            raw_list = self._read_snapshots_raw()
        stored = self._first_by_id(raw_list)

        cond_ret_5d: dict[str, list[float]] = {}
        cond_ret_20d: dict[str, list[float]] = {}
        # One stock on one day is one sample per condition, however many lists or strategies saved it.
        counted: set[tuple[int, str, str, str]] = set()

        for s in raw_list:
            if s.record_type != "research":
                continue
            rev = self.review_snapshot(stored[s.snapshot_id])
            for item in rev.evaluated_items:
                reasons = item.match_reasons or ["通用篩選"]
                for reason in reasons:
                    cleaned_reason = reason.strip()
                    if not cleaned_reason:
                        continue
                    if (item.h5d_status == "completed" and item.h5d_raw_return_pct is not None
                            and _first_time(counted, (5, s.as_of_date, item.symbol, cleaned_reason))):
                        cond_ret_5d.setdefault(cleaned_reason, []).append(item.h5d_raw_return_pct)
                    if (item.h20d_status == "completed" and item.h20d_raw_return_pct is not None
                            and _first_time(counted, (20, s.as_of_date, item.symbol, cleaned_reason))):
                        cond_ret_20d.setdefault(cleaned_reason, []).append(item.h20d_raw_return_pct)

        all_conditions = set(cond_ret_5d.keys()) | set(cond_ret_20d.keys())
        stats: list[ConditionReviewStats] = []

        for cond in sorted(all_conditions):
            rets_5d = cond_ret_5d.get(cond, [])
            rets_20d = cond_ret_20d.get(cond, [])

            c5 = len(rets_5d)
            c20 = len(rets_20d)

            is_sufficient = c5 >= SAMPLE_SUFFICIENT_THRESHOLD

            avg_5d = round(sum(rets_5d) / c5, 2) if c5 > 0 else None
            avg_20d = round(sum(rets_20d) / c20, 2) if c20 > 0 else None

            hit_5d = round(len([r for r in rets_5d if r > 0]) / c5 * 100.0, 1) if c5 > 0 else None
            hit_20d = round(len([r for r in rets_20d if r > 0]) / c20 * 100.0, 1) if c20 > 0 else None

            stats.append(
                ConditionReviewStats(
                    condition_label=cond,
                    sample_count_5d=c5,
                    sample_count_20d=c20,
                    is_sample_sufficient=is_sufficient,
                    avg_return_5d=avg_5d,
                    avg_return_20d=avg_20d,
                    hit_rate_5d=hit_5d,
                    hit_rate_20d=hit_20d,
                )
            )

        # Sort by sample count 5D DESC
        stats.sort(key=lambda x: (x.sample_count_5d, x.sample_count_20d), reverse=True)
        return stats


_service_instance: TaiwanSelectionReviewService | None = None
_service_lock = threading.Lock()


def get_selection_review_service() -> TaiwanSelectionReviewService:
    global _service_instance
    with _service_lock:
        if _service_instance is None:
            _service_instance = TaiwanSelectionReviewService()
        return _service_instance


def lock_daily_forward_batches(
    service: TaiwanSelectionReviewService | None = None, *, refresh_events: bool = True,
    only_missing_for: date | None = None,
) -> dict[str, str]:
    """After-close: lock today's forward batch for every strategy (idempotent per session).

    A strategy whose evidence gate fails stays unlocked with its reason; it never blocks the others.
    """
    from app.taiwan.selection_v2 import STRATEGY_IDS

    svc = service or get_selection_review_service()
    result: dict[str, str] = {}
    already_locked = set()
    if only_missing_for is not None:
        from app.taiwan.weekly_selection_review import file_sha256, next_session

        day = only_missing_for
        if svc.daily_store.latest_date() != day:
            return {s: "skipped: target_session_mismatch" for s in STRATEGY_IDS}
        week_dir = svc.path.parent / "weekly_selection" / day.strftime("%G-W%V")
        weekly_due = None
        for batch in svc.read_snapshots():
            if batch.record_type != "forward_batch" or batch.source_data_date != day.isoformat():
                continue
            already_locked.add(batch.strategy_id)
            if batch.weekly_capture_error:
                result[batch.strategy_id] = f"skipped: weekly_capture_rejected ({batch.weekly_capture_error})"
                continue
            if not batch.weekly_records_sha256 and weekly_due is None:
                following = next_session(day, svc.calendar, svc.census_store, use_official_schedule=svc.census_store is not None)
                weekly_due = day.isocalendar()[:2] != following.isocalendar()[:2]
            if batch.weekly_records_sha256 or weekly_due:
                ledger = week_dir / f"{batch.strategy_id}.jsonl"
                if not ledger.is_file() or file_sha256(ledger) != batch.weekly_records_sha256:
                    continue
            result[batch.strategy_id] = batch.snapshot_id
    pending = [s for s in STRATEGY_IDS if s not in result]
    if refresh_events and any(s not in already_locked for s in pending):
        # The lock gate needs a regulatory snapshot younger than its 1-hour cache, which the
        # after-close market refresh does not touch (same refresh the manual update runs).
        try:
            from app.taiwan.events_service import get_event_service

            get_event_service().get_all_regulatory_and_official_events(force_refresh=True)
        except Exception as exc:  # the gate then fails closed per strategy
            logger.warning("regulatory refresh before forward lock failed: %s", type(exc).__name__)
    if refresh_events and isinstance(svc, TaiwanSelectionReviewService):
        try:
            logger.info("Forward entry restriction rechecks recorded: %d", svc.record_entry_rechecks())
        except Exception:
            logger.exception("Forward entry restriction recheck failed")
    for strategy_id in pending:
        try:
            result[strategy_id] = svc.lock_forward_batch(strategy_id=strategy_id).snapshot_id
        except ValueError as exc:
            result[strategy_id] = f"skipped: {exc}"
        except Exception as exc:  # one strategy must not stop the rest
            logger.exception("forward batch lock failed for %s", strategy_id)
            result[strategy_id] = f"failed: {type(exc).__name__}"
    if isinstance(svc, TaiwanSelectionReviewService):
        from app.taiwan.weekly_selection_review import record_execution_opens

        try:
            record_execution_opens(svc.path.parent / "weekly_selection", svc.daily_store, svc.calendar,
                                   svc.read_snapshots(), svc.census_store)
        except Exception:
            logger.exception("Weekly selection execution-open observation failed")
    return result
