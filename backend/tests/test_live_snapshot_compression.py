"""Compressed live snapshots stay immutable, readable and transferable."""
from __future__ import annotations

import contextlib
import json
import sqlite3
from datetime import date, datetime, timedelta

import pytest

from app.services import device_transfer as dt
from app.taiwan.quant import compact_live_store
from app.taiwan.quant.compact_live_store import compact
from app.taiwan.quant.live_contract import (
    LiveModel,
    LiveSignalBatch,
    canonical_hash,
    canonical_json,
)
from app.taiwan.quant.live_store import (
    LiveConflictError,
    LiveLedger,
    pack_snapshot,
    unpack_snapshot,
)
from app.taiwan.realtime.calendar import TAIPEI_TZ, TaiwanTradingCalendar

DAYS = [date(2026, 9, 21), date(2026, 9, 22)]
SIGNAL = {"symbol": "2330.TWSE", "name": "台積電", "reference_close": 100.0, "rank": 1, "score": 0.9}


def snapshot(model: LiveModel, day: date, note: str = "") -> dict:
    features = [{"symbol": "2330.TWSE", "atr_14": None, "note": "重複內容" * 500}]
    return {
        "contract": "current_live_verified_v1", "signal_session": day,
        "data_cutoff": datetime.combine(day, datetime.min.time(), tzinfo=TAIPEI_TZ) + timedelta(hours=17),
        "model": model.describe(), "usage_scope": "experimental_live", "validation_state": "unvalidated",
        "eligible_universe": [{"symbol": "2330.TWSE", "universe_contract": "current_live_verified_v1"}],
        "features": features, "feature_snapshot_hash": canonical_hash(features),
        "signals": [SIGNAL], "live_readiness": {"status": "verified"}, "note": note,
    }


@pytest.fixture
def ledger(tmp_path):
    clock = [datetime(2026, 9, 21, 17, tzinfo=TAIPEI_TZ)]
    calendar = TaiwanTradingCalendar(known_trading_days={date(2026, 9, 18), *DAYS})
    store = LiveLedger(tmp_path / "taiwan" / "live_quant", clock=lambda: clock[0], evidence=calendar.day_evidence)
    store.activate(LiveModel())
    return store, clock


def raw(store: LiveLedger, sql: str) -> list[tuple]:
    with contextlib.closing(sqlite3.connect(store.root / "signals.sqlite3")) as db:
        return db.execute(sql).fetchall()


def insert_legacy(store: LiveLedger, day: date) -> dict:
    """A run exactly as releases before compression stored it."""
    content = json.loads(canonical_json(snapshot(LiveModel(), day)))
    with store._connect() as db:
        db.execute("INSERT INTO runs VALUES (?,?,?,?,?)",
                   (LiveModel().key, day.isoformat(), canonical_hash(content), canonical_json(content), "then"))
    return content


def test_freeze_stores_compressed_snapshot_with_unchanged_digest_and_content(ledger):
    store, _ = ledger
    model = LiveModel()
    expected = json.loads(canonical_json(snapshot(model, DAYS[0])))
    assert store.freeze(LiveSignalBatch(model, DAYS[0], snapshot(model, DAYS[0])))["status"] == "frozen"

    [(stored, digest)] = raw(store, "SELECT snapshot,digest FROM runs")
    assert isinstance(stored, bytes)
    assert len(stored) < len(canonical_json(expected).encode()) / 5
    assert digest == canonical_hash(expected)
    assert store.read_run(model.key, "2026-09-21")["snapshot"] == expected
    # Conflicting content is retained compressed too.
    with pytest.raises(LiveConflictError):
        store.freeze(LiveSignalBatch(model, DAYS[0], snapshot(model, DAYS[0], "changed")))
    [(payload,)] = raw(store, "SELECT payload FROM conflicts")
    assert json.loads(unpack_snapshot(payload))["note"] == "changed"


