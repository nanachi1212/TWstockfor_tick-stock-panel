"""Offline Unit Tests for Taiwan Realtime Alert Engine (Phase 5B).

Tests:
  - Price Rules (Above, Below, Missing Price)
  - Change % Rules (Above, Below, normalized against prev_close)
  - Volume Rules (shares normalization, volume spike multiple)
  - Data Quality Gate (rejection of stale, daily fallback, delayed sources)
  - Market Status Gate (rejection of unverified, closed, non-trading days)
  - Canonical Price Limits (0050, 00631L, 00632R; rejection of NO_LIMIT 00646)
  - Deduplication (edge-triggered: true -> suppressed, re-arm on false)
  - Cooldown (suppression of rapid toggles within cooldown window)
  - Hysteresis (price must retreat past threshold - hysteresis to re-arm)
  - Batching (only 1 quote request per unique symbol across multiple rules)
"""
from __future__ import annotations

from datetime import datetime

import pytest

from app.taiwan.enrichment.models import SourceMeta
from app.taiwan.realtime.calendar import TAIPEI_TZ, MarketStatus
from app.taiwan.realtime.models import RealtimeStatus, TaiwanRealtimeQuote
from app.taiwan.realtime.monitor_engine import TaiwanMonitorEngine
from app.taiwan.realtime.monitor_models import (
    EvaluationStatus,
    TaiwanAlertSeverity,
    TaiwanMonitorRule,
    TaiwanRuleType,
)
from app.taiwan.universe import TaiwanSecurityMaster
from app.taiwan.universe.models import TaiwanInstrument


@pytest.fixture
def mock_sec_master(tmp_path):
    """Seed Security Master with known instruments."""
    master = TaiwanSecurityMaster(cache_path=tmp_path / "sec_master.parquet")
    tsmc = TaiwanInstrument(
        symbol="2330.TWSE", code="2330", exchange="TWSE", name="台積電",
        instrument_type="stock", listing_status="active", is_supported=True,
        listing_date="1994/09/05", isin="TW0002330008", industry="半導體業",
        cfi_code="ESVUFR", raw_category="股票", source="TWSE_ISIN", updated_at="2026-08-30",
    )
    eink = TaiwanInstrument(
        symbol="8069.TPEX", code="8069", exchange="TPEX", name="元太",
        instrument_type="stock", listing_status="active", is_supported=True,
        listing_date="2004/03/30", isin="TW0008069006", industry="光電業",
        cfi_code="ESVUFR", raw_category="上櫃股票", source="TPEX_ISIN", updated_at="2026-08-30",
    )
    etf_0050 = TaiwanInstrument(
        symbol="0050.TWSE", code="0050", exchange="TWSE", name="元大台灣50",
        instrument_type="etf", listing_status="active", is_supported=True,
        listing_date="2003/06/30", isin="TW0000050004", industry=None,
        cfi_code="CEOJEU", raw_category="ETF", source="TWSE_ISIN", updated_at="2026-08-30",
        etf_category="domestic_equity", classification_source="official_metadata",
        underlying_scope="domestic", leverage_multiplier=1.0,
    )
    etf_00631l = TaiwanInstrument(
        symbol="00631L.TWSE", code="00631L", exchange="TWSE", name="元大台灣50正2",
        instrument_type="etf", listing_status="active", is_supported=True,
        listing_date="2014/10/31", isin="TW00000631L8", industry=None,
        cfi_code="CELJEU", raw_category="ETF", source="TWSE_ISIN", updated_at="2026-08-30",
        etf_category="leveraged", classification_source="official_metadata",
        underlying_scope="domestic", leverage_multiplier=2.0,
    )
    etf_00632r = TaiwanInstrument(
        symbol="00632R.TWSE", code="00632R", exchange="TWSE", name="元大台灣50反1",
        instrument_type="etf", listing_status="active", is_supported=True,
        listing_date="2014/10/31", isin="TW00000632R6", industry=None,
        cfi_code="CELJEU", raw_category="ETF", source="TWSE_ISIN", updated_at="2026-08-30",
        etf_category="leveraged", classification_source="official_metadata",
        underlying_scope="domestic", leverage_multiplier=-1.0,
    )
    etf_00646 = TaiwanInstrument(
        symbol="00646.TWSE", code="00646", exchange="TWSE", name="元大S&P500",
        instrument_type="etf", listing_status="active", is_supported=True,
        listing_date="2015/12/14", isin="TW0000064608", industry=None,
        cfi_code="CEOJEU", raw_category="ETF", source="TWSE_ISIN", updated_at="2026-08-30",
        etf_category="foreign_equity", classification_source="official_metadata",
        underlying_scope="foreign", leverage_multiplier=1.0,
    )
    master._instruments = {
        tsmc.symbol: tsmc,
        eink.symbol: eink,
        etf_0050.symbol: etf_0050,
        etf_00631l.symbol: etf_00631l,
        etf_00632r.symbol: etf_00632r,
        etf_00646.symbol: etf_00646,
    }
    master._loaded = True
    return master


