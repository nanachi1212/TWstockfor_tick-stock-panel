"""Data models and universe definitions for Taiwan Security Master.

Responsibilities:
  - Canonical representation of Taiwan financial instruments
  - Instrument classification (stock, etf, unsupported)
  - Official metadata tracking (ISIN, listing date, industry, CFI code)
  - Predefined screener universes
  - Bridge to Phase 3 TaiwanMarketProfile rule classes
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any, ClassVar

from app.taiwan.enrichment.models import EtfCategory
from app.taiwan.market_rules import PriceLimitClass, PriceLimitModel, TaxClass, TickSizeClass


@dataclass(frozen=True)
class OfficialEtfRuleProfile:
    category: str
    underlying_scope: str
    price_limit_multiplier: float
    evidence_url: str


# TWSE 官方「基金類型」中可直接認定為一般股票型 ETF 的類型 (證交稅 0.1%)。
# 主動式股票 ETF (如 00981A) 與指數型同屬證券投資信託受益憑證。
OFFICIAL_ORDINARY_ETF_TYPES = frozenset({
    "國內成分證券指數股票型基金",
    "國外成分證券指數股票型基金",
    "國內成分證券主動式交易所交易基金(股票)",
    "國外成分證券主動式交易所交易基金(股票)",
})


# Explicit audited product rules. This is not ticker/name inference and does not
# populate the separate Phase 6E ETF structured metadata model.
OFFICIAL_ETF_RULE_PROFILES = {
    "00631L.TWSE": OfficialEtfRuleProfile(
        "leveraged", "domestic", 2.0,
        "https://www.twse.com.tw/zh/ETFortune/etfInfo/00631L",
    ),
    "00632R.TWSE": OfficialEtfRuleProfile(
        "inverse", "domestic", -1.0,
        "https://www.twse.com.tw/zh/ETFortune/etfInfo/00632R",
    ),
}


class UniverseType(StrEnum):
    """Predefined market universes for Taiwan securities."""
    TAIWAN_ALL = "taiwan_all"        # All active TWSE + TPEx stocks & ETFs
    TWSE_ALL = "twse_all"            # All active TWSE stocks & ETFs
    TPEX_ALL = "tpex_all"            # All active TPEx stocks & ETFs
    TAIWAN_STOCKS = "taiwan_stocks"  # All active TWSE + TPEx ordinary stocks
    TAIWAN_ETFS = "taiwan_etfs"      # All active TWSE + TPEx ETFs


@dataclass(frozen=True)
class TaiwanInstrument:
    """Canonical representation of a Taiwan financial security."""
    symbol: str               # e.g. "2330.TWSE", "8069.TPEX", "0050.TWSE"
    code: str                 # e.g. "2330", "8069", "0050"
    exchange: str             # "TWSE" | "TPEX"
    name: str                 # Official Traditional Chinese name (e.g. "台積電")
    instrument_type: str      # "stock" | "etf" | "unsupported"
    listing_status: str       # "active" | "delisted" | "suspended" | "unsupported"
    listing_date: str | None  # "YYYY/MM/DD" or None
    isin: str | None          # e.g. "TW0002330008"
    industry: str | None      # e.g. "半導體業", "光電業"
    cfi_code: str | None      # ISO 10962 CFI code (e.g. "ESVUFR", "CEOJEU", "CEOIEU")
    raw_category: str         # Official category string ("股票", "ETF", "特別股", etc.)
    is_supported: bool        # True only for tradable stock/etf in current phase
    source: str               # "TWSE_ISIN" | "TPEX_ISIN"
    updated_at: str           # ISO timestamp string
    etf_category: str | None = None  # EtfCategory value if instrument_type == "etf"
    classification_source: str | None = None  # ClassificationSource value
    underlying_scope: str | None = None       # "domestic" | "foreign" | "unknown"
    leverage_multiplier: float = 1.0          # e.g. 1.0, 2.0, -1.0
    currency: str = "TWD"
    lot_size: int = 1000

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class MarketProfileBridge:
    """Translates TaiwanInstrument metadata into Phase 3 Market Profile rule classes.

    Strictly refuses to apply real trading regulations (tax, price limits) if an ETF's
    classification is unconfirmed or derived solely from name heuristics, or if
    underlying_scope cannot be reliably confirmed.
    """

    CONFIRMED_SOURCES: ClassVar[set[str]] = {
        "official_metadata",
        "cfi_code",
    }

    @classmethod
    def verify_confirmed_etf(cls, instrument: TaiwanInstrument) -> None:
        if instrument.instrument_type == "etf":
            if instrument.symbol in OFFICIAL_ETF_RULE_PROFILES:
                return
            source = instrument.classification_source or "unknown"
            if source not in cls.CONFIRMED_SOURCES:
                raise ValueError(
                    f"Refusing to apply regulatory market rules to unconfirmed ETF {instrument.symbol} "
                    f"(source: {source!r}). Confirmed official product metadata or CFI code is required."
                )

    @classmethod
    def get_tax_class(cls, instrument: TaiwanInstrument) -> TaxClass:
        if instrument.instrument_type == "etf":
            cls.verify_confirmed_etf(instrument)
            cat = instrument.etf_category or EtfCategory.UNKNOWN.value
            # Strictly audit: Only plain-vanilla bond ETFs (multiplier == 1.0) are exempt (0% tax).
            # Leveraged/Inverse bond ETFs (e.g. 00688L/00689R) are subject to statutory 0.1% tax
            # under Ministry of Finance ruling (台財稅字第10504709410號).
            if cat == EtfCategory.BOND.value and abs(instrument.leverage_multiplier - 1.0) < 1e-6:
                # 主動式債券 ETF (官方基金類型含「主動式」) 不適用被動式債券 ETF 的停徵。
                if "主動式" in (instrument.raw_category or ""):
                    return TaxClass.ACTIVE_BOND_ETF
                return TaxClass.BOND_ETF
            return TaxClass.DOMESTIC_ETF
        # 91xx is the official code block of Taiwan Depositary Receipts, listed as "…-DR".
        if instrument.code.startswith("91") and instrument.name.strip().upper().endswith("-DR"):
            return TaxClass.DEPOSITARY_RECEIPT
        return TaxClass.ORDINARY_STOCK

    @classmethod
    def get_tick_size_class(cls, instrument: TaiwanInstrument) -> TickSizeClass:
        if instrument.instrument_type == "etf":
            return TickSizeClass.ETF
        return TickSizeClass.ORDINARY_STOCK

    @classmethod
    def get_price_limit_pct(cls, instrument: TaiwanInstrument) -> float | None:
        """Get authoritative price limit percentage for an instrument.

        Ordinary stocks: 0.10 (10%)
        Domestic plain ETF (0050, 006208): 0.10 (10%)
        Domestic leveraged ETF (00631L, 2X): 0.20 (20%)
        Domestic inverse ETF (00632R, -1X): 0.10 (10%)
        Foreign / Bond ETF (00646, 00720B, 00633L): None (NO_LIMIT)
        """
        # The percentage itself always comes from PriceLimitModel; this method only decides
        # which limit class (ordinary / leveraged / no limit) an instrument belongs to.
        if instrument.instrument_type == "stock":
            return PriceLimitModel.get_limit_pct()

        if instrument.instrument_type == "etf":
            cls.verify_confirmed_etf(instrument)
            official_profile = OFFICIAL_ETF_RULE_PROFILES.get(instrument.symbol)
            if official_profile is not None:
                if official_profile.underlying_scope == "foreign":
                    return None
                return PriceLimitModel.get_limit_pct(
                    PriceLimitClass.LEVERAGED_DOMESTIC, official_profile.price_limit_multiplier
                )
            cat = instrument.etf_category or EtfCategory.UNKNOWN.value

            scope = instrument.underlying_scope or "unknown"
            if scope == "unknown":
                raise ValueError(
                    f"Cannot determine price limit for ETF {instrument.symbol} with UNKNOWN underlying scope. "
                    "Confirmed underlying scope (domestic or foreign) is required."
                )

            # Foreign-component ETFs and bond ETFs have no price limit in Taiwan
            if scope == "foreign" or cat == EtfCategory.BOND.value:
                return None

            if scope == "domestic":
                # Domestic leveraged / inverse ETF: 10% * abs(multiplier)
                return PriceLimitModel.get_limit_pct(
                    PriceLimitClass.LEVERAGED_DOMESTIC, instrument.leverage_multiplier
                )

            raise ValueError(f"Unrecognized underlying scope {scope!r} for ETF {instrument.symbol}.")

        return PriceLimitModel.get_limit_pct()

    @classmethod
    def calc_limits(
        cls,
        ref_price: float,
        instrument: TaiwanInstrument,
    ) -> tuple[float | None, float | None]:
        """Calculate authoritative price limit boundary prices for an instrument, aligned to valid ticks."""
        pct = cls.get_price_limit_pct(instrument)
        tick_class = cls.get_tick_size_class(instrument)
        return PriceLimitModel.calc_limits_for_pct(ref_price=ref_price, limit_pct=pct, tick_class=tick_class)