def test_legacy_text_and_compressed_runs_read_identically(ledger):
    store, clock = ledger
    model = LiveModel()
    insert_legacy(store, DAYS[0])
    clock[0] += timedelta(days=1)
    store.freeze(LiveSignalBatch(model, DAYS[1], snapshot(model, DAYS[1])))
    assert [type(row[0]) for row in raw(store, "SELECT snapshot FROM runs ORDER BY session")] == [str, bytes]

    newest, legacy = store.list_runs()
    for run in (newest, legacy):
        assert run["signal_count"] == 1
        assert run["live_readiness"] == {"status": "verified"}
        assert run["recommendation_status"] == "tracking"
    ignored = {"session", "snapshot_hash", "frozen_at"}
    assert {k: v for k, v in newest.items() if k not in ignored} == {
        k: v for k, v in legacy.items() if k not in ignored}
    assert [run["signals"] for run in store.outcome_runs(read_only=True)] == [[SIGNAL], [SIGNAL]]
    for day in DAYS:
        assert store.observe_outcome(model.key, day.isoformat(), "2330.TWSE", 1,
                                     {"status": "pending", "value": None}) == "appended"


def test_truncated_snapshot_fails_closed():
    packed = pack_snapshot("內容" * 1000)
    with pytest.raises(ValueError, match="truncated"):
        unpack_snapshot(packed[:-8])


def test_compact_is_lossless_and_keeps_order_triggers_and_original(ledger):
    store, clock = ledger
    contents = {day.isoformat(): insert_legacy(store, day) for day in DAYS}
    store.record_operation({"status": "frozen", "n": 1})
    store.record_operation({"status": "noop", "n": 2})
    source = store.root / "signals.sqlite3"
    original = source.read_bytes()
    before = store.list_runs()

    preview = compact(store.root)
    assert not preview["applied"] and source.read_bytes() == original
    assert not list(store.root.glob(".compact-*"))

    result = compact(store.root, apply=True)
    assert result["rows"] == {"models": 1, "runs": 2, "conflicts": 0, "operations": 2}
    assert (store.root / "signals.sqlite3.precompact").read_bytes() == original
    assert all(isinstance(row[0], bytes) for row in raw(store, "SELECT snapshot FROM runs"))
    assert store.list_runs() == before
    assert {day: store.read_run(LiveModel().key, day)["snapshot"] for day in contents} == contents
    assert store.latest_operation()["n"] == 2
    with contextlib.closing(sqlite3.connect(source)) as db, pytest.raises(sqlite3.IntegrityError, match="immutable"):
        db.execute("DELETE FROM runs")
    # A retained original is never overwritten by a second pass.
    with pytest.raises(FileExistsError):
        compact(store.root, apply=True)
    # The compacted ledger still accepts the next session.
    clock[0] += timedelta(days=1)
    assert store.freeze(LiveSignalBatch(LiveModel(), DAYS[1], snapshot(LiveModel(), DAYS[1])))["status"] == "noop"


@pytest.mark.parametrize("failure", ["verification", "swap"])
def test_compact_failure_leaves_ledger_untouched(ledger, monkeypatch, failure):
    store, _ = ledger
    insert_legacy(store, DAYS[0])
    source = store.root / "signals.sqlite3"
    original = source.read_bytes()
    if failure == "verification":
        monkeypatch.setattr(compact_live_store, "pack_snapshot", lambda text: pack_snapshot(text + " "))
        expected = pytest.raises(ValueError, match="differs")
    else:
        def fail(src, dst):
            # The ledger never goes missing: a connection would recreate it empty.
            assert source.read_bytes() == original
            raise OSError("disk unavailable")

        monkeypatch.setattr(compact_live_store.os, "replace", fail)
        expected = pytest.raises(OSError, match="disk unavailable")
    with expected:
        compact(store.root, apply=True)
    assert source.read_bytes() == original
    assert {p.name for p in store.root.glob("*sqlite3*")} == {"signals.sqlite3"}
    assert not list(store.root.glob(".compact-*"))


