import sqlite3
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.jobs import daily_pipeline
from app.taiwan import daily_update, selection_review_service
from app.taiwan.quant import live_runner


def test_scheduler_market_refresh_is_complete_before_quant_failure(monkeypatch, taiwan_data_env):
    monkeypatch.setattr(daily_pipeline, "taipei_now", lambda: datetime.fromisoformat("2026-10-08T16:30:00+08:00"))
    scheduler = Mock()
    monkeypatch.setattr(daily_pipeline, "AsyncIOScheduler", lambda **kwargs: scheduler)
    events = []
    result = SimpleNamespace(overall_status="success", daily=SimpleNamespace(status="success"),
                             institutional=SimpleNamespace(status="success"),
                             margin=SimpleNamespace(status="success"), target_latest_trading_date="2026-10-08",
                             margin_publication_verified=True,
                             freshness=SimpleNamespace(daily_as_of="2026-10-08", daily_status="current", institutional_as_of="2026-10-08",
                                                       margin_as_of="2026-10-08"))

    def refresh(**kwargs):
        events.append("refresh_finished")
        return result

    def research_refresh():
        events.append("research_finished")
        return {"corporate_actions": {"status": "verified"}, "valuation": {"status": "available"}}

    def quant(value, *, app_state=None):
        assert value is result
        assert app_state is daily_pipeline._app_state_ref
        assert events == ["refresh_finished", "research_finished"]
        events.append("quant_failed")
        raise RuntimeError("quant disk full")

    monkeypatch.setattr(daily_update, "TaiwanDailyUpdateService",
                        lambda: SimpleNamespace(run_update=refresh))
    monkeypatch.setattr(daily_pipeline, "_refresh_after_close_research", research_refresh)
    monkeypatch.setattr(live_runner, "run_live_after_refresh", quant)
    monkeypatch.setattr(selection_review_service, "lock_daily_forward_batches", Mock())
    daily_pipeline.start_scheduler(Mock(), Mock())
    job = next(call for call in scheduler.add_job.call_args_list if call.kwargs["id"] == "taiwan_daily_update")
    job.args[0]()
    assert events == ["refresh_finished", "research_finished", "quant_failed"]
    assert result.overall_status == "success"
    assert result.daily.status == "success"
    assert job.kwargs["max_instances"] == 1
    trigger = job.kwargs["trigger"]
    fields = {field.name: str(field) for field in trigger.fields}
    assert fields["day_of_week"] == "mon-fri"
    assert fields["hour"] == "16"
    assert fields["minute"] == "30"
    assert str(trigger.timezone) == "Asia/Taipei"


def test_failed_daily_refresh_skips_quant_with_reason(monkeypatch, taiwan_data_env):
    run = Mock(side_effect=AssertionError("must not run"))
    monkeypatch.setattr(live_runner, "run_live_cycle", run)
    result = live_runner.run_live_after_refresh(SimpleNamespace(daily=SimpleNamespace(status="partial")))
    assert result == {"status": "skipped", "reason": "daily_refresh_not_ready"}
    run.assert_not_called()


def test_run_live_after_refresh_passes_app_state_to_backend_quant_cycle(monkeypatch):
    app_state = object()
    run = Mock(return_value={"freeze": {"status": "noop"}})
    monkeypatch.setattr(live_runner, "run_live_cycle", run)
    result = live_runner.run_live_after_refresh(SimpleNamespace(daily=SimpleNamespace(status="success")),
                                                app_state=app_state)
    assert result == {"freeze": {"status": "noop"}}
    run.assert_called_once_with(app_state=app_state)


def test_freeze_blocker_does_not_block_independent_maturation(monkeypatch):
    from app.taiwan.quant import live_outcomes

    ledger = Mock()
    source = Mock()
    monkeypatch.setattr(live_runner, "LiveLedger", lambda **kw: ledger)
    monkeypatch.setattr(live_runner, "CurrentLiveSource", lambda: source)
    monkeypatch.setattr(live_runner, "run_current_live", lambda **kw: {"status": "blocked"})
    mature = Mock(return_value={"status": "success", "appended": 1})
    monkeypatch.setattr(live_outcomes, "mature_live_outcomes", mature)
    result = live_runner.run_live_cycle()
    assert result["maturation"]["appended"] == 1
    mature.assert_called_once_with(ledger, source)
    source.close.assert_called_once()


