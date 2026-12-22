"""Local file-based minimal cache for FinMind dataset queries.

Avoids duplicate external API requests when browsing stock details repeatedly.
Enforces data_date, fetched_at, status classification, and does NOT coerce missing into 0.
Stored under: data/taiwan/finmind_cache/{dataset}/{symbol}.json
"""
from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.config import settings

logger = logging.getLogger(__name__)

# Default Cache TTLs in seconds
DATASET_TTL: dict[str, int] = {
    # Published at most once per trading day and re-warmed after close
    # (app.taiwan.fundamentals_warm); 84 hours bridges a weekend. data_date keeps freshness visible.
    "TaiwanStockMonthRevenue": 84 * 3600,
    "TaiwanStockFinancialStatements": 7 * 86400, # 7 days
    "TaiwanStockShareholding": 84 * 3600,
    "TaiwanStockSecuritiesLending": 84 * 3600,
}
NEGATIVE_TTL = 900  # 15 minutes for unavailable or error responses
# Cache keys are stock codes (2330, 00632R, 2330.TWSE) or TX_/TXO_ date keys. Anything else
# (backslash, "..", UNC/drive prefixes) would escape the cache dir on Windows.
_SAFE_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*")
# Win32 maps these basenames to devices even with an extension (CON.json, COM1.tmp).
_RESERVED = re.compile(r"(CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(\..*)?", re.IGNORECASE)


def _cache_root() -> Path:
    p = settings.data_dir / "taiwan" / "finmind_cache"
    p.mkdir(parents=True, exist_ok=True)
    return p


class FinMindCache:
    """Minimal file cache for FinMind datasets."""

    def __init__(self, cache_dir: Path | None = None) -> None:
        self.cache_dir = cache_dir or _cache_root()
        # path -> ((mtime_ns, size), metadata item, fetched_at): health checks re-parse only
        # files that changed instead of every cache file (payloads can be large).
        self._meta_memo: dict[Path, tuple[tuple[int, int], dict[str, Any], datetime]] = {}

    def _file_path(self, dataset: str, symbol: str) -> Path:
        """Raises ValueError for keys that are not plain codes, before any filesystem access."""
        if not (
            _SAFE_KEY.fullmatch(dataset) and _SAFE_KEY.fullmatch(symbol) and len(symbol) <= 64
        ) or _RESERVED.fullmatch(dataset) or _RESERVED.fullmatch(symbol):
            raise ValueError(f"unsafe FinMind cache key: {dataset!r}/{symbol!r}")
        d = self.cache_dir / dataset
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{symbol}.json"

    def get(self, dataset: str, symbol: str) -> dict[str, Any] | None:
        """Get cached payload if not expired; returns None on miss or expiration."""
        try:
            path = self._file_path(dataset, symbol)
        except ValueError as e:
            logger.warning("FinMindCache get skipped: %s", e)
            return None
        if not path.exists():
            return None

        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            fetched_at_str = raw.get("fetched_at")
            if not fetched_at_str:
                return None

            fetched_at = datetime.fromisoformat(fetched_at_str)
            if fetched_at.tzinfo is None:
                fetched_at = fetched_at.replace(tzinfo=UTC)
            now = datetime.now(UTC)
            elapsed = (now - fetched_at).total_seconds()

            status = raw.get("status", "available")
            max_age = NEGATIVE_TTL if status in ("unavailable", "error") else DATASET_TTL.get(dataset, 6 * 3600)

            if elapsed < max_age:
                return raw
            return None
        except Exception as e:
            logger.warning("FinMindCache read failed for %s/%s: %s", dataset, symbol, e)
            return None

    def set(
        self,
        dataset: str,
        symbol: str,
        data: Any,
        *,
        data_date: str | None = None,
        status: str = "available",
        error_msg: str | None = None,
        query_start: str | None = None,
        fetched_at: str | None = None,
    ) -> None:
        """Write payload to cache."""
        try:
            path = self._file_path(dataset, symbol)
        except ValueError as e:
            logger.warning("FinMindCache set skipped: %s", e)
            return
        payload = {
            "symbol": symbol,
            "dataset": dataset,
            "data_date": data_date,
            "fetched_at": fetched_at or datetime.now(UTC).isoformat(),
            "status": status,
            "error_msg": error_msg,
            "data": data,
        }
        if query_start is not None:
            payload["query_start"] = query_start
        try:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(path)
        except Exception as e:
            logger.warning("FinMindCache write failed for %s/%s: %s", dataset, symbol, e)

    def list_cached_symbols(self, dataset: str) -> list[str]:
        """List all cached symbols for a given dataset."""
        d = self.cache_dir / dataset
        if not d.exists():
            return []
        return [f.stem for f in d.glob("*.json")]

    def health_metadata(self, dataset: str) -> list[dict[str, Any]]:
        """Inspect persisted metadata including expired entries, without fetching or clearing."""
        records = []
        for symbol in self.list_cached_symbols(dataset):
            path = self.cache_dir / dataset / f"{symbol}.json"
            try:
                stat = path.stat()
                # Every write replaces the file, so the inode separates same-size writes within one clock tick.
                signature = (stat.st_mtime_ns, stat.st_size, stat.st_ino)
                memo = self._meta_memo.get(path)
                if memo is not None and memo[0] == signature:
                    item, stamp = dict(memo[1]), memo[2]
                else:
                    raw = json.loads(path.read_text(encoding="utf-8"))
                    if not isinstance(raw, dict):
                        raise ValueError("invalid cache metadata")
                    item = {key: raw.get(key) for key in
                            ("status", "data_date", "fetched_at", "error_msg")}
                    item["symbol"] = symbol
                    if not raw.get("data") and item["status"] == "available":
                        item["status"] = "unavailable"
                    stamp = datetime.fromisoformat(str(item["fetched_at"]))
                    stamp = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp
                    self._meta_memo[path] = (signature, dict(item), stamp)
                if item["status"] == "available" and (
                    datetime.now(UTC) - stamp
                ).total_seconds() >= DATASET_TTL.get(dataset, 6 * 3600):
                    item["status"] = "stale"
                records.append(item)
            except (OSError, ValueError, TypeError):
                records.append({"status": "error", "error_msg": "cache_metadata_invalid", "symbol": symbol})
        return records

    def clear(self, dataset: str | None = None, symbol: str | None = None) -> None:
        """Clear cached entries."""
        if dataset and symbol:
            try:
                p = self._file_path(dataset, symbol)
            except ValueError:
                return
            if p.exists():
                p.unlink()
        elif dataset:
            d = self.cache_dir / dataset
            if d.exists():
                for f in d.glob("*.json"):
                    f.unlink()
        else:
            for f in self.cache_dir.rglob("*.json"):
                f.unlink()

