"""Outside data for the lab's trained score: the dollar, real yields and futures positioning (D-094).

The trained score (D-093) saw only gold's own price. This module stores three outside series in the
lab's history database and turns them into columns the model can learn from:

  * `eurusd`   the dollar, minute by minute (EURUSD mid from Exness tick files; the euro is the
               largest part of the dollar index, and gold is priced in dollars)
  * `ry10`     the 10-year US real yield, daily (US Treasury)
  * `cot_mm`   managed-money net position in COMEX gold futures as a share of open interest, and
    `cot_oi`   that open interest, weekly (CFTC disaggregated report)

Nothing here may look ahead, so every stored value carries the moment it became *known*, not the
day it describes: a EURUSD minute at its close, a yield at 00:00 UTC of the next day, a positioning
report six days after its Tuesday (it is published on the Friday; six days leaves room for a
holiday week). A bar only ever sees values known by its own close. A report delayed longer than
that (a government shutdown) would be seen early; that is a known limit of this module.

Every column is built so that 0 means "nothing known or nothing happening": a bar without outside
data keeps a score instead of losing it.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

GOLD_CODE = "088691"  # CFTC contract market code of COMEX gold
EUR_STALE_S = 300  # a EURUSD price older than this is not used
YIELD_DELAY_S = 86400  # a day's yield counts as known from the next UTC midnight
COT_DELAY_S = 6 * 86400  # a Tuesday report counts as known from the following Monday

FEATURES = (
    "eur_ret60", "eur_ret240", "eur_ret1440",
    "ry_chg1", "ry_chg5", "ry_chg20",
    "cot_mm_dev", "cot_mm_chg1", "cot_mm_chg4", "cot_oi_chg1", "cot_oi_chg4",
)  # fmt: skip

SOURCE: str | None = None  # the history database the columns are read from; set by the lab


def ensure(conn: sqlite3.Connection) -> None:
    conn.execute(
        "CREATE TABLE IF NOT EXISTS macro_series (name TEXT NOT NULL, known_s INTEGER NOT NULL, "
        "value REAL NOT NULL, PRIMARY KEY (name, known_s)) WITHOUT ROWID"
    )


def _store(conn: sqlite3.Connection, name: str, rows: list[tuple[int, float]]) -> int:
    ensure(conn)
    before = conn.total_changes
    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO macro_series(name, known_s, value) VALUES (?,?,?)",
            [(name, int(t), float(v)) for t, v in rows if np.isfinite(v)],
        )
    return conn.total_changes - before


def _midnight(day: datetime) -> int:
    return int(day.replace(tzinfo=UTC).timestamp())


# ------------------------------------------------------------------ imports
def import_eurusd(conn: sqlite3.Connection, path: Path) -> dict[str, Any]:
    """Add the 1-minute EURUSD closes of one Exness tick file."""
    from goldtrader.data.exness_csv import minute_bars_from_file

    rep = minute_bars_from_file(path)
    out: dict[str, Any] = {"file": path.name, "series": "eurusd", "rows": int(len(rep.bars))}
    if rep.symbols and not any(s.upper().startswith("EURUSD") for s in rep.symbols):
        out["refused"] = f"the file is for {', '.join(rep.symbols)}, not EURUSD"
    elif rep.out_of_order_chunks:
        out["refused"] = "the ticks are not in time order"
    elif not len(rep.bars):
        out["refused"] = "no usable ticks in the file"
    else:
        b = rep.bars
        mid = (b["bid_close"].to_numpy() + b["ask_close"].to_numpy()) / 2.0
        known = b["time"].to_numpy(dtype=np.int64) + 60  # a minute is known at its close
        out["added"] = _store(conn, "eurusd", list(zip(known.tolist(), mid.tolist(), strict=True)))
    return out


def import_real_yields(conn: sqlite3.Connection, path: Path) -> dict[str, Any]:
    """Add the 10-year real yield from a US Treasury "daily real yield curve rates" CSV."""
    out: dict[str, Any] = {"file": path.name, "series": "ry10"}
    with path.open(newline="", encoding="utf-8-sig") as fh:
        rows = list(csv.DictReader(fh))
    if not rows or "Date" not in rows[0] or "10 YR" not in rows[0]:
        out["refused"] = "not a Treasury real-yield file (needs the columns Date and 10 YR)"
        return out
    got = []
    for r in rows:
        try:
            day = datetime.strptime(r["Date"].strip(), "%m/%d/%Y")  # noqa: DTZ007 - made UTC below
            got.append((_midnight(day) + YIELD_DELAY_S, float(r["10 YR"])))
        except (ValueError, TypeError):
            continue
    out["rows"], out["added"] = len(got), _store(conn, "ry10", got)
    return out


def import_cot(conn: sqlite3.Connection, path: Path) -> dict[str, Any]:
    """Add gold's weekly positioning from a CFTC disaggregated futures-only yearly file."""
    out: dict[str, Any] = {"file": path.name, "series": "cot_mm, cot_oi"}
    if path.suffix.lower() == ".zip":
        with zipfile.ZipFile(path) as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".txt")]
            if not names:
                out["refused"] = "the archive holds no .txt report"
                return out
            text = zf.read(names[0]).decode("latin-1")
    else:
        text = path.read_text(encoding="latin-1")
    need = ("CFTC_Contract_Market_Code", "Report_Date_as_YYYY-MM-DD", "Open_Interest_All",
            "M_Money_Positions_Long_All", "M_Money_Positions_Short_All")  # fmt: skip
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or any(c not in reader.fieldnames for c in need):
        out["refused"] = "not a CFTC disaggregated futures-only file"
        return out
    mm, oi = [], []
    for r in reader:
        if r[need[0]].strip() != GOLD_CODE:
            continue
        try:
            day = datetime.strptime(r[need[1]].strip(), "%Y-%m-%d")  # noqa: DTZ007 - made UTC below
            total = float(r[need[2]])
            net = float(r[need[3]]) - float(r[need[4]])
        except (ValueError, TypeError):
            continue
        if total > 0:
            known = _midnight(day) + COT_DELAY_S
            mm.append((known, net / total))
            oi.append((known, total))
    out["rows"] = len(mm)
    out["added"] = _store(conn, "cot_mm", mm) + _store(conn, "cot_oi", oi)
    return out