@pytest.fixture
def engine(tmp_path, mock_sec_master, monkeypatch):
    """Instantiate test engine backed by temporary json file."""
    monkeypatch.setattr("app.taiwan.realtime.monitor_engine.get_security_master", lambda: mock_sec_master)
    storage = tmp_path / "test_rules.json"
    return TaiwanMonitorEngine(storage_path=storage)


def test_one_damaged_rule_does_not_drop_the_readable_ones_or_get_overwritten(tmp_path):
    import json

    storage = tmp_path / "monitor_rules.json"
    good = TaiwanMonitorRule(rule_id="r1", name="good", symbol="2330.TWSE",
                             rule_type=TaiwanRuleType.PRICE_ABOVE, threshold=1000.0)
    storage.write_text(json.dumps([good.to_dict(), {"rule_id": "broken"}]), encoding="utf-8")

    engine = TaiwanMonitorEngine(storage_path=storage)
    assert [r.rule_id for r in engine.list_rules()] == ["r1"]
    # The unreadable entry is kept in a copy beside the file before any later save replaces it.
    copies = list(tmp_path.glob("monitor_rules.json.unreadable-*"))
    assert len(copies) == 1 and "broken" in copies[0].read_text(encoding="utf-8")


def make_quote(
    symbol: str = "2330.TWSE",
    name: str = "台積電",
    last_price: float | None = 2505.0,
    prev_close: float | None = 2500.0,
    volume: int | None = 25000000,
    market_status: str = MarketStatus.OPEN.value,
    source: str = "twse:mis",
    source_type: str = "first_party_web_endpoint",
    freshness_class: str = "best_effort_near_realtime",
    is_stale: bool = False,
    status: str = RealtimeStatus.REALTIME.value,
) -> TaiwanRealtimeQuote:
    """Helper to generate realistic TaiwanRealtimeQuote fixtures."""
    now_tpe = datetime.now(TAIPEI_TZ)
    chg = (last_price - prev_close) if (last_price is not None and prev_close is not None) else None
    chg_pct = (chg / prev_close * 100.0) if (chg is not None and prev_close and prev_close > 0) else None

    meta = SourceMeta(
        source=source,
        source_url="http://mis.twse.com.tw",
        fetched_at=now_tpe.isoformat(),
        trade_date=now_tpe.date(),
        status=status,
        is_realtime=not is_stale and status == RealtimeStatus.REALTIME.value,
        is_stale=is_stale,
        source_type=source_type,
        freshness_class=freshness_class,
        is_best_effort=True,
    )
    from app.taiwan.symbol import Exchange
    ex = Exchange.TWSE if symbol.endswith(".TWSE") else Exchange.TPEX
    return TaiwanRealtimeQuote(
        symbol=symbol,
        name=name,
        exchange=ex,
        last_price=last_price,
        prev_close=prev_close,
        open=prev_close,
        high=last_price,
        low=prev_close,
        change=chg,
        change_pct=chg_pct,
        volume=volume,
        amount=100000000.0,
        quote_time=now_tpe,
        trade_date=now_tpe.date(),
        market_status=market_status,
        source_meta=meta,
    )


