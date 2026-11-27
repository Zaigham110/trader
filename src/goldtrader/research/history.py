"""Older price history for the research lab (D-091).

The terminal keeps about 110 days of 1-minute bars, which is too little to judge a slow rule. Exness
publishes tick history as monthly files; this module turns such files into 1-minute bars and adds
them to the lab's own history database (`state/research_history.sqlite`). The trading database is
never written, and a bar that is already stored is never replaced.

Before anything is written, a file that overlaps stored bars is compared with them: if the prices
differ, the file is for another instrument or its clock is not UTC, and it is refused.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from goldtrader.data.exness_csv import minute_bars_from_file

SOURCE = "exness_csv"
MAX_PRICE_GAP = 0.5  # USD: median difference to stored bars above which a file is refused
MIN_OVERLAP = 200  # minutes in common needed for that comparison to mean anything
_COLS = (
    "bid_open",
    "bid_high",
    "bid_low",
    "bid_close",
    "ask_open",
    "ask_high",
    "ask_low",
    "ask_close",
    "ticks",
)


def find_files(paths: list[Path]) -> list[Path]:
    """Tick files named directly or lying in a named folder, in name order."""
    out: list[Path] = []
    for p in paths:
        if p.is_dir():
            out += sorted(
                f
                for f in p.iterdir()
                if f.is_file() and f.suffix.lower() in (".zip", ".csv", ".gz")
            )
        elif p.exists():
            out.append(p)
    return out


def _day(s: int) -> str:
    return datetime.fromtimestamp(s, UTC).strftime("%Y-%m-%d")


def overlap_check(conn: sqlite3.Connection, symbol: str, bars: Any) -> dict[str, Any]:
    """Compare a file's bars with stored bars of the same minutes."""
    if not len(bars):
        return {"minutes": 0}
    lo, hi = int(bars["time"].iloc[0]), int(bars["time"].iloc[-1])
    have = dict(
        conn.execute(
            "SELECT time_s, bid_close FROM bars WHERE symbol=? AND seconds=60 AND time_s BETWEEN ? "
            "AND ? AND source != ?",
            (symbol, lo, hi, SOURCE),
        ).fetchall()
    )
    t = bars["time"].to_numpy()
    mask = np.fromiter((int(x) in have for x in t), dtype=bool, count=len(t))
    if int(mask.sum()) < MIN_OVERLAP:
        return {"minutes": int(mask.sum())}
    stored = np.array([have[int(x)] for x in t[mask]])
    diff = np.abs(bars["bid_close"].to_numpy()[mask] - stored)
    return {"minutes": int(mask.sum()), "median_gap": round(float(np.median(diff)), 3)}


def import_file(
    conn: sqlite3.Connection, symbol: str, path: Path, *, force: bool = False
) -> dict[str, Any]:
    """Add one tick file's 1-minute bars. Returns what was read, written or why it was refused."""
    rep = minute_bars_from_file(path)
    bars = rep.bars
    out: dict[str, Any] = {
        "file": path.name,
        "ticks": rep.rows_total,
        "skipped": rep.malformed + rep.crossed,
        "bars": int(len(bars)),
        "added": 0,
        "symbols": list(rep.symbols),
    }
    if not len(bars):
        out["refused"] = "no usable ticks in the file"
        return out
    out["from"], out["to"] = _day(int(bars["time"].iloc[0])), _day(int(bars["time"].iloc[-1]))
    out["median_spread"] = round(float((bars["ask_close"] - bars["bid_close"]).median()), 3)
    if rep.symbols and symbol not in rep.symbols and not force:
        out["refused"] = f"the file is for {', '.join(rep.symbols)}, not {symbol}"
        return out
    if rep.out_of_order_chunks and not force:
        out["refused"] = "the ticks are not in time order"
        return out
    chk = overlap_check(conn, symbol, bars)
    out["overlap"] = chk
    if chk.get("median_gap", 0.0) > MAX_PRICE_GAP and not force:
        out["refused"] = (
            f"prices differ from the stored bars by {chk['median_gap']} USD on {chk['minutes']} "
            "shared minutes: another instrument, or the file's clock is not UTC"
        )
        return out
    rows = [
        (symbol, 60, int(r.time), *(float(getattr(r, c)) for c in _COLS[:-1]), int(r.ticks), SOURCE)
        for r in bars.itertuples(index=False)
    ]
    before = conn.total_changes
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO bars(symbol, seconds, time_s, bid_open, bid_high, bid_low, "
            "bid_close, ask_open, ask_high, ask_low, ask_close, ticks, source) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            rows,
        )
    out["added"] = conn.total_changes - before
    return out


def coverage(conn: sqlite3.Connection, symbol: str) -> dict[str, Any]:
    """What the history database holds: range, bars per month and source, the longest holes."""
    rows = conn.execute(
        "SELECT time_s, source FROM bars WHERE symbol=? AND seconds=60 ORDER BY time_s", (symbol,)
    ).fetchall()
    if not rows:
        return {"bars": 0}
    t = np.array([r[0] for r in rows], dtype="int64")
    months: dict[str, int] = {}
    sources: dict[str, int] = {}
    for s, src in rows:
        m = datetime.fromtimestamp(s, UTC).strftime("%Y-%m")
        months[m] = months.get(m, 0) + 1
        sources[src] = sources.get(src, 0) + 1
    gap = np.diff(t)
    holes = [
        {
            "from": _day(int(t[i])),
            "to": _day(int(t[i + 1])),
            "days": round(float(gap[i]) / 86400, 1),
        }
        for i in np.argsort(-gap)[:5]
        if gap[i] > 4 * 86400  # longer than any weekend or holiday
    ]
    return {
        "bars": len(rows),
        "from": _day(int(t[0])),
        "to": _day(int(t[-1])),
        "days": round((int(t[-1]) - int(t[0])) / 86400, 1),
        "months": months,
        "sources": sources,
        "holes": holes,
    }


def import_all(
    conn: sqlite3.Connection,
    symbol: str,
    files: list[Path],
    *,
    force: bool = False,
    log: Callable[[str], None] = lambda _m: None,
) -> list[dict[str, Any]]:
    out = []
    for f in files:
        log(f"reading {f.name} ...")
        try:
            r = import_file(conn, symbol, f, force=force)
        except Exception as e:  # noqa: BLE001 - one bad file must not stop the others
            r = {"file": f.name, "added": 0, "refused": f"{type(e).__name__}: {e}"[:200]}
        out.append(r)
        if r.get("refused"):
            log(f"  REFUSED: {r['refused']}")
        else:
            log(
                f"  {r['from']} to {r['to']}: {r['ticks']} ticks, {r['bars']} bars, "
                f"{r['added']} new, median spread {r['median_spread']}"
                + (
                    f", matches stored bars within {r['overlap']['median_gap']} USD"
                    if "median_gap" in r.get("overlap", {})
                    else ""
                )
            )
    return out