@pytest.mark.parametrize("hard_links", [True, False])
def test_mixed_ledger_with_conflicts_compacts_and_reverts_for_older_releases(ledger, monkeypatch, hard_links):
    store, clock = ledger
    model = LiveModel()
    if not hard_links:
        def unsupported(src, dst):
            raise OSError("hard links unsupported")
        monkeypatch.setattr(compact_live_store.os, "link", unsupported)
    insert_legacy(store, DAYS[0])
    with store._connect() as db:
        db.execute("INSERT INTO conflicts VALUES (?,?,?,?,?)",
                   (model.key, DAYS[0].isoformat(), "legacy", '{"note":"舊衝突"}', "then"))
    clock[0] += timedelta(days=1)
    store.freeze(LiveSignalBatch(model, DAYS[1], snapshot(model, DAYS[1])))
    with pytest.raises(LiveConflictError):
        store.freeze(LiveSignalBatch(model, DAYS[1], snapshot(model, DAYS[1], "changed")))
    query = "SELECT snapshot FROM runs UNION ALL SELECT payload FROM conflicts"
    decoded = [unpack_snapshot(row[0]) for row in raw(store, query)]
    runs = store.list_runs()

    assert compact(store.root, apply=True)["rows"]["conflicts"] == 2
    assert {type(row[0]) for row in raw(store, query)} == {bytes}
    assert compact(store.root, apply=True, revert=True)["original"] == "signals.sqlite3.prerevert"
    # Releases before compression select these columns as plain JSON text.
    assert [row[0] for row in raw(store, query)] == decoded
    assert raw(store, "SELECT json_extract(snapshot,'$.signals[0].symbol') FROM runs") == [("2330.TWSE",)] * 2
    assert store.list_runs() == runs


def test_compact_refuses_an_unfinished_transaction(ledger):
    store, _ = ledger
    insert_legacy(store, DAYS[0])
    (store.root / "signals.sqlite3-journal").write_bytes(b"pending")
    with pytest.raises(RuntimeError, match="unfinished transaction"):
        compact(store.root, apply=True)


def test_export_refuses_a_backup_that_could_not_be_restored(ledger, tmp_path, monkeypatch):
    store, _ = ledger
    store.freeze(LiveSignalBatch(LiveModel(), DAYS[0], snapshot(LiveModel(), DAYS[0])))
    home = tmp_path / "user_data"
    home.mkdir()
    size = len(dt.build_backup(["research_tracking"], user_dir=home))
    for limit, value in (("MAX_ARCHIVE_BYTES", size // 2), ("MAX_TOTAL_UNCOMPRESSED", 1024)):
        with monkeypatch.context() as patch, pytest.raises(dt.TransferError, match="可還原的大小上限"):
            patch.setattr(dt, limit, value)
            dt.build_backup(["research_tracking"], user_dir=home)


def test_damaged_compressed_snapshot_is_not_restorable(ledger):
    store, _ = ledger
    store.freeze(LiveSignalBatch(LiveModel(), DAYS[0], snapshot(LiveModel(), DAYS[0])))
    with contextlib.closing(sqlite3.connect(store.root / "signals.sqlite3")) as db:
        db.execute("DROP TRIGGER immutable_runs_UPDATE")
        db.execute("UPDATE runs SET snapshot=substr(snapshot,1,length(snapshot)-8)")
        db.commit()
        data = db.serialize()
    assert dt._validate_entry("research_tracking", "live_quant/signals.sqlite3", data)


def test_backup_round_trip_keeps_compressed_runs_and_marks_format(ledger, tmp_path):
    store, _ = ledger
    model = LiveModel()
    store.freeze(LiveSignalBatch(model, DAYS[0], snapshot(model, DAYS[0])))
    home, office = tmp_path / "user_data", tmp_path / "office" / "user_data"
    home.mkdir()
    blob = dt.build_backup(["research_tracking"], user_dir=home)
    assert dt.preview(blob)["backup_version"] == 2 and dt.preview(blob)["compatible"]
    dt.restore(blob, ["research_tracking"], user_dir=office)
    restored = LiveLedger(office.parent / "taiwan" / "live_quant")
    assert restored.read_run(model.key, "2026-09-21") == store.read_run(model.key, "2026-09-21")
    # Categories older apps can still read keep the older format number.
    assert dt.preview(dt.build_backup(["watchlist"], user_dir=home))["backup_version"] == 1


def test_backup_finds_machine_paths_inside_compressed_snapshots(ledger, tmp_path):
    store, _ = ledger
    model = LiveModel()
    store.freeze(LiveSignalBatch(model, DAYS[0], snapshot(model, DAYS[0], r"C:\Users\private\records")))
    home = tmp_path / "user_data"
    home.mkdir()
    with pytest.raises(dt.TransferError, match="含本機路徑"):
        dt.build_backup(["research_tracking"], user_dir=home)
