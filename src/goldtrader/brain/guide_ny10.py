"""The 10:00 New York guide, followed on paper every day (owner: "Yes, on paper", 2026-12-02).

Of the owner's five trading guides this was the only one positive in all three histories
(`research/guides.py`, D-104), and too weakly to count as proven. So it places no order: when
the rule that was tested gives its signal on the live candles, a paper trade is written to
`paper_trades` under the agent `guide_ny10`, with the guide's stop and a target of 2 times the
risk, and is resolved like every paper trade. The rule is the tested one, unchanged, so the live
record can be set beside the backtest. At most one a day. No AI call, no cost.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import UTC, datetime
from types import SimpleNamespace as NS

import numpy as np

from goldtrader.brain import paper
from goldtrader.research import guides

log = logging.getLogger(__name__)

AGENT = "guide_ny10"
LOOKBACK_S = 7 * 86400  # two finished days for the direction, over a weekend
FRESH_S = 180  # a signal older than this was missed (the brain was down): not entered late


def _minutes(conn: sqlite3.Connection, symbol: str, now_s: int) -> NS | None:
    rows = conn.execute(
        "SELECT time_s, bid_open, bid_high, bid_low, bid_close, ask_open, ask_high, ask_low, "
        "ask_close, ticks FROM bars WHERE symbol=? AND seconds=60 AND time_s >= ? "
        "AND time_s + 60 <= ? ORDER BY time_s",
        (symbol, now_s - LOOKBACK_S, now_s),
    ).fetchall()
    if len(rows) < 2000:
        return None
    a = np.array(rows, dtype="float64")
    names = ("bo", "bh", "bl", "bc", "ao", "ah", "al", "ac", "v")
    return NS(t=a[:, 0].astype("int64"), **{k: a[:, i + 1] for i, k in enumerate(names)})


def tick(conn: sqlite3.Connection, symbol: str, now_ms: int) -> str | None:
    """Open today's paper trade when the guide's signal has just closed. Returns what was done,
    or None when there was nothing to do."""
    now_s = now_ms // 1000
    day = now_s // 86400
    t10 = guides.ny_ten_utc(datetime.fromtimestamp(now_s, UTC).date())
    if not t10 <= now_s <= t10 + 4 * 3600 + 120:
        return None
    key = f"guide_ny10:{day}"
    if conn.execute("SELECT 1 FROM company_settings WHERE key=?", (key,)).fetchone():
        return None
    m = _minutes(conn, symbol, now_s)
    if m is None:
        return None
    sig = [s for s in guides.ny10(guides.frames(m)) if m.t[s[0]] // 86400 == day]
    if not sig:
        return None
    i, side, stop = sig[0]
    conn.execute(
        "INSERT OR REPLACE INTO company_settings(key, value_json, at_ms, by) VALUES (?,?,?,?)",
        (key, "true", now_ms, AGENT),
    )
    if now_s - (int(m.t[i]) + 60) > FRESH_S:
        return "the 10:00 New York signal came while the brain was not watching: not entered late"
    entry = float(m.ac[-1] if side > 0 else m.bc[-1])
    risk = (entry - stop) * side
    if not risk > 3 * float(m.ac[-1] - m.bc[-1]):
        return "the 10:00 New York signal came with a stop inside 3 spreads: not taken"
    target = entry + side * guides.TARGET_R * risk
    name = "long" if side > 0 else "short"
    tid, why = paper.open_trade(
        conn,
        AGENT,
        now_ms,
        name,
        entry,
        float(stop),
        target,
        "10:00 New York guide: shake-out, gap, entry on the return to the gap (paper only)",
    )
    if tid is None:
        return f"the 10:00 New York paper trade was refused: {why}"
    return (
        f"10:00 New York guide, paper trade #{tid}: {name} from {entry:.2f}, stop {stop:.2f}, "
        f"target {target:.2f}"
    )
