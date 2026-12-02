"""Gold 1-minute bars 2009 to 2020 from histdata.com, as a second unseen test for the factory.

The owner approved the download on 2026-12-02 (12 yearly zips, 43 MB, `state/histdata_xauusd`).
What these prices are and are not:

- another provider's **bid** prices, not our broker's. The ask is made here by adding a fixed
  share of the price (`SPREAD_FRAC`, a little above the median spread of our own broker since
  2024), so the cost is an assumption, not a record;
- times are fixed EST (UTC-5, no summer time), read as the start of the minute;
- no tick count: `ticks` is 0.

So they are never searched and never the reason a setup is traded. A setup that already passed on
our own broker's prices must not lose on them; that is all they decide.
"""

from __future__ import annotations

import csv
import io
import sqlite3
import zipfile
from calendar import timegm
from pathlib import Path

SOURCE = "histdata_bid"
SPREAD_FRAC = 7e-5  # our broker since 2024: median 5.9e-5, upper quartile 6.9e-5 of the price
EST_TO_UTC_S = 5 * 3600

_SCHEMA = """CREATE TABLE IF NOT EXISTS bars (
  symbol TEXT NOT NULL, seconds INTEGER NOT NULL, time_s INTEGER NOT NULL,
  bid_open REAL NOT NULL, bid_high REAL NOT NULL, bid_low REAL NOT NULL, bid_close REAL NOT NULL,
  ask_open REAL NOT NULL, ask_high REAL NOT NULL, ask_low REAL NOT NULL, ask_close REAL NOT NULL,
  ticks INTEGER NOT NULL, source TEXT NOT NULL,
  PRIMARY KEY (symbol, seconds, time_s)) WITHOUT ROWID"""


def parse_time(stamp: str) -> int:
    """'20090315 170000' in fixed EST -> epoch seconds UTC."""
    d, t = stamp.split()
    return (
        timegm((int(d[:4]), int(d[4:6]), int(d[6:8]), int(t[:2]), int(t[2:4]), int(t[4:6])))
        + EST_TO_UTC_S
    )


def rows(text: io.TextIOBase, symbol: str, spread_frac: float = SPREAD_FRAC):
    """Bars-table rows from one histdata CSV. A line that does not parse, or whose prices are not
    a candle (high under low, a price of zero), is skipped."""
    for line in csv.reader(text, delimiter=";"):
        try:
            t = parse_time(line[0])
            o, h, lo, c = (float(x) for x in line[1:5])
        except (ValueError, IndexError):
            continue
        if not (lo > 0 and h >= max(o, c) and lo <= min(o, c)):
            continue
        s = c * spread_frac
        yield (symbol, 60, t, o, h, lo, c, o + s, h + s, lo + s, c + s, 0, SOURCE)


def import_folder(folder: str | Path, out_db: str | Path, symbol: str) -> dict[str, int]:
    """Read every zip in `folder` into `out_db` (made if absent). Returns bars per file."""
    conn = sqlite3.connect(str(out_db))
    conn.execute(_SCHEMA)
    done: dict[str, int] = {}
    try:
        for z in sorted(Path(folder).glob("*.zip")):
            n = 0
            with zipfile.ZipFile(z) as zf:
                for name in zf.namelist():
                    if not name.lower().endswith(".csv"):
                        continue
                    with zf.open(name) as raw:
                        batch = list(rows(io.TextIOWrapper(raw, encoding="ascii"), symbol))
                    conn.executemany(
                        "INSERT OR REPLACE INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", batch
                    )
                    n += len(batch)
            conn.commit()
            done[z.name] = n
    finally:
        conn.close()
    return done
