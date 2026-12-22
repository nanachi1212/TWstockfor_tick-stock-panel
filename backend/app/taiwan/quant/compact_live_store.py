"""Losslessly compress live snapshots frozen before ``live_store`` compressed them.

The ledger's triggers forbid rewriting rows in place, so this builds a second
database, proves that every row decodes to the original content, and only then
swaps the files. The original is kept next to it as ``signals.sqlite3.precompact``.

    python -m app.taiwan.quant.compact_live_store [--root DIR] [--apply] [--revert]

Close the app first: the ledger stays locked for the whole run. Without
``--apply`` it verifies the copy, reports the sizes and changes nothing.
``--revert`` writes plain-text snapshots again, which releases before
compression need; run it before downgrading (original: ``.prerevert``).
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from typing import Any

from app.file_lock import file_lock
from app.taiwan.quant.live_store import pack_snapshot, unpack_snapshot

BACKUP_SUFFIX = ".precompact"
REVERT_SUFFIX = ".prerevert"
#: table -> index of the snapshot column in ``SELECT rowid, *``
_SNAPSHOT_COLUMN = {"runs": 4, "conflicts": 4}


def _packed(table: str, row: tuple) -> tuple:
    index = _SNAPSHOT_COLUMN.get(table)
    if index is None or isinstance(row[index], bytes):
        return row
    return (*row[:index], pack_snapshot(row[index]), *row[index + 1:])


def _decoded(table: str, row: tuple) -> tuple:
    index = _SNAPSHOT_COLUMN.get(table)
    return row if index is None else (*row[:index], unpack_snapshot(row[index]), *row[index + 1:])


def _build(src: sqlite3.Connection, dst: sqlite3.Connection, *, revert: bool) -> dict[str, int]:
    schema = src.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    tables = [name for kind, name, _ in schema if kind == "table"]
    if missing := set(_SNAPSHOT_COLUMN) - set(tables):
        raise ValueError(f"not a live signal ledger: missing {sorted(missing)}")
    convert = _decoded if revert else _packed
    counts = {}
    with dst:
        for kind, _, sql in schema:
            if kind == "table":
                dst.execute(sql)
        for table in tables:
            for row in src.execute(f'SELECT rowid,* FROM "{table}" ORDER BY rowid'):
                columns = ",".join("?" * (len(row) - 1))
                # rowid is preserved because the latest operation is ordered by it.
                names = ",".join(f'"{r[1]}"' for r in src.execute(f'PRAGMA table_info("{table}")'))
                dst.execute(f'INSERT INTO "{table}"(rowid,{names}) VALUES (?,{columns})', convert(table, row))
        for kind, _, sql in schema:
            if kind != "table":
                dst.execute(sql)
    for table in tables:
        query = f'SELECT rowid,* FROM "{table}" ORDER BY rowid'
        counts[table] = 0
        for before, after in zip(src.execute(query), dst.execute(query), strict=True):
            if _decoded(table, before) != _decoded(table, after):
                raise ValueError(f"rewritten copy differs from the original: {table} rowid {before[0]}")
            counts[table] += 1
    if dst.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL "
                   "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall() != sorted(schema, key=lambda r: r[1]):
        raise ValueError("rewritten copy has a different schema")
    if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("rewritten copy failed its integrity check")
    return counts


def _keep_original(source: Path, backup: Path) -> None:
    """Give the original a second name while ``source`` itself stays in place."""
    try:
        os.link(source, backup)
    except OSError:  # file systems without hard links
        shutil.copy2(source, backup)


def compact(root: Path, *, apply: bool = False, revert: bool = False) -> dict[str, Any]:
    source = Path(root) / "signals.sqlite3"
    backup = source.with_name(source.name + (REVERT_SUFFIX if revert else BACKUP_SUFFIX))
    if not source.is_file():
        raise FileNotFoundError(source)
    # Same lock as every ledger connection and as backup/restore.
    with file_lock(source.parent / ".transfer.lock"):
        if apply and backup.exists():
            raise FileExistsError(f"an earlier original is still kept: {backup.name}")
        if any(source.with_name(source.name + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise RuntimeError("ledger has an unfinished transaction; close the app and retry")
        if shutil.disk_usage(source.parent).free < 2 * source.stat().st_size:
            raise OSError("not enough free disk space to build a verified copy")
        handle, name = tempfile.mkstemp(dir=source.parent, prefix=".compact-", suffix=".tmp")
        os.close(handle)
        temporary = Path(name)
        try:
            with (closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as src,
                  closing(sqlite3.connect(temporary)) as dst):
                rows = _build(src, dst, revert=revert)
            result = {"before_bytes": source.stat().st_size, "after_bytes": temporary.stat().st_size,
                      "rows": rows, "applied": apply}
            if apply:
                # One atomic replace: a ledger that is missing even briefly would be
                # recreated empty by the next connection.
                try:
                    _keep_original(source, backup)
                    os.replace(temporary, source)
                except BaseException:
                    backup.unlink(missing_ok=True)
                    raise
                result["original"] = backup.name
            return result
        finally:
            temporary.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--root", type=Path, help="live_quant directory (default: the app's data root)")
    parser.add_argument("--apply", action="store_true", help="swap in the verified copy and keep the original")
    parser.add_argument("--revert", action="store_true", help="store plain-text snapshots for older releases")
    args = parser.parse_args()
    root = args.root
    if root is None:
        from app.taiwan.data_root import taiwan_data_root

        root = taiwan_data_root() / "live_quant"
    print(json.dumps(compact(root, apply=args.apply, revert=args.revert), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