def test_live_quant_alerts_use_only_audited_frozen_snapshot(monkeypatch, taiwan_data_env):
    from app.services import alert_store
    from app.taiwan.realtime import monitor_engine

    ledger = Mock()
    ledger.read_run.return_value = {
        "audit_status": "ok",
        "session": "2026-09-24",
        "snapshot": {"signals": [{"symbol": "2330.TWSE", "rank": 1}]},
    }
    events = [{"alert_id": "event-1", "symbol": "2330.TWSE"}]
    engine = Mock()
    append = Mock()
    append.return_value = [events[0]["alert_id"]]

    def evaluate(_signals, _session, *, persist_events, model_key):
        persisted_ids = persist_events(events)
        return [event for event in events if event["alert_id"] in persisted_ids]

    engine.evaluate_quant_top10.side_effect = evaluate
    push = Mock()
    monkeypatch.setattr(monitor_engine, "get_monitor_engine", lambda: engine)
    monkeypatch.setattr(alert_store, "append_many", append)
    app_state = SimpleNamespace(quote_service=SimpleNamespace(push_alerts=push))

    result = live_runner._evaluate_live_quant_alerts(
        {"status": "frozen", "session": "2026-09-24"}, ledger, app_state,
    )

    assert result == {"status": "available", "appended": 1}
    engine.evaluate_quant_top10.assert_called_once()
    assert engine.evaluate_quant_top10.call_args.args == ([{"symbol": "2330.TWSE", "rank": 1}], "2026-09-24")
    assert callable(engine.evaluate_quant_top10.call_args.kwargs["persist_events"])
    assert engine.evaluate_quant_top10.call_args.kwargs["model_key"] == live_runner.PRIMARY_LIVE_MODEL.key
    append.assert_called_once_with(taiwan_data_env["data_dir"], events)
    push.assert_called_once_with(events)


def test_new_quant_exit_rule_is_seeded_from_latest_audited_snapshot(monkeypatch):
    from datetime import date

    session = "2026-09-25"
    run = {
        "audit_status": "ok",
        "session": session,
        "snapshot": {"signals": [{"symbol": "2330.TWSE", "rank": 2}]},
    }
    ledger = Mock()
    ledger.current_session.return_value = date.fromisoformat(session)
    ledger.read_run.return_value = run
    ledger.latest_operation.return_value = {
        "freeze": {"status": "frozen", "session": session},
    }
    source = SimpleNamespace(evidence=object(), close=Mock())
    seeded = Mock(return_value=True)
    engine = SimpleNamespace(seed_quant_exit_rule=seeded)
    monkeypatch.setattr(live_runner, "CurrentLiveSource", lambda: source)
    monkeypatch.setattr(live_runner, "LiveLedger", lambda **_kwargs: ledger)
    monkeypatch.setattr(live_runner, "PRIMARY_LIVE_MODEL", SimpleNamespace(key="model"))

    rule = SimpleNamespace(rule_id="rule-1")
    assert live_runner.seed_quant_exit_rule_from_latest_snapshot(rule, engine)

    ledger.read_run.assert_called_once_with("model", session)
    seeded.assert_called_once_with(
        rule, [{"symbol": "2330.TWSE", "rank": 2}], force=False,
    )
    source.close.assert_called_once_with()


def test_new_quant_exit_rule_is_not_seeded_from_stale_freeze(monkeypatch):
    from datetime import date

    session = "2026-09-25"
    ledger = Mock()
    ledger.current_session.return_value = date.fromisoformat(session)
    ledger.read_run.return_value = {
        "audit_status": "conflict",
        "session": "2026-09-24",
        "snapshot": {"signals": [{"symbol": "2330.TWSE", "rank": 2}]},
    }
    ledger.latest_operation.return_value = {
        "freeze": {"status": "frozen", "session": "2026-09-24"},
    }
    source = SimpleNamespace(evidence=object(), close=Mock())
    engine = SimpleNamespace(seed_quant_exit_rule=Mock())
    monkeypatch.setattr(live_runner, "CurrentLiveSource", lambda: source)
    monkeypatch.setattr(live_runner, "LiveLedger", lambda **_kwargs: ledger)
    monkeypatch.setattr(live_runner, "PRIMARY_LIVE_MODEL", SimpleNamespace(key="model"))

    rule = SimpleNamespace(rule_id="rule-1")
    assert not live_runner.seed_quant_exit_rule_from_latest_snapshot(rule, engine)

    engine.seed_quant_exit_rule.assert_not_called()
    source.close.assert_called_once_with()