class TestPriceAndChangeRules:
    """Test price and percentage rule evaluations."""

    def test_price_above_triggers(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_p_above", name="台積電破2500",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        quote = make_quote(last_price=2505.0)
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None
        assert alert.trigger_value == 2505.0
        assert "已突破設定閾值 2500.00" in alert.message

    def test_price_below_triggers(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_p_below", name="元太跌破160",
            symbol="8069.TPEX", rule_type=TaiwanRuleType.PRICE_BELOW,
            threshold=160.0,
        )
        quote = make_quote(symbol="8069.TPEX", name="元太", last_price=158.0, prev_close=162.0)
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None
        assert alert.trigger_value == 158.0

    def test_first_fire_is_not_suppressed_right_after_boot(self, engine):
        """time.monotonic() 原點是開機時間: 剛開機時也必須能首次觸發。

        迴歸: 舊實現用 0.0 當「沒觸發過」的哨兵, 與 monotonic 直接相減,
        於是 uptime < cooldown_seconds (300s) 的機器上所有規則都被判 cooldown。
        """
        rule = TaiwanMonitorRule(
            rule_id="r_boot", name="剛開機",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        quote = make_quote(last_price=2505.0)
        # now_mono=5.0 模擬開機後 5 秒, 遠小於 cooldown_seconds 預設 300。
        alert, status, _ = engine.evaluate_single_rule(rule, quote, now_mono=5.0)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None

    def test_missing_last_price_does_not_trigger(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_p_missing", name="無價格",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        quote = make_quote(last_price=None)
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.SKIPPED_MISSING_FIELD
        assert alert is None

    def test_change_pct_above_triggers(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_pct_above", name="上漲超2%",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.CHANGE_PCT_ABOVE,
            threshold=2.0,
        )
        quote = make_quote(last_price=2555.0, prev_close=2500.0)  # +2.2%
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None
        assert alert.trigger_value == 2.2
        # Alert-event contract: change_pct is a ratio; trigger_value keeps the rule's percent points.
        assert alert.to_dict()["change_pct"] == 0.022

    def test_daily_drop_at_or_below_negative_threshold_triggers(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_pct_below", name="單日跌幅達3%",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.CHANGE_PCT_BELOW,
            threshold=-3.0, cooldown_seconds=0,
        )
        alert, status, _ = engine.evaluate_single_rule(rule, make_quote(last_price=2400.0, prev_close=2500.0))
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None
        assert alert.trigger_value == -4.0

    def test_state_write_failure_does_not_consume_price_crossing(self, engine, monkeypatch):
        rule = TaiwanMonitorRule(
            rule_id="r_write_fail", name="狀態寫入失敗",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        save_state = engine._save_trigger_states_locked
        def fail_save_state():
            raise OSError("disk full")

        monkeypatch.setattr(engine, "_save_trigger_states_locked", fail_save_state)

        with pytest.raises(OSError, match="disk full"):
            engine.evaluate_single_rule(rule, make_quote(last_price=2505.0), now_mono=10.0)

        key = f"{rule.rule_id}:{rule.symbol}:{rule.rule_type.value}"
        assert key not in engine._trigger_states
        assert key not in engine._last_fire_time
        monkeypatch.setattr(engine, "_save_trigger_states_locked", save_state)
        alert, status, _ = engine.evaluate_single_rule(rule, make_quote(last_price=2505.0), now_mono=11.0)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None


class TestVolumeRules:
    """Test volume in shares and volume spike multiple."""

    def test_volume_above_shares_normalization(self, engine):
        """Rule threshold must be in SHARES."""
        rule = TaiwanMonitorRule(
            rule_id="r_vol_above", name="成交量破千萬股",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.VOLUME_ABOVE,
            threshold=10000000.0,  # 10,000,000 shares
        )
        quote = make_quote(volume=12500000)
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None
        assert alert.trigger_value == 12500000.0
        assert "12,500,000 股" in alert.message

    def test_volume_spike_multiple(self, engine):
        """Volume spike: cumulative volume vs explicit reference volume."""
        rule = TaiwanMonitorRule(
            rule_id="r_vol_spike", name="量能爆發2倍",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.VOLUME_SPIKE,
            threshold=2.0,  # 2.0x multiple
            reference_volume=5000000,  # 5,000,000 baseline
        )
        quote = make_quote(volume=12000000)  # 12,000,000 / 5,000,000 = 2.4x
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None
        assert alert.trigger_value == 2.4


def test_projected_volume_ratio_scales_volume_to_full_session(engine, monkeypatch):
    rule = TaiwanMonitorRule(
        rule_id="r_proj", name="預估量 2 倍昨量",
        symbol="2330.TWSE", rule_type=TaiwanRuleType.PROJECTED_VOLUME_RATIO, threshold=2.0,
    )
    engine.validate_rule(rule)
    with pytest.raises(ValueError):
        engine.validate_rule(TaiwanMonitorRule(
            rule_id="r_bad", name="x", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.PROJECTED_VOLUME_RATIO, threshold=25.0))
    monkeypatch.setattr(engine, "_previous_session_volumes", lambda *_: {"2330.TWSE": 10_000_000.0})
    quote = make_quote(volume=6_000_000)

    # 10:30 is 90 of 270 minutes: 6M -> 18M projected = 1.8x yesterday.
    quote.quote_time = datetime(2026, 11, 13, 10, 30, tzinfo=TAIPEI_TZ)
    assert engine.evaluate_single_rule(rule, quote)[1] == EvaluationStatus.NOT_TRIGGERED

    # 09:54 is 54 minutes (x5): 3.996M -> 1.998x must not round up to the 2x threshold.
    quote.quote_time = datetime(2026, 11, 13, 9, 54, tzinfo=TAIPEI_TZ)
    quote.volume = 3_996_000
    assert engine.evaluate_single_rule(rule, quote)[1] == EvaluationStatus.NOT_TRIGGERED

    # 6M -> 30M = 3.0x.
    quote.volume = 6_000_000
    alert, status, _ = engine.evaluate_single_rule(rule, quote)
    assert status == EvaluationStatus.TRIGGERED
    assert alert.trigger_value == 3.0 and "3.0 倍" in alert.message

    # The first 15 minutes are not projected.
    quote.quote_time = datetime(2026, 11, 13, 9, 10, tzinfo=TAIPEI_TZ)
    assert engine.evaluate_single_rule(rule, quote)[1] == EvaluationStatus.NOT_APPLICABLE

    # No stored previous-session volume fails closed instead of guessing.
    monkeypatch.setattr(engine, "_previous_session_volumes", lambda *_: {"2330.TWSE": None})
    quote.quote_time = datetime(2026, 11, 13, 11, 0, tzinfo=TAIPEI_TZ)
    assert engine.evaluate_single_rule(rule, quote)[1] == EvaluationStatus.SKIPPED_MISSING_FIELD


def test_previous_session_volume_is_read_outside_locks_and_misses_are_not_reread(engine, monkeypatch):
    import polars as pl

    from app.taiwan.daily_store import TaiwanDailyStore

    reads: list[list[str]] = []

    def fake_read_range(_self, symbols, start, end):
        assert not engine._rules_lock._is_owned() and not engine._state_lock._is_owned()
        reads.append(sorted(symbols))
        return pl.DataFrame({"symbol": ["2330.TWSE"], "volume": [10_000_000.0]})

    clock = [1000.0]
    monkeypatch.setattr(TaiwanDailyStore, "read_range", fake_read_range)
    monkeypatch.setattr(engine, "_latest_session_iso", lambda _now: "2000-01-03")
    monkeypatch.setattr("app.taiwan.realtime.monitor_engine.time.monotonic", lambda: clock[0])
    for rule_id, symbol in (("r_a", "2330.TWSE"), ("r_b", "8069.TPEX")):
        engine.add_rule(TaiwanMonitorRule(rule_id=rule_id, name=rule_id, symbol=symbol,
                                          rule_type=TaiwanRuleType.PROJECTED_VOLUME_RATIO, threshold=2.0))

    engine.evaluate_all(force_quotes={}, now_mono=clock[0])
    engine.evaluate_all(force_quotes={}, now_mono=clock[0])
    assert reads == [["2330.TWSE", "8069.TPEX"]]  # one batched read; 8069's miss is cached

    clock[0] += 301.0
    engine.evaluate_all(force_quotes={}, now_mono=clock[0])
    assert reads[-1] == ["8069.TPEX"]  # only the miss is retried after the window


class TestDataQualityAndMarketStatusGates:
    """Verify strict rejection when data quality or market session is compromised."""

    def test_stale_data_rejected(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_stale", name="過期行情攔截",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        quote = make_quote(last_price=2505.0, is_stale=True)
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.SKIPPED_STALE_DATA
        assert alert is None

    def test_daily_fallback_rejected(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_daily_fb", name="日線降級攔截",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        quote = make_quote(
            last_price=2505.0,
            status=RealtimeStatus.DAILY_FALLBACK.value,
            source="daily_kline",
            source_type="local_store",
        )
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.SKIPPED_DAILY_FALLBACK
        assert alert is None

    def test_delayed_yahoo_source_rejected(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_delayed", name="延遲行情攔截",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        quote = make_quote(
            last_price=2505.0,
            source="yahoo:chart",
            source_type="third_party_aggregator",
            freshness_class="delayed_15m",
        )
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.SKIPPED_DELAYED_SOURCE
        assert alert is None

    def test_unverified_market_status_rejected(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_unverified", name="未確認開盤攔截",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        quote = make_quote(
            last_price=2505.0,
            market_status=MarketStatus.SCHEDULED_OPEN_UNVERIFIED.value,
        )
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.SKIPPED_MARKET_UNVERIFIED
        assert alert is None

    def test_closed_market_status_rejected(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_closed", name="閉市攔截",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0,
        )
        quote = make_quote(
            last_price=2505.0,
            market_status=MarketStatus.CLOSED.value,
        )
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.SKIPPED_MARKET_CLOSED
        assert alert is None


class TestTaiwanPriceLimitRules:
    """Verify official price limit bounds: 0050 (+10%), 00631L (+20%), 00632R (+10%), 00646 (NO_LIMIT)."""

    def test_0050_near_upper_limit(self, engine):
        """0050 ref 200.0 -> Limit Up = 220.0 (+10%). Current 218.5 -> Dist = 0.68% <= 1.0%."""
        rule = TaiwanMonitorRule(
            rule_id="r_0050_limit", name="0050接近漲停",
            symbol="0050.TWSE", rule_type=TaiwanRuleType.NEAR_UPPER_LIMIT,
            threshold=1.0,  # <= 1.0%
        )
        quote = make_quote(symbol="0050.TWSE", name="元大台灣50", last_price=218.5, prev_close=200.0)
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None
        assert alert.trigger_value <= 1.0
        assert "距漲停價僅" in alert.message

    def test_00631l_leveraged_domestic_near_upper_limit(self, engine):
        """00631L (2X Domestic) ref 100.0 -> Limit Up = 120.0 (+20%). Current 119.0 -> Dist = 0.83% <= 1.0%."""
        rule = TaiwanMonitorRule(
            rule_id="r_00631l_limit", name="正2接近漲停",
            symbol="00631L.TWSE", rule_type=TaiwanRuleType.NEAR_UPPER_LIMIT,
            threshold=1.0,
        )
        quote = make_quote(symbol="00631L.TWSE", name="元大台灣50正2", last_price=119.0, prev_close=100.0)
        alert, status, _ = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.TRIGGERED
        assert alert is not None
        assert alert.trigger_value == 0.83

    def test_00646_foreign_etf_near_limit_not_applicable(self, engine):
        """00646 has NO_LIMIT; evaluation must return NOT_APPLICABLE, never falsely alert."""
        rule = TaiwanMonitorRule(
            rule_id="r_00646_limit", name="00646無漲跌幅限制",
            symbol="00646.TWSE", rule_type=TaiwanRuleType.NEAR_UPPER_LIMIT,
            threshold=1.0,
        )
        quote = make_quote(symbol="00646.TWSE", name="元大S&P500", last_price=60.0, prev_close=50.0)
        alert, status, reason = engine.evaluate_single_rule(rule, quote)
        assert status == EvaluationStatus.NOT_APPLICABLE
        assert alert is None
        assert "NO_LIMIT" in reason


class TestDeduplicationCooldownAndHysteresis:
    """Test state transitions: edge-triggered dedup, cooldown, and hysteresis re-arming."""

    def test_edge_triggered_dedup_and_rearm(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_dedup", name="去重測試",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0, cooldown_seconds=0,
        )
        # 1. First trigger: false -> true -> Alert emitted
        q1 = make_quote(last_price=2505.0)
        alert1, status1, _ = engine.evaluate_single_rule(rule, q1)
        assert status1 == EvaluationStatus.TRIGGERED
        assert alert1 is not None

        # 2. Still above threshold: true -> true -> Deduplicated
        q2 = make_quote(last_price=2508.0)
        alert2, status2, _ = engine.evaluate_single_rule(rule, q2)
        assert status2 == EvaluationStatus.DEDUP_SUPPRESSED
        assert alert2 is None

        # 3. Price drops below threshold: true -> false -> Re-arms
        q3 = make_quote(last_price=2490.0)
        alert3, status3, _ = engine.evaluate_single_rule(rule, q3)
        assert status3 == EvaluationStatus.NOT_TRIGGERED
        assert alert3 is None

        # 4. Price rises above threshold again: false -> true -> Emits alert again
        q4 = make_quote(last_price=2502.0)
        alert4, status4, _ = engine.evaluate_single_rule(rule, q4)
        assert status4 == EvaluationStatus.TRIGGERED
        assert alert4 is not None

    def test_edge_state_survives_engine_restart(self, tmp_path, engine, mock_sec_master, monkeypatch):
        storage = tmp_path / "restart_rules.json"
        rule = TaiwanMonitorRule(
            rule_id="r_persist", name="重啟去重",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0, cooldown_seconds=0,
        )
        first = TaiwanMonitorEngine(storage_path=storage)
        first.add_rule(rule)
        alert, status, _ = first.evaluate_single_rule(rule, make_quote(last_price=2505.0))
        assert status == EvaluationStatus.TRIGGERED and alert is not None

        restarted = TaiwanMonitorEngine(storage_path=storage)
        duplicate, status, _ = restarted.evaluate_single_rule(rule, make_quote(last_price=2508.0))
        assert status == EvaluationStatus.DEDUP_SUPPRESSED
        assert duplicate is None
        restarted.evaluate_single_rule(rule, make_quote(last_price=2490.0))
        reentered, status, _ = restarted.evaluate_single_rule(rule, make_quote(last_price=2502.0))
        assert status == EvaluationStatus.TRIGGERED
        assert reentered is not None

    @pytest.mark.parametrize(
        ("rule_type", "threshold"),
        [
            (TaiwanRuleType.PRICE_ABOVE, 2500.0),
            (TaiwanRuleType.CHANGE_PCT_ABOVE, 0.1),
            (TaiwanRuleType.VOLUME_ABOVE, 20_000_000),
        ],
    )
    def test_evaluate_all_retries_crossing_when_alert_persistence_fails(
        self, engine, rule_type, threshold,
    ):
        rule = TaiwanMonitorRule(
            rule_id=f"persist_{rule_type.value}", name="持久化失敗重試",
            symbol="2330.TWSE", rule_type=rule_type, threshold=threshold,
            cooldown_seconds=0,
        )
        engine.add_rule(rule)
        quotes = {rule.symbol: make_quote(last_price=2505.0, prev_close=2500.0, volume=30_000_000)}

        def fail_persist(_alerts):
            raise OSError("alerts log is unavailable")

        with pytest.raises(OSError, match="alerts log is unavailable"):
            engine.evaluate_all(force_quotes=quotes, persist_events=fail_persist)

        alerts = engine.evaluate_all(force_quotes=quotes)
        assert len(alerts) == 1
        assert alerts[0].rule_id == rule.rule_id

    def test_evaluate_all_keeps_edge_when_durable_alert_state_save_fails(
        self, engine, monkeypatch,
    ):
        rule = TaiwanMonitorRule(
            rule_id="durable_state_retry", name="已寫入磁碟狀態重試",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0, cooldown_seconds=0,
        )
        engine.add_rule(rule)
        quotes = {rule.symbol: make_quote(last_price=2505.0)}
        durable_alerts = []
        save_states = engine._save_trigger_states_locked

        def fail_state_save():
            raise OSError("state file is unavailable")

        monkeypatch.setattr(engine, "_save_trigger_states_locked", fail_state_save)
        alerts = engine.evaluate_all(
            force_quotes=quotes, persist_events=durable_alerts.extend,
        )
        assert len(alerts) == 1
        assert len(durable_alerts) == 1

        assert engine.evaluate_all(
            force_quotes=quotes, persist_events=durable_alerts.extend,
        ) == []
        assert len(durable_alerts) == 1

        monkeypatch.setattr(engine, "_save_trigger_states_locked", save_states)
        assert engine.evaluate_all(force_quotes=quotes) == []
        restarted = TaiwanMonitorEngine(storage_path=engine.storage_path)
        assert restarted.evaluate_all(force_quotes=quotes) == []


class TestQuantTop10Alerts:
    def test_entry_exit_crossing_unavailable_and_persistence(self, tmp_path, mock_sec_master, monkeypatch):
        monkeypatch.setattr("app.taiwan.realtime.monitor_engine.get_security_master", lambda: mock_sec_master)
        storage = tmp_path / "quant_rules.json"
        engine = TaiwanMonitorEngine(storage_path=storage)
        entry = TaiwanMonitorRule(
            rule_id="q_entry", name="進入前十", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_ENTER, threshold=0,
            severity=TaiwanAlertSeverity.CRITICAL,
        )
        leaving = TaiwanMonitorRule(
            rule_id="q_exit", name="離開前十", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_EXIT, threshold=0,
        )
        engine.add_rule(entry)
        engine.add_rule(leaving)
        top10 = [{"symbol": "2330.TWSE", "rank": 3, "score": 0.82}]

        assert engine.evaluate_quant_top10(top10, "2026-09-25", available=False) == []
        entered = engine.evaluate_quant_top10(top10, "2026-09-25")
        assert [event["type"] for event in entered] == ["quant_top10_enter"]
        assert entered[0]["quant_rank"] == 3
        assert entered[0]["severity"] == "critical"
        assert engine.evaluate_quant_top10(top10, "2026-09-25") == []

        restarted = TaiwanMonitorEngine(storage_path=storage)
        assert restarted.evaluate_quant_top10(top10, "2026-09-25") == []
        left = restarted.evaluate_quant_top10([], "2026-09-26")
        assert [event["type"] for event in left] == ["quant_top10_exit"]
        assert restarted.evaluate_quant_top10([], "2026-09-26") == []

        # Another ranking method re-baselines exits instead of reporting every former pick.
        restarted.evaluate_quant_top10(top10, "2026-09-27", model_key="momentum")
        assert restarted.evaluate_quant_top10([], "2026-09-28", model_key="revenue") == []
        restarted.evaluate_quant_top10(top10, "2026-09-29", model_key="revenue")
        left = restarted.evaluate_quant_top10([], "2026-09-30", model_key="revenue")
        assert [event["type"] for event in left] == ["quant_top10_exit"]
        reentered = restarted.evaluate_quant_top10(top10, "2026-09-27")
        assert [event["type"] for event in reentered] == ["quant_top10_enter"]

    def test_entry_retries_when_durable_alert_persistence_fails(self, tmp_path, mock_sec_master, monkeypatch):
        monkeypatch.setattr("app.taiwan.realtime.monitor_engine.get_security_master", lambda: mock_sec_master)
        engine = TaiwanMonitorEngine(storage_path=tmp_path / "quant_rules.json")
        engine.add_rule(TaiwanMonitorRule(
            rule_id="q_retry", name="重試進入提醒", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_ENTER, threshold=0,
        ))
        top10 = [{"symbol": "2330.TWSE", "rank": 3, "score": 0.82}]

        def fail_persist(_events):
            raise OSError("alerts log is unavailable")

        with pytest.raises(OSError, match="alerts log is unavailable"):
            engine.evaluate_quant_top10(top10, "2026-09-25", persist_events=fail_persist)

        assert engine.evaluate_quant_top10(top10, "2026-09-25")[0]["type"] == "quant_top10_enter"

    def test_entry_keeps_edge_when_durable_alert_state_save_fails(
        self, tmp_path, mock_sec_master, monkeypatch,
    ):
        monkeypatch.setattr("app.taiwan.realtime.monitor_engine.get_security_master", lambda: mock_sec_master)
        engine = TaiwanMonitorEngine(storage_path=tmp_path / "quant-state-retry.json")
        engine.add_rule(TaiwanMonitorRule(
            rule_id="q_state_retry", name="狀態重試進入提醒", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_ENTER, threshold=0,
        ))
        top10 = [{"symbol": "2330.TWSE", "rank": 3, "score": 0.82}]
        durable_events = []
        save_states = engine._save_trigger_states_locked

        def fail_state_save():
            raise OSError("state file is unavailable")

        monkeypatch.setattr(engine, "_save_trigger_states_locked", fail_state_save)
        events = engine.evaluate_quant_top10(
            top10, "2026-09-25", persist_events=durable_events.extend,
        )
        assert [event["type"] for event in events] == ["quant_top10_enter"]
        assert len(durable_events) == 1
        assert engine.evaluate_quant_top10(
            top10, "2026-09-25", persist_events=durable_events.extend,
        ) == []
        assert len(durable_events) == 1

        monkeypatch.setattr(engine, "_save_trigger_states_locked", save_states)
        assert engine.evaluate_quant_top10(top10, "2026-09-25") == []
        restarted = TaiwanMonitorEngine(storage_path=engine.storage_path)
        assert restarted.evaluate_quant_top10(top10, "2026-09-25") == []

    def test_durable_quant_alert_is_idempotent_after_immediate_restart(
        self, tmp_path, mock_sec_master, monkeypatch,
    ):
        monkeypatch.setattr("app.taiwan.realtime.monitor_engine.get_security_master", lambda: mock_sec_master)
        state_path = tmp_path / "quant-idempotent.json"
        rule = TaiwanMonitorRule(
            rule_id="quant_idempotent", name="Quant restart dedup", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_ENTER, threshold=0,
        )
        first_engine = TaiwanMonitorEngine(storage_path=state_path)
        first_engine.add_rule(rule)
        durable: dict[str, dict] = {}

        def persist_once(events):
            added = []
            for event in events:
                if event["alert_id"] not in durable:
                    durable[event["alert_id"]] = event
                    added.append(event["alert_id"])
            return added

        def fail_state_save():
            raise OSError("state file is unavailable")

        monkeypatch.setattr(first_engine, "_save_trigger_states_locked", fail_state_save)
        top10 = [{"symbol": "2330.TWSE", "rank": 2, "score": 0.9}]
        first_events = first_engine.evaluate_quant_top10(
            top10, "2026-09-25", persist_events=persist_once,
        )
        assert len(first_events) == 1
        assert len(durable) == 1

        restarted = TaiwanMonitorEngine(storage_path=state_path)
        assert restarted.evaluate_quant_top10(
            top10, "2026-09-25", persist_events=persist_once,
        ) == []
        assert len(durable) == 1

    def test_quant_rules_reject_supported_etf(self, engine):
        with pytest.raises(ValueError, match="require a stock symbol"):
            engine.add_rule(TaiwanMonitorRule(
                rule_id="etf_quant", name="ETF Quant 提醒", symbol="0050.TWSE",
                rule_type=TaiwanRuleType.QUANT_TOP10_ENTER, threshold=0,
            ))

    def test_exit_rule_baseline_uses_existing_top10_snapshot_without_alert(
        self, engine, monkeypatch,
    ):
        rule = TaiwanMonitorRule(
            rule_id="exit_baseline", name="Quant 離開提醒", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_EXIT, threshold=0,
        )
        engine.add_rule(rule)
        assert engine.seed_quant_exit_rule(
            rule,
            [{"symbol": "2330.TWSE", "rank": 4, "score": 0.9}],
        )
        monkeypatch.setattr(engine, "_save_trigger_states_locked", lambda: None)
        exit_events = engine.evaluate_quant_top10([], "2026-09-26")
        assert [event["type"] for event in exit_events] == ["quant_top10_exit"]
        assert engine.evaluate_quant_top10([], "2026-09-26") == []

    def test_listed_name_ranked_below_ten_has_not_left_the_list(self, engine, monkeypatch):
        """2026-11-27: rank 9 had no positive trend, so the list reached rank 11."""
        monkeypatch.setattr(engine, "_save_trigger_states_locked", lambda: None)
        rule = TaiwanMonitorRule(
            rule_id="quant_exit_rank11", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_EXIT, name="離開 Top 10", threshold=0,
        )
        engine.add_rule(rule)
        listed = [{"symbol": "2330.TWSE", "rank": 11, "score": 0.9}]
        engine.seed_quant_exit_rule(rule, listed)
        assert engine.evaluate_quant_top10(listed, "2026-11-27") == []
        assert len(engine.evaluate_quant_top10([], "2026-11-30")) == 1

    def test_reenabled_exit_rule_rebaselines_without_stale_exit(self, engine, monkeypatch):
        rule = TaiwanMonitorRule(
            rule_id="exit_reenabled", name="重新啟用 Quant 離開提醒", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_EXIT, threshold=0,
        )
        engine.add_rule(rule)
        monkeypatch.setattr(engine, "_save_trigger_states_locked", lambda: None)
        assert engine.seed_quant_exit_rule(
            rule, [{"symbol": "2330.TWSE", "rank": 2}],
        )
        assert engine.seed_quant_exit_rule(rule, [], force=True)
        assert engine.evaluate_quant_top10([], "2026-09-26") == []

    def test_exit_baseline_write_failure_is_reported_and_rolled_back(self, engine, monkeypatch):
        rule = TaiwanMonitorRule(
            rule_id="exit_baseline_write_failure", name="Quant 離開基準失敗",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.QUANT_TOP10_EXIT,
            threshold=0,
        )
        engine.add_rule(rule)

        def fail_save():
            raise OSError("state file is unavailable")

        monkeypatch.setattr(engine, "_save_trigger_states_locked", fail_save)
        with pytest.raises(OSError, match="baseline could not be persisted"):
            engine.seed_quant_exit_rule(
                rule, [{"symbol": "2330.TWSE", "rank": 1}],
            )
        assert f"quant:{rule.rule_id}:{rule.symbol}" not in engine._trigger_states

    def test_cooldown_suppression(self, engine):
        rule = TaiwanMonitorRule(
            rule_id="r_cool", name="冷卻測試",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0, cooldown_seconds=300,
        )
        t0 = 1000.0
        # 1. Trigger at t0
        q1 = make_quote(last_price=2505.0)
        _alert1, status1, _ = engine.evaluate_single_rule(rule, q1, now_mono=t0)
        assert status1 == EvaluationStatus.TRIGGERED

        # 2. Drop price at t0 + 10s (re-arms state)
        q2 = make_quote(last_price=2490.0)
        engine.evaluate_single_rule(rule, q2, now_mono=t0 + 10.0)

        # 3. Rise price at t0 + 20s (still within 300s cooldown) -> Suppressed by cooldown
        q3 = make_quote(last_price=2505.0)
        alert3, status3, _ = engine.evaluate_single_rule(rule, q3, now_mono=t0 + 20.0)
        assert status3 == EvaluationStatus.COOLDOWN_ACTIVE
        assert alert3 is None

        # 4. Rise price at t0 + 305s -> Outside cooldown -> Emits alert!
        alert4, status4, _ = engine.evaluate_single_rule(rule, q3, now_mono=t0 + 305.0)
        assert status4 == EvaluationStatus.TRIGGERED
        assert alert4 is not None

    def test_hysteresis_prevents_chatter(self, engine):
        """Threshold 2500, Hysteresis 5 -> Must drop below 2495 to re-arm."""
        rule = TaiwanMonitorRule(
            rule_id="r_hys", name="遲滯防抖測試",
            symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE,
            threshold=2500.0, hysteresis=5.0, cooldown_seconds=0,
        )
        # 1. Trigger at 2501
        q1 = make_quote(last_price=2501.0)
        _alert1, status1, _ = engine.evaluate_single_rule(rule, q1)
        assert status1 == EvaluationStatus.TRIGGERED

        # 2. Fluctuate to 2498.0 (below 2500, but NOT below 2495.0 -> Still armed!)
        q2 = make_quote(last_price=2498.0)
        engine.evaluate_single_rule(rule, q2)

        # 3. Rise back to 2502.0 -> Suppressed because it never re-armed!
        q3 = make_quote(last_price=2502.0)
        alert3, status3, _ = engine.evaluate_single_rule(rule, q3)
        assert status3 == EvaluationStatus.DEDUP_SUPPRESSED
        assert alert3 is None

        # 4. Drop decisively to 2490.0 (< 2495.0 -> Re-armed!)
        q4 = make_quote(last_price=2490.0)
        engine.evaluate_single_rule(rule, q4)

        # 5. Rise back to 2502.0 -> Triggers!
        alert5, status5, _ = engine.evaluate_single_rule(rule, q3)
        assert status5 == EvaluationStatus.TRIGGERED
        assert alert5 is not None


class TestBatchSymbolGrouping:
    """Verify multiple rules for the same and different symbols are evaluated in 1 batch."""

    def test_single_batch_evaluation(self, engine):
        class MockRealtimeService:
            def __init__(self):
                self.calls = []

            def get_quotes(self, symbols, force_refresh=False):
                self.calls.append(list(symbols))
                return {
                    s: make_quote(symbol=s, last_price=2600.0 if "2330" in s else 170.0)
                    for s in symbols
                }

        mock_svc = MockRealtimeService()
        engine.realtime_service = mock_svc

        # 3 rules on 2330.TWSE, 2 rules on 8069.TPEX (5 rules total, 2 unique symbols)
        engine.add_rule(TaiwanMonitorRule(rule_id="r1", name="R1", symbol="2330.TWSE", rule_type=TaiwanRuleType.PRICE_ABOVE, threshold=2500))
        engine.add_rule(TaiwanMonitorRule(rule_id="r2", name="R2", symbol="2330.TWSE", rule_type=TaiwanRuleType.CHANGE_PCT_ABOVE, threshold=1.0))
        engine.add_rule(TaiwanMonitorRule(rule_id="r3", name="R3", symbol="2330.TWSE", rule_type=TaiwanRuleType.VOLUME_ABOVE, threshold=1000000))
        engine.add_rule(TaiwanMonitorRule(rule_id="r4", name="R4", symbol="8069.TPEX", rule_type=TaiwanRuleType.PRICE_ABOVE, threshold=160))
        engine.add_rule(TaiwanMonitorRule(rule_id="r5", name="R5", symbol="8069.TPEX", rule_type=TaiwanRuleType.VOLUME_ABOVE, threshold=1000000))

        alerts = engine.evaluate_all()
        # Exactly 1 call to get_quotes!
        assert len(mock_svc.calls) == 1
        # Exactly 2 symbols requested
        assert sorted(mock_svc.calls[0]) == ["2330.TWSE", "8069.TPEX"]
        assert len(alerts) == 5

    def test_quant_only_rules_do_not_fetch_realtime_quotes(self, engine):
        class MockRealtimeService:
            calls = 0

            def get_quotes(self, symbols, force_refresh=False):
                self.calls += 1
                raise AssertionError("Quant rules must not fetch intraday quotes")

        service = MockRealtimeService()
        engine.realtime_service = service
        engine.add_rule(TaiwanMonitorRule(
            rule_id="quant_only", name="Quant 進入提醒", symbol="2330.TWSE",
            rule_type=TaiwanRuleType.QUANT_TOP10_ENTER, threshold=0,
        ))
        assert engine.evaluate_all() == []
        assert service.calls == 0
