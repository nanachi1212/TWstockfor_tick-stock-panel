"""Current live contracts. No historical admission, OOS labels or import API."""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, ClassVar

from app.taiwan.quant import revenue_momentum, trend_quality
from app.taiwan.quant.panel import FACTOR_VERSION
from app.taiwan.realtime.calendar import TAIPEI_TZ, TradingDayEvidence

LIVE_TIER = "current_live_verified"
LIVE_CONTRACT = "current_live_verified_v1"
FEATURES = ("momentum_5d", "momentum_20d", "momentum_60d")
HORIZONS = (1, 5, 20)
HISTORICAL_BLOCKER = "authoritative_historical_ordinary_stock_subtype_unavailable"
EvidenceReader = Callable[[date, str], TradingDayEvidence]


def _canonical(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            raise ValueError("naive timestamp")
        return value.astimezone(UTC).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            raise ValueError("snapshot keys must be strings")
        return {k: _canonical(v) for k, v in sorted(value.items())}
    if isinstance(value, (tuple, list)):
        # Collections in this schema are sets of records; explicit rank/session
        # fields carry order. JSON object order and DataFrame order are not identity.
        rows = [_canonical(v) for v in value]
        return sorted(rows, key=lambda v: json.dumps(v, sort_keys=True, ensure_ascii=False))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite snapshot value")
        return int(value) if value.is_integer() else value
    if value is None or isinstance(value, (str, int, bool)):
        return value
    raise TypeError(f"unsupported snapshot type: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    return json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def canonical_hash(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def signal_reason_metadata(signal: dict[str, Any], model: LiveModel) -> dict[str, Any]:
    """Build stable, non-AI reasons from the frozen signal values."""
    percentiles = signal.get("feature_percentiles") or {}
    codes: list[str] = []
    labels: list[str] = []
    for feature in model.features:
        value = percentiles.get(feature)
        if (isinstance(value, (int, float)) and not isinstance(value, bool)
                and math.isfinite(value) and value >= model.min_rank):
            codes.append(f"{feature}_percentile_ge_{model.min_rank:g}")
            labels.append(model.feature_labels[feature])
    trend = signal.get(model.trend_feature)
    if trend is not None and trend > 0:
        codes.append(f"{model.trend_feature}_positive")
    rank = signal.get("rank")
    if isinstance(rank, int) and rank <= model.top_n:
        codes.append("ranked_top_10")
        labels.append("進入既有 Top 10")
    if not labels:
        labels.append("符合既有 Live Quant 選取條件")
    return {"reason_codes": codes, "reason_summary": "、".join(labels) + "。"}


def latest_completed_session(now: datetime, evidence: EvidenceReader) -> date:
    """Publication cutoff matches daily_update (16:00 Taipei).

    Unknown weekdays stop resolution; never walk over an unproven closure to
    turn stale data into a live session. Both exchanges must agree.
    """
    if now.utcoffset() is None:
        raise ValueError("live clock must be timezone-aware")
    local = now.astimezone(TAIPEI_TZ)
    day = local.date()
    if local.hour < 16:
        day -= timedelta(days=1)
    for _ in range(31):
        statuses = {evidence(day, exchange).status for exchange in ("TWSE", "TPEX")}
        if statuses == {"trading"}:
            return day
        if statuses != {"non_trading"}:
            raise ValueError(f"session_evidence_unresolved:{day}")
        day -= timedelta(days=1)
    raise ValueError("latest_session_unavailable")


@dataclass(frozen=True)
class LiveModel:
    """Momentum v1. Its stored definition is frozen: never add a dataclass field here."""

    features: ClassVar[tuple[str, ...]] = FEATURES
    feature_labels: ClassVar[dict[str, str]] = {
        "momentum_5d": "5D 動能排名前段",
        "momentum_20d": "20D 動能排名前段",
        "momentum_60d": "60D 動能排名前段",
    }
    #: A selected symbol must have a positive value here, whatever its rank.
    trend_feature: ClassVar[str] = "momentum_20d"
    #: Calendar days of raw history that cover ``min_warmup_sessions``.
    history_days: ClassVar[int] = 200
    #: False breaks equal factor values by symbol, as v1 always did; True shares their rank.
    share_tied_ranks: ClassVar[bool] = False

    model_id: str = "tw-eod-momentum"
    version: str = "v1"
    factor_version: str = FACTOR_VERSION
    feature_schema_version: str = "live-features-v1"
    policy_version: str = "live-momentum-policy-v1"
    min_warmup_sessions: int = 61
    min_adv20_twd: float = 10_000_000.0
    top_n: int = 10
    min_rank: float = 0.7

    def __post_init__(self) -> None:
        if not all((self.model_id, self.version, self.factor_version,
                    self.feature_schema_version, self.policy_version)):
            raise ValueError("all live versions are required")
        if (not isinstance(self.top_n, int) or isinstance(self.top_n, bool)
                or not 0 <= self.top_n <= 10 or not 0 <= self.min_rank <= 1):
            raise ValueError("invalid live selection bounds")
        if self.min_warmup_sessions < 61 or self.min_adv20_twd <= 0:
            raise ValueError("live requires warmed price features and positive liquidity floor")

    @property
    def key(self) -> str:
        return canonical_hash({"model_id": self.model_id, "version": self.version})

    def describe(self) -> dict[str, Any]:
        return {**asdict(self), "model_key": self.key, "universe_contract": LIVE_CONTRACT,
                "features": list(self.features), "weight_policy": "equal_weight_fixed_not_fitted",
                "usage_scope": "experimental_live", "validation_state": "unvalidated",
                "historical_primary_oos": {"status": "blocked", "reason": HISTORICAL_BLOCKER}}


@dataclass(frozen=True)
class TrendQualityModel(LiveModel):
    """Near a one-year high, rising steadily, with small daily swings; equal weights.

    Definition and evidence: docs/archive/live-trend-quality-preregistration.md.
    """

    features: ClassVar[tuple[str, ...]] = trend_quality.FEATURES
    feature_labels: ClassVar[dict[str, str]] = {
        "high_proximity_240d": "股價接近一年高點",
        "risk_adjusted_momentum_120d": "半年漲勢穩定",
        "low_volatility_60d": "近 60 日波動小",
    }
    trend_feature: ClassVar[str] = "risk_adjusted_momentum_120d"
    history_days: ClassVar[int] = 400
    #: Part of the recorded definition: a held symbol leaves only below this rank share.
    hold_top_share: ClassVar[float] = 0.1
    share_tied_ranks: ClassVar[bool] = True

    model_id: str = "tw-eod-trend-quality"
    version: str = "v1"
    factor_version: str = trend_quality.FACTOR_VERSION
    feature_schema_version: str = "live-features-trend-quality-v1"
    policy_version: str = "live-trend-quality-policy-v1"
    min_warmup_sessions: int = trend_quality.WARMUP_SESSIONS
    #: Below this daily std the price is pinned (e.g. a pending tender offer).
    min_volatility_60d: float = 0.004

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.min_warmup_sessions < trend_quality.WARMUP_SESSIONS or self.min_volatility_60d < 0:
            raise ValueError("trend quality requires a full-year window")

    def describe(self) -> dict[str, Any]:
        return {**super().describe(), "hold_top_share": self.hold_top_share, "tied_ranks": "average"}


@dataclass(frozen=True)
class TrendRevenueModel(TrendQualityModel):
    """Trend quality plus revenue near a one-year high and growing faster; five equal weights."""

    features: ClassVar[tuple[str, ...]] = (*trend_quality.FEATURES, *revenue_momentum.FEATURES)
    feature_labels: ClassVar[dict[str, str]] = {
        **TrendQualityModel.feature_labels,
        "revenue_high_12m": "月營收接近一年新高",
        "revenue_acceleration": "營收成長加速",
    }

    model_id: str = "tw-eod-trend-revenue"
    factor_version: str = f"{trend_quality.FACTOR_VERSION}+{revenue_momentum.FACTOR_VERSION}"
    feature_schema_version: str = "live-features-trend-revenue-v1"
    policy_version: str = "live-trend-revenue-policy-v1"


#: The model behind the daily list, scores, alerts and brief.
PRIMARY_LIVE_MODEL: LiveModel = LiveModel()
#: Frozen every session next to the primary, for comparison only. The one-shot evaluation did not
#: meet the preregistered rule for replacing the primary: docs/archive/live-trend-quality-preregistration.md.
SHADOW_LIVE_MODELS: tuple[LiveModel, ...] = (TrendRevenueModel(),)
LIVE_HISTORY_DAYS = max(model.history_days for model in (PRIMARY_LIVE_MODEL, *SHADOW_LIVE_MODELS))


@dataclass(frozen=True)
class LiveSignalBatch:
    model: LiveModel
    session: date
    snapshot: dict[str, Any]