@pytest.mark.parametrize("ready,lock_fails", [(True, False), (True, True), (False, False)])
def test_after_close_forward_lock_preserves_ai_and_push_chain(monkeypatch, ready, lock_fails):
    from app.taiwan import auto_ai_explain, auto_watch, push_digest, selection_review_service

    events = []
    status = "success" if ready else "partial"
    result = SimpleNamespace(
        overall_status=status, daily=SimpleNamespace(status=status),
        institutional=SimpleNamespace(status=status), margin=SimpleNamespace(status=status),
        target_latest_trading_date="2026-10-08", margin_publication_verified=True,
        freshness=SimpleNamespace(daily_as_of="2026-10-08", institutional_as_of="2026-10-08", margin_as_of="2026-10-08"),
    )
    monkeypatch.setattr(daily_update, "TaiwanDailyUpdateService",
                        lambda: SimpleNamespace(run_update=lambda **kwargs: result))
    monkeypatch.setattr(daily_pipeline, "_refresh_after_close_research", lambda: events.append("research"))
    monkeypatch.setattr(live_runner, "run_live_after_refresh", lambda *args, **kwargs: events.append("quant"))
    monkeypatch.setattr(auto_watch, "sync_watchlist_plans", lambda: events.append("watch"))

    def lock():
        events.append("lock")
        if lock_fails:
            raise RuntimeError("lock unavailable")

    monkeypatch.setattr(selection_review_service, "lock_daily_forward_batches", lock)
    monkeypatch.setattr(auto_ai_explain, "run_auto_explain", lambda: events.append("ai"))
    push = Mock(side_effect=lambda *args: events.append("push"))
    monkeypatch.setattr(push_digest, "run", push)
    monkeypatch.setattr(daily_pipeline, "notify_daily_data_updated", lambda: events.append("notify"))
    daily_pipeline.run_taiwan_update(trigger="startup_catchup")
    assert events == (["research", "quant", "watch", "lock", "ai", "push"] if ready else ["research", "quant"]) + ["notify"]
    if ready:
        push.assert_called_once_with("evening", "2026-10-08")
    else:
        push.assert_not_called()


@pytest.mark.parametrize("evening", [False, True])
def test_failed_margin_fetch_does_not_hold_the_selection_lock(monkeypatch, evening):
    from app.taiwan import auto_watch, chip_ranking_tracking

    ok = SimpleNamespace(status="success", dates_fetched=0)
    result = SimpleNamespace(
        overall_status="partial", daily=ok, institutional=ok, margin=SimpleNamespace(status="failed"),
        target_latest_trading_date="2026-10-08",
        freshness=SimpleNamespace(daily_as_of="2026-10-08", institutional_as_of="2026-10-08", margin_as_of="2026-10-07"),
    )
    monkeypatch.setattr(daily_update, "TaiwanDailyUpdateService",
                        lambda: SimpleNamespace(run_update=lambda **kwargs: result))
    monkeypatch.setattr(daily_pipeline, "_refresh_after_close_research", Mock())
    monkeypatch.setattr(chip_ranking_tracking, "freeze_latest_ranking", Mock())
    monkeypatch.setattr(live_runner, "run_live_after_refresh", Mock())
    monkeypatch.setattr(daily_pipeline, "notify_daily_data_updated", Mock())
    watch, lock = Mock(), Mock()
    monkeypatch.setattr(auto_watch, "sync_watchlist_plans", watch)
    monkeypatch.setattr(selection_review_service, "lock_daily_forward_batches", lock)
    daily_pipeline.run_taiwan_update(evening=evening, trigger="startup_catchup")
    lock.assert_called_once()
    watch.assert_not_called()  # Everything else after the close still waits for a complete refresh.


def test_update_notifies_daily_data_sse_even_on_evening_early_return(monkeypatch):
    from app.services.quote_service import QuoteService

    result = SimpleNamespace(
        overall_status="success", daily=SimpleNamespace(status="skipped", dates_fetched=0),
        institutional=SimpleNamespace(status="success"), margin=SimpleNamespace(status="success"),
    )
    monkeypatch.setattr(daily_update, "TaiwanDailyUpdateService",
                        lambda: SimpleNamespace(run_update=lambda **kwargs: result))
    from app.taiwan import chip_ranking_tracking
    monkeypatch.setattr(chip_ranking_tracking, "freeze_latest_ranking", lambda: None)
    qs = QuoteService.__new__(QuoteService)
    sub = Mock()
    qs._snapshot_subscribers = lambda: [sub]
    monkeypatch.setattr(daily_pipeline, "_app_state_ref", SimpleNamespace(quote_service=qs))

    daily_pipeline.run_taiwan_update(evening=True)

    sub.notify_daily_data.assert_called_once_with()


