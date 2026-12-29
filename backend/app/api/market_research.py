"""Thin routes for current Taiwan market research."""
from datetime import date
from typing import Annotated, Literal, cast

from fastapi import APIRouter, HTTPException, Query

from app.taiwan.group_ranking import TaiwanGroupRankingService
from app.taiwan.industry_intelligence import (
    IndustryRotationSnapshot,
    TaiwanIndustryIntelligenceService,
)
from app.taiwan.institutional_statistics import (
    InstitutionalFlowSeries,
    InstitutionalStatisticsSnapshot,
    InstitutionalWindow,
    TaiwanInstitutionalStatisticsService,
)
from app.taiwan.market_heatmap import TaiwanMarketHeatmapService
from app.taiwan.pattern_scan import TaiwanPatternScanService
from app.taiwan.vcp.service import TaiwanVcpScanService

router = APIRouter()


@router.get("/institutional-statistics", response_model=InstitutionalStatisticsSnapshot)
def institutional_statistics(
    target_date: Annotated[date | None, Query(alias="date")] = None, window: int = 5,
    page: Annotated[int | None, Query(ge=1)] = None,
    investor: Literal["foreign", "investment_trust", "dealer"] = "foreign",
    exchange: Literal["ALL", "TWSE", "TPEX"] = "ALL",
    q: Annotated[str, Query(max_length=50)] = "",
) -> InstitutionalStatisticsSnapshot:
    """Every security, or with ``page`` one sorted and filtered page (the full list is ~10 MB)."""
    if window not in (5, 10, 20, 45, 60):
        raise HTTPException(status_code=422, detail="window must be one of 5, 10, 20, 45, 60")
    service, days = TaiwanInstitutionalStatisticsService(), cast(InstitutionalWindow, window)
    if page is None:
        return service.get_snapshot(target_date, days)
    return service.get_page(target_date, days, page=page, investor=investor, exchange=exchange, query=q)


@router.get("/institutional-flow-series", response_model=InstitutionalFlowSeries)
def institutional_flow_series(target_date: Annotated[date | None, Query(alias="date")] = None) -> InstitutionalFlowSeries:
    return TaiwanInstitutionalStatisticsService().get_market_flow_series(target_date)


@router.get("/industry-rotation", response_model=IndustryRotationSnapshot)
def industry_rotation(target_date: Annotated[date | None, Query(alias="date")] = None) -> IndustryRotationSnapshot:
    return TaiwanIndustryIntelligenceService().get_rotation(target_date)


@router.get("/market-heatmap")
def market_heatmap(target_date: Annotated[date | None, Query(alias="date")] = None) -> dict:
    return TaiwanMarketHeatmapService().snapshot(target_date)


@router.get("/group-ranking")
def group_ranking(target_date: Annotated[date | None, Query(alias="date")] = None) -> dict:
    return TaiwanGroupRankingService().snapshot(target_date)


@router.get("/pattern-scan")
def pattern_scan(target_date: Annotated[date | None, Query(alias="date")] = None) -> dict:
    return TaiwanPatternScanService().snapshot(target_date)


@router.get("/vcp-scan")
def vcp_scan(target_date: Annotated[date | None, Query(alias="date")] = None) -> dict:
    return TaiwanVcpScanService().cached_snapshot(target_date)


@router.get("/options-flows")
def options_flows(target_date: Annotated[date | None, Query(alias="date")] = None) -> dict:
    """TXO open interest by strike (stored TAIFEX days) and foreign futures/options positions."""
    from app.taiwan.options_flows import options_flows_snapshot

    return options_flows_snapshot(target_date)


@router.get("/chip-ranking")
def chip_ranking(target_date: Annotated[str | None, Query(alias="date")] = None) -> dict:
    """Latest stored session only; see chip_ranking module docstring."""
    from app.taiwan.chip_ranking import TaiwanChipRankingService

    if target_date is not None:
        # Reject old bookmarks instead of returning today's ranking under a past date.
        raise HTTPException(status_code=422, detail="籌碼排行只提供最新已寫入交易日 不支援 date 參數")

    return TaiwanChipRankingService().snapshot()


@router.get("/big-holder-ranking")
def big_holder_ranking(target_date: Annotated[str | None, Query(alias="date")] = None) -> dict:
    """Latest stored TDCC week only; see big_holder_ranking module docstring."""
    from app.taiwan.big_holder_ranking import TaiwanBigHolderRankingService

    if target_date is not None:
        raise HTTPException(status_code=422, detail="大戶集中度只提供最新已寫入集保週 不支援 date 參數")

    return TaiwanBigHolderRankingService().snapshot()


@router.get("/chip-ranking/tracking")
def chip_ranking_tracking() -> dict:
    """Forward-only outcomes of frozen daily rankings; see chip_ranking_tracking."""
    from app.taiwan.chip_ranking_tracking import ChipRankingTracker

    return ChipRankingTracker().report()
