#!/usr/bin/env python3
"""Read-only audit of the Worker backtest M1 JSON cache for the 159 research set.

This script makes no network/API calls, does not alter the cache, does not score
models, and does not write candle exports. It streams JSON arrays into a
short-lived SQLite database so overlapping cache windows can be deduplicated
without loading whole files or retaining all candles in memory.

Run from the repository root:
    python3 research-sim/runs/audit_codespaces_m1_cache.py

The cache itself does not record provider host/environment. Treat its source
provenance as unknown until independently confirmed; the backtest provider's
"auto" mode can try either OANDA host.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import tempfile
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterator


AS_OF_DEFAULT = "2026-10-07"
ALL_SYMBOLS = (
    "JAPAN225", "NAS100", "EURUSD", "XAUUSD",
    "NETHERLANDS25", "GBPUSD", "NZDUSD", "AUDUSD",
)
CACHED_SYMBOLS = ("JAPAN225", "NAS100", "EURUSD", "XAUUSD", "GBPUSD", "NZDUSD")
NAME_RE = re.compile(
    r"^(?P<symbol>[A-Z0-9_]+)-(?P<gran>1m|1d)-(?P<start>\d+)-(?P<end>\d+)\.json$"
)
M1_MS = 60_000
CHUNK_SIZE = 1024 * 1024
MAX_JSON_ITEM_CHARS = 2 * 1024 * 1024
REQUIRED = ("t", "o", "h", "l", "c")


class JsonArrayStream:
    """Small stdlib-only streaming reader for a top-level JSON array."""

    def __init__(self, path: Path, chunk_size: int = CHUNK_SIZE) -> None:
        self.path = path
        self.file = path.open("r", encoding="utf-8")
        self.chunk_size = chunk_size
        self.buffer = ""
        self.pos = 0
        self.eof = False
        self.decoder = json.JSONDecoder(
            parse_float=Decimal,
            parse_int=int,
            parse_constant=self._reject_constant,
        )

    @staticmethod
    def _reject_constant(value: str) -> None:
        raise ValueError(f"non-standard JSON constant {value}")

    def _fill(self) -> None:
        chunk = self.file.read(self.chunk_size)
        if chunk:
            self.buffer += chunk
        else:
            self.eof = True

    def _compact(self) -> None:
        if self.pos:
            self.buffer = self.buffer[self.pos:]
            self.pos = 0

    def _ensure_char(self) -> bool:
        while self.pos >= len(self.buffer) and not self.eof:
            self._compact()
            self._fill()
        return self.pos < len(self.buffer)

    def _skip_ws(self) -> None:
        while True:
            while self.pos < len(self.buffer) and self.buffer[self.pos] in " \t\r\n":
                self.pos += 1
            if self.pos < len(self.buffer) or self.eof:
                return
            self._compact()
            self._fill()

    def __iter__(self) -> Iterator[dict[str, Any]]:
        try:
            self._fill()
            self._skip_ws()
            if not self._ensure_char() or self.buffer[self.pos] != "[":
                raise ValueError("top-level JSON value is not an array")
            self.pos += 1
            self._skip_ws()
            if self._ensure_char() and self.buffer[self.pos] == "]":
                self.pos += 1
            else:
                while True:
                    self._skip_ws()
                    if not self._ensure_char():
                        raise ValueError("unterminated JSON array")
                    if self.buffer[self.pos] == "]":
                        raise ValueError("trailing comma or missing array item")

                    while True:
                        try:
                            item, end = self.decoder.raw_decode(self.buffer, self.pos)
                            break
                        except json.JSONDecodeError as exc:
                            if self.eof:
                                raise ValueError(f"invalid/truncated JSON: {exc.msg}") from exc
                            if len(self.buffer) - self.pos > MAX_JSON_ITEM_CHARS:
                                raise ValueError("JSON array item exceeds the 2 MiB safety limit") from exc
                            self._fill()

                    if not isinstance(item, dict):
                        raise ValueError("array contains a non-object candle row")
                    self.pos = end
                    yield item

                    self._skip_ws()
                    if not self._ensure_char():
                        raise ValueError("unterminated JSON array")
                    delimiter = self.buffer[self.pos]
                    if delimiter == ",":
                        self.pos += 1
                        self._compact()
                        continue
                    if delimiter == "]":
                        self.pos += 1
                        break
                    raise ValueError("expected ',' or ']' after candle row")

            self._skip_ws()
            if self._ensure_char():
                raise ValueError("non-whitespace data follows JSON array")
        finally:
            self.file.close()


def canonical_decimal(value: Any, field: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError(f"{field} is not a JSON number")
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{field} is not a finite decimal") from exc
    if not number.is_finite():
        raise ValueError(f"{field} is not finite")
    if number == 0:
        return "0"
    return str(number.normalize())


def timestamp_ms(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        raise ValueError("t is not a JSON integer timestamp")
    number = Decimal(value)
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError("t is not an integer millisecond timestamp")
    result = int(number)
    # Guard against seconds or malformed values being mistaken for epoch ms.
    if result < 946_684_800_000 or result > 4_102_444_800_000:
        raise ValueError("t is outside the supported 2000–2100 epoch-millisecond range")
    return result


def utc_iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def discover(cache_dir: Path) -> list[dict[str, Any]]:
    files: list[dict[str, Any]] = []
    for path in sorted(cache_dir.glob("*.json")):
        match = NAME_RE.match(path.name)
        if not match:
            continue
        symbol = match.group("symbol")
        if symbol not in CACHED_SYMBOLS or match.group("gran") != "1m":
            continue
        files.append({
            "path": path,
            "symbol": symbol,
            "filename_start": int(match.group("start")),
            "filename_end": int(match.group("end")),
            "size": path.stat().st_size,
        })
    return files


def side_description(keys: set[str]) -> str:
    lower = {key.lower() for key in keys}
    bid = any(key == "bid" or key.startswith("bid_") or key.startswith("bid-") for key in lower)
    ask = any(key == "ask" or key.startswith("ask_") or key.startswith("ask-") for key in lower)
    mid = any(key == "mid" or key.startswith("mid_") or key.startswith("mid-") for key in lower)
    if bid and ask:
        return "explicit bid+ask fields present"
    if mid:
        return "explicit midpoint field(s) present"
    return "price side not encoded in row fields"


def init_db(db: sqlite3.Connection) -> None:
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.execute("PRAGMA temp_store=FILE")
    db.executescript("""
        CREATE TABLE bars (
            symbol TEXT NOT NULL,
            t INTEGER NOT NULL,
            o TEXT NOT NULL,
            h TEXT NOT NULL,
            l TEXT NOT NULL,
            c TEXT NOT NULL,
            source TEXT NOT NULL,
            PRIMARY KEY (symbol, t)
        ) WITHOUT ROWID;
        CREATE TABLE conflicts (
            symbol TEXT NOT NULL,
            t INTEGER NOT NULL,
            source_a TEXT NOT NULL,
            source_b TEXT NOT NULL,
            PRIMARY KEY (symbol, t)
        ) WITHOUT ROWID;
        CREATE TABLE stage (
            symbol TEXT NOT NULL,
            t INTEGER NOT NULL,
            o TEXT NOT NULL,
            h TEXT NOT NULL,
            l TEXT NOT NULL,
            c TEXT NOT NULL,
            source TEXT NOT NULL,
            PRIMARY KEY (symbol, t)
        ) WITHOUT ROWID;
    """)


def cutoff_exclusive_ms(as_of: date) -> int:
    next_midnight = datetime.combine(as_of + timedelta(days=1), time.min, tzinfo=timezone.utc)
    return int(next_midnight.timestamp() * 1000)


def scan_file(
    db: sqlite3.Connection,
    entry: dict[str, Any],
    cutoff_ms: int,
    stats: dict[str, Any],
    key_counts: dict[str, Counter[str]],
    invalid_symbols: set[str],
) -> None:
    symbol = entry["symbol"]
    path: Path = entry["path"]
    file_rows = included = future = incomplete = duplicate_in_file = off_order = 0
    previous_t: int | None = None
    keys = key_counts[symbol]

    db.execute("BEGIN")
    db.execute("DELETE FROM stage")
    try:
        for row in JsonArrayStream(path):
            file_rows += 1
            keys.update(str(k) for k in row.keys())
            missing = [field for field in REQUIRED if field not in row]
            if missing:
                raise ValueError(f"row {file_rows} is missing required field(s): {','.join(missing)}")

            t = timestamp_ms(row["t"])
            o = canonical_decimal(row["o"], "o")
            h = canonical_decimal(row["h"], "h")
            low = canonical_decimal(row["l"], "l")
            close = canonical_decimal(row["c"], "c")
            od, hd, ld, cd = map(Decimal, (o, h, low, close))
            if hd < max(od, cd, ld) or ld > min(od, cd) or hd < ld:
                raise ValueError(f"row {file_rows} has inconsistent OHLC")
            if previous_t is not None and t <= previous_t:
                off_order += 1
            previous_t = t

            complete = row.get("complete")
            if complete is not None and not isinstance(complete, bool):
                raise ValueError(f"row {file_rows} has a non-boolean complete field")
            if t >= cutoff_ms:
                future += 1
                continue
            if complete is False:
                incomplete += 1
                continue

            included += 1
            values = (symbol, t, o, h, low, close, path.name)
            cur = db.execute(
                "INSERT OR IGNORE INTO stage(symbol,t,o,h,l,c,source) VALUES(?,?,?,?,?,?,?)",
                values,
            )
            if cur.rowcount == 0:
                old = db.execute(
                    "SELECT o,h,l,c,source FROM stage WHERE symbol=? AND t=?", (symbol, t)
                ).fetchone()
                if old[:4] == (o, h, low, close):
                    duplicate_in_file += 1
                else:
                    db.execute(
                        "INSERT OR IGNORE INTO conflicts(symbol,t,source_a,source_b) VALUES(?,?,?,?)",
                        (symbol, t, old[4], path.name),
                    )

        same = db.execute("""
            SELECT COUNT(*) FROM stage s JOIN bars b USING(symbol,t)
            WHERE b.o=s.o AND b.h=s.h AND b.l=s.l AND b.c=s.c
        """).fetchone()[0]
        db.execute("""
            INSERT OR IGNORE INTO conflicts(symbol,t,source_a,source_b)
            SELECT s.symbol,s.t,b.source,s.source
            FROM stage s JOIN bars b USING(symbol,t)
            WHERE b.o<>s.o OR b.h<>s.h OR b.l<>s.l OR b.c<>s.c
        """)
        db.execute("""
            INSERT OR IGNORE INTO bars(symbol,t,o,h,l,c,source)
            SELECT s.symbol,s.t,s.o,s.h,s.l,s.c,s.source
            FROM stage s
            WHERE NOT EXISTS (
                SELECT 1 FROM bars b WHERE b.symbol=s.symbol AND b.t=s.t
            ) AND NOT EXISTS (
                SELECT 1 FROM conflicts c WHERE c.symbol=s.symbol AND c.t=s.t
            )
        """)
        db.commit()
    except Exception as exc:
        db.rollback()
        invalid_symbols.add(symbol)
        stats[symbol]["file_errors"].append(f"{path.name}: {type(exc).__name__}: {exc}")
        return

    stats[symbol]["files_ok"] += 1
    stats[symbol]["input_rows"] += file_rows
    stats[symbol]["in_window_rows"] += included
    stats[symbol]["future_rows_excluded"] += future
    stats[symbol]["incomplete_rows_excluded"] += incomplete
    stats[symbol]["identical_duplicates"] += duplicate_in_file + same
    stats[symbol]["nonincreasing_file_steps"] += off_order


def audit(cache_dir: Path, as_of: date) -> dict[str, Any]:
    files = discover(cache_dir)
    if not files:
        raise FileNotFoundError(f"No matching target 1m cache files found under {cache_dir}")

    by_symbol: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "files_ok": 0,
        "input_rows": 0,
        "in_window_rows": 0,
        "future_rows_excluded": 0,
        "incomplete_rows_excluded": 0,
        "identical_duplicates": 0,
        "nonincreasing_file_steps": 0,
        "file_errors": [],
    })
    key_counts: dict[str, Counter[str]] = defaultdict(Counter)
    invalid_symbols: set[str] = set()
    cutoff_ms = cutoff_exclusive_ms(as_of)

    with tempfile.TemporaryDirectory(prefix="159-m1-cache-audit-") as temp_dir:
        db = sqlite3.connect(str(Path(temp_dir) / "audit.sqlite3"))
        try:
            init_db(db)
            total = len(files)
            total_bytes = sum(item["size"] for item in files)
            print(
                f"Preflight: {total} matching M1 files, {total_bytes / (1024 ** 2):.1f} MiB; "
                f"cutoff is inclusive UTC date {as_of.isoformat()}.",
                flush=True,
            )
            for index, entry in enumerate(files, 1):
                if index == 1 or index % 10 == 0 or index == total:
                    print(f"Scanning {index}/{total}: {entry['symbol']} ({entry['path'].name})", flush=True)
                scan_file(db, entry, cutoff_ms, by_symbol, key_counts, invalid_symbols)

            symbols: dict[str, Any] = {}
            for symbol in CACHED_SYMBOLS:
                state = by_symbol[symbol]
                conflict_count = db.execute(
                    "SELECT COUNT(*) FROM conflicts WHERE symbol=?", (symbol,)
                ).fetchone()[0]
                row_cursor = db.execute("""
                    SELECT b.t FROM bars b
                    LEFT JOIN conflicts c ON c.symbol=b.symbol AND c.t=b.t
                    WHERE b.symbol=? AND c.t IS NULL
                    ORDER BY b.t
                """, (symbol,))
                first = last = None
                unique = days = off_grid = raw_gaps = missing_slots = 0
                max_gap_ms = 0
                max_gap_pair: tuple[int, int] | None = None
                samples: list[tuple[int, int]] = []
                prev: int | None = None
                seen_dates: set[str] = set()
                for (t,) in row_cursor:
                    unique += 1
                    first = t if first is None else first
                    last = t
                    if t % M1_MS:
                        off_grid += 1
                    seen_dates.add(datetime.fromtimestamp(t / 1000, tz=timezone.utc).date().isoformat())
                    if prev is not None and t - prev > M1_MS:
                        raw_gaps += 1
                        gap_ms = t - prev
                        if gap_ms > max_gap_ms:
                            max_gap_ms = gap_ms
                            max_gap_pair = (prev, t)
                        if gap_ms % M1_MS == 0:
                            missing_slots += gap_ms // M1_MS - 1
                        if len(samples) < 5:
                            samples.append((prev, t))
                    prev = t
                days = len(seen_dates)
                status = "INVALID FILE(S) — do not rely" if symbol in invalid_symbols else "scanned"
                symbols[symbol] = {
                    **state,
                    "status": status,
                    "unique_nonconflicting_bars": unique,
                    "conflicting_timestamps": conflict_count,
                    "first_ms": first,
                    "last_ms": last,
                    "utc_days_with_bars": days,
                    "off_minute_grid": off_grid,
                    "raw_gap_intervals": raw_gaps,
                    "unclassified_missing_minute_slots": missing_slots,
                    "max_gap_ms": max_gap_ms,
                    "max_gap_pair": max_gap_pair,
                    "gap_samples": samples,
                    "keys": sorted(key_counts[symbol]),
                    "price_side": side_description(set(key_counts[symbol])),
                    "source_provenance": "not stored in cache rows/filenames",
                }
            return {
                "cache_dir": str(cache_dir),
                "as_of_utc_date_inclusive": as_of.isoformat(),
                "file_count": len(files),
                "total_bytes": total_bytes,
                "files_by_symbol": dict(Counter(item["symbol"] for item in files)),
                "symbols": symbols,
                "missing_from_cache": [s for s in ALL_SYMBOLS if not any(f["symbol"] == s for f in files)],
                "input_files": [item["path"].name for item in files],
            }
        finally:
            db.close()


def print_report(report: dict[str, Any]) -> None:
    print("\n=== READ-ONLY CODESPACES M1 CACHE AUDIT ===")
    print("No network/API calls; source cache unchanged; no model outcomes scored; no derived timeframes written.")
    print(f"UTC cutoff date (inclusive): {report['as_of_utc_date_inclusive']}")
    print(f"M1 files scanned: {report['file_count']} ({report['total_bytes'] / (1024 ** 2):.1f} MiB total)")
    print("Missing target symbols:", ", ".join(report["missing_from_cache"]) or "none")
    print("\nPer-symbol results:")
    for symbol in CACHED_SYMBOLS:
        item = report["symbols"][symbol]
        first = utc_iso(item["first_ms"]) if item["first_ms"] is not None else "none"
        last = utc_iso(item["last_ms"]) if item["last_ms"] is not None else "none"
        largest = "none"
        if item["max_gap_pair"]:
            a, b = item["max_gap_pair"]
            largest = f"{utc_iso(a)} .. {utc_iso(b)} ({item['max_gap_ms'] / 3_600_000:.2f}h)"
        print(
            f"- {symbol}: {item['status']}; files_ok={item['files_ok']}; "
            f"unique_M1={item['unique_nonconflicting_bars']}; "
            f"identical_duplicates={item['identical_duplicates']}; "
            f"conflicting_timestamps={item['conflicting_timestamps']}; "
            f"actual={first} .. {last}; UTC_days={item['utc_days_with_bars']}"
        )
        print(
            f"  schema_keys={','.join(item['keys']) or 'none'}; side={item['price_side']}; "
            f"future_rows_excluded={item['future_rows_excluded']}; "
            f"incomplete_rows_excluded={item['incomplete_rows_excluded']}; "
            f"off_minute_grid={item['off_minute_grid']}; "
            f"raw_gap_intervals={item['raw_gap_intervals']}; "
            f"unclassified_missing_minute_slots={item['unclassified_missing_minute_slots']}"
        )
        print(f"  largest raw gap: {largest}; file_order_issues={item['nonincreasing_file_steps']}")
        if item["gap_samples"]:
            examples = "; ".join(f"{utc_iso(a)} -> {utc_iso(b)}" for a, b in item["gap_samples"])
            print(f"  first raw-gap examples: {examples}")
        for error in item["file_errors"]:
            print(f"  file error: {error}")
    print("\nInterpretation limits:")
    print("- Raw gaps are NOT classified against FX/index trading sessions; closures and holidays may explain them.")
    print("- Flat OHLC keys do not identify bid/ask or midpoint by themselves. No side-specific quotes are inferred.")
    print("- Provider/host provenance is absent from these cache files. The backtest's default OANDA_ENV=auto can try Practice and then Live; do not treat this cache as Practice-only until its original fetch environment is verified.")
    print("- This audit does not establish the user's final study dates or 360-day-plus-warm-up coverage requirement.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache-dir", type=Path, default=Path("worker/.backtest-cache"))
    parser.add_argument("--as-of-date", default=AS_OF_DEFAULT, help="inclusive UTC date cutoff (default: %(default)s)")
    args = parser.parse_args(argv)
    try:
        as_of = date.fromisoformat(args.as_of_date)
        if as_of.isoformat() != args.as_of_date:
            raise ValueError
        report = audit(args.cache_dir, as_of)
        print_report(report)
        return 0
    except (ValueError, FileNotFoundError) as exc:
        print(f"Audit stopped: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