def test_evening_final_inputs_retry_selections_without_rerunning_quant(monkeypatch):
    from datetime import date

    from app.taiwan import chip_ranking_tracking

    day = date(2026, 11, 13)
    stats = SimpleNamespace(status="success", dates_fetched=0)
    result = SimpleNamespace(overall_status="success", daily=stats, institutional=stats, margin=stats,
                             target_latest_trading_date=day.isoformat(), margin_publication_verified=False, freshness=SimpleNamespace(
                                 daily_as_of=day.isoformat(), institutional_as_of="2026-11-12", margin_as_of=day.isoformat()))
    monkeypatch.setattr(daily_update, "TaiwanDailyUpdateService",
                        lambda: SimpleNamespace(run_update=lambda **kw: result))
    monkeypatch.setattr(chip_ranking_tracking, "freeze_latest_ranking", Mock())
    monkeypatch.setattr(daily_pipeline, "notify_daily_data_updated", Mock())
    quant, lock = Mock(), Mock()
    monkeypatch.setattr(live_runner, "run_live_after_refresh", quant)
    monkeypatch.setattr(live_runner, "live_list_missing", lambda session: False)
    monkeypatch.setattr(selection_review_service, "lock_daily_forward_batches", lock)
    daily_pipeline.run_taiwan_update(evening=True)
    lock.assert_not_called()  # Institutional flow for this session is not stored yet.
    result.freshness.institutional_as_of = day.isoformat()
    result.freshness.margin_as_of = "2026-11-12"
    daily_pipeline.run_taiwan_update(evening=True)
    # Daily and institutional are in; margin is still unpublished and nothing waits for it.
    lock.assert_called_once_with(only_missing_for=day)
    quant.assert_not_called()


def test_blocked_live_list_is_retried_until_it_exists(tmp_path, monkeypatch):
    """2026-11-30: the 16:30 list was blocked by a dropped connection and no later run retried it."""
    from app.config import settings
    from app.taiwan import chip_ranking_tracking
    from app.taiwan.quant.live_store import LiveLedger

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    day = "2026-11-30"
    stats = SimpleNamespace(status="success", dates_fetched=0)
    result = SimpleNamespace(overall_status="success", daily=stats, institutional=stats, margin=stats,
                             target_latest_trading_date=day, freshness=SimpleNamespace(
                                 daily_as_of=day, institutional_as_of=day, margin_as_of=day))
    monkeypatch.setattr(daily_update, "TaiwanDailyUpdateService",
                        lambda: SimpleNamespace(run_update=lambda **kw: result))
    monkeypatch.setattr(chip_ranking_tracking, "freeze_latest_ranking", Mock())
    monkeypatch.setattr(daily_pipeline, "notify_daily_data_updated", Mock())
    monkeypatch.setattr(selection_review_service, "lock_daily_forward_batches", Mock())
    attempts = []

    def freeze(model):
        with LiveLedger()._connect() as db:
            db.execute("INSERT INTO models VALUES (?,?,?,?)", (model.key, "{}", day, day))
            db.execute("INSERT INTO runs(model_key,session,digest,snapshot,frozen_at) VALUES (?,?,?,?,?)",
                       (model.key, day, model.key, "{}", day))

    def cycle(refreshed, *, app_state=None):
        attempts.append(refreshed.target_latest_trading_date)
        if len(attempts) == 1:
            raise ConnectionError("exchange dropped the connection")
        # The official list comes back first; its comparison model needs one more try.
        freeze((live_runner.PRIMARY_LIVE_MODEL, *live_runner.SHADOW_LIVE_MODELS)[len(attempts) - 2])

    monkeypatch.setattr(live_runner, "run_live_after_refresh", cycle)
    for expected in (1, 2, 3, 3):
        assert daily_pipeline.run_taiwan_update(evening=True, inputs_only=True) is result
        assert len(attempts) == expected
    assert not live_runner.live_list_missing(day)
    assert live_runner.live_list_missing("2026-12-01")

    # A damaged ledger is logged and never stops the market-data catch-up.
    monkeypatch.setattr(LiveLedger, "has_run", Mock(side_effect=sqlite3.DatabaseError("malformed")))
    assert not live_runner.live_list_missing(day)


def test_subscriber_pops_daily_data_flag_once():
    from app.services.quote_service import QuoteSubscriber

    sub = QuoteSubscriber()
    sub.notify_daily_data()
    assert sub.wait(timeout=0) and sub.pop()["daily_data_updated"] is True
    assert sub.pop()["daily_data_updated"] is False


def test_fundamentals_warm_is_registered_at_1730(monkeypatch):
    from app.taiwan import fundamentals_warm

    scheduler = Mock()
    monkeypatch.setattr(daily_pipeline, "AsyncIOScheduler", lambda **kwargs: scheduler)
    warm = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(fundamentals_warm, "warm_fundamentals", warm)
    daily_pipeline.start_scheduler(Mock(), Mock())
    job = next(call for call in scheduler.add_job.call_args_list if call.kwargs["id"] == "taiwan_fundamentals_warm")
    fields = {field.name: str(field) for field in job.kwargs["trigger"].fields}
    assert (fields["day_of_week"], fields["hour"], fields["minute"]) == ("mon-fri", "17", "30")
    assert str(job.kwargs["trigger"].timezone) == "Asia/Taipei"
    assert job.kwargs["max_instances"] == 1
    warm.assert_not_called()
    job.args[0]()
    warm.assert_called_once_with()
