"""The free book (2026-12-02): the Head trader's calls that are kept on paper only.

The demo account holds one position and its loss limits protect the proven and the practice
book, so a free call is not sent to the broker. It is written down with its entry, stop and
target and resolved on the stored 1-minute candles with the same rules as the setup tester: a
long is entered at the ask and closed on the bid, a short the other way; when the stop and the
target are inside one candle the stop is taken; after `MAX_HOLD_MIN` it is closed at the price.

Known limits, both in the trade's favour: the rest of the minute in which it was entered is not
seen, and a stop is filled at its own price even when the market jumped through it. Read the
free book's record as a little better than a real one would be.
"""

from __future__ import annotations

import sqlite3
from typing import Any

MAX_HOLD_MIN = 480
MAX_OPEN = 1


def open_count(conn: sqlite3.Connection, agent: str) -> int:
    return int(
        conn.execute(
            "SELECT COUNT(*) FROM paper_trades WHERE agent=? AND closed_ms IS NULL", (agent,)
        ).fetchone()[0]
    )


def open_trade(
    conn: sqlite3.Connection,
    agent: str,
    now_ms: int,
    side: str,
    entry: float,
    stop: float,
    target: float,
    thesis: str,
) -> tuple[int | None, str | None]:
    """Write a paper trade down. Returns (id, None) or (None, why not)."""
    sign = 1 if side == "long" else -1
    if (entry - stop) * sign <= 0 or (target - entry) * sign <= 0:
        return None, f"stop_or_target_on_the_wrong_side_of_{entry:.2f}"
    if open_count(conn, agent) >= MAX_OPEN:
        return None, "a_paper_trade_is_already_open"
    cur = conn.execute(
        "INSERT INTO paper_trades(agent, opened_ms, side, entry, stop, target, thesis) "
        "VALUES (?,?,?,?,?,?,?)",
        (agent, now_ms, side, float(entry), float(stop), float(target), thesis[:600]),
    )
    return int(cur.lastrowid), None


def resolve(conn: sqlite3.Connection, symbol: str, now_ms: int) -> list[dict[str, Any]]:
    """Close every open paper trade whose stop, target or time limit the stored candles have
    reached. Returns what was closed."""
    done = []
    rows = conn.execute(
        "SELECT id, agent, opened_ms, side, entry, stop, target FROM paper_trades "
        "WHERE closed_ms IS NULL"
    ).fetchall()
    for tid, agent, opened_ms, side, entry, stop, target in rows:
        long = side == "long"
        dist = abs(float(entry) - float(stop))
        if not dist > 0:
            continue
        # only candles that began after the entry: the entry candle's range came before it
        start_s = int(opened_ms) // 1000 // 60 * 60 + 60
        limit_s = int(opened_ms) // 1000 + MAX_HOLD_MIN * 60
        exit_price, reason, exit_s = None, None, None
        last = None
        for t, bh, bl, bc, ah, al, ac in conn.execute(
            "SELECT time_s, bid_high, bid_low, bid_close, ask_high, ask_low, ask_close FROM bars "
            "WHERE symbol=? AND seconds=60 AND time_s >= ? AND time_s + 60 <= ? ORDER BY time_s",
            (symbol, start_s, now_ms // 1000),
        ):
            last = (t, bc, ac)
            hit_stop = bl <= stop if long else ah >= stop
            hit_target = bh >= target if long else al <= target
            if hit_stop:
                exit_price, reason, exit_s = float(stop), "stop", t + 60
                break
            if hit_target:
                exit_price, reason, exit_s = float(target), "target", t + 60
                break
            if t + 60 >= limit_s:
                exit_price, reason, exit_s = float(bc if long else ac), "time", t + 60
                break
        if exit_price is None and now_ms // 1000 >= limit_s + 3600:
            if last is not None:
                # the market shut before the time limit: out at the last candle there was
                exit_price, reason = float(last[1] if long else last[2]), "time"
                exit_s = last[0] + 60
            else:
                # no candle at all since the entry (the market shut, or the feed was down):
                # closed flat, so one dead trade cannot block the book for good
                exit_price, reason, exit_s = float(entry), "no_prices", limit_s
        if exit_price is None:
            continue
        r = (exit_price - float(entry)) * (1 if long else -1) / dist
        conn.execute(
            "UPDATE paper_trades SET closed_ms=?, exit_price=?, r=?, exit_reason=? WHERE id=?",
            (int(exit_s) * 1000, exit_price, round(r, 3), reason, tid),
        )
        done.append({"id": tid, "agent": agent, "side": side, "r": round(r, 3), "reason": reason})
    return done


def record(conn: sqlite3.Connection, agent: str) -> dict[str, Any]:
    n, won, total = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(r > 0), 0), COALESCE(SUM(r), 0) FROM paper_trades "
        "WHERE agent=? AND closed_ms IS NOT NULL",
        (agent,),
    ).fetchone()
    return {"trades": int(n), "won": int(won), "total_r": round(float(total), 2)}