def import_path(conn: sqlite3.Connection, path: Path) -> dict[str, Any]:
    """Add one file, told apart by its name: an Exness EURUSD tick file, a CFTC yearly report or a
    Treasury real-yield CSV."""
    name = path.name.lower()
    try:
        if "eurusd" in name:
            return import_eurusd(conn, path)
        if "disagg" in name:
            return import_cot(conn, path)
        if name.endswith(".csv"):
            return import_real_yields(conn, path)
    except Exception as e:  # noqa: BLE001 - one bad file must not stop the others
        return {"file": path.name, "refused": f"{type(e).__name__}: {e}"[:200]}
    return {"file": path.name, "refused": "not a file this command knows"}


def coverage(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    ensure(conn)
    return {
        name: {"values": n, "from": lo, "to": hi}
        for name, n, lo, hi in conn.execute(
            "SELECT name, COUNT(*), MIN(known_s), MAX(known_s) FROM macro_series GROUP BY name"
        )
    }


# ------------------------------------------------------------------ columns
def _series(conn: sqlite3.Connection, name: str) -> tuple[np.ndarray, np.ndarray]:
    rows = conn.execute(
        "SELECT known_s, value FROM macro_series WHERE name=? ORDER BY known_s", (name,)
    ).fetchall()
    return (
        np.array([r[0] for r in rows], dtype=np.int64),
        np.array([r[1] for r in rows], dtype=float),
    )


def _latest(known: np.ndarray, values: np.ndarray, at: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """For each moment in `at`: the newest value known by then (NaN if none) and its age."""
    out = np.full(len(at), np.nan)
    age = np.full(len(at), np.inf)
    if len(known):
        i = np.searchsorted(known, at, side="right") - 1
        ok = i >= 0
        out[ok] = values[i[ok]]
        age[ok] = at[ok] - known[i[ok]]
    return out, age


def _steps(known: np.ndarray, values: np.ndarray, at: np.ndarray, lag: int) -> np.ndarray:
    """The newest known value minus the one `lag` releases before it, seen from each moment."""
    if len(known) <= lag:
        return np.full(len(at), np.nan)
    change = np.full(len(values), np.nan)
    change[lag:] = values[lag:] - values[:-lag]
    return _latest(known, change, at)[0]


def columns(df: pd.DataFrame, db: str | None = None) -> pd.DataFrame:
    """One row per bar of `df`, one column per name in FEATURES, built only from values known by
    that bar's close. All zeros when there is no history database or no outside data."""
    out = pd.DataFrame(0.0, index=df.index, columns=list(FEATURES))
    path = db or SOURCE
    if path is None or not len(df) or not Path(path).exists():
        return out
    conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
    try:
        have = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='macro_series'"
        ).fetchone()
        if not have:
            return out
        data = {n: _series(conn, n) for n in ("eurusd", "ry10", "cot_mm", "cot_oi")}
    finally:
        conn.close()
    at = df["time"].to_numpy(dtype=np.int64) + 60  # the bar's close

    eur, age = _latest(*data["eurusd"], at)
    with np.errstate(invalid="ignore", divide="ignore"):
        log_eur = pd.Series(np.where(age <= EUR_STALE_S, np.log(eur), np.nan), index=df.index)
    sd = log_eur.diff().rolling(1440, min_periods=720).std()
    for n in (60, 240, 1440):  # the dollar's move in units of its own usual move over that time
        out[f"eur_ret{n}"] = (log_eur - log_eur.shift(n)) / (sd * np.sqrt(n)).where(sd > 0)

    for lag in (1, 5, 20):  # percentage points over that many trading days
        out[f"ry_chg{lag}"] = _steps(*data["ry10"], at, lag)

    known, mm = data["cot_mm"]
    usual = pd.Series(mm).rolling(26, min_periods=8).mean().shift(1).to_numpy()
    out["cot_mm_dev"] = _latest(known, mm - usual, at)[0]  # against its own last half year
    out["cot_mm_chg1"] = _steps(known, mm, at, 1)
    out["cot_mm_chg4"] = _steps(known, mm, at, 4)
    known, oi = data["cot_oi"]
    log_oi = np.log(oi) if len(oi) else oi
    out["cot_oi_chg1"] = _steps(known, log_oi, at, 1)
    out["cot_oi_chg4"] = _steps(known, log_oi, at, 4)

    return out.replace([np.inf, -np.inf], np.nan).fillna(0.0).clip(-10.0, 10.0)[list(FEATURES)]
