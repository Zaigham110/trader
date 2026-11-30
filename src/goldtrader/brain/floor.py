"""Small things the desks of the trading floor share (steps 2 and 3 of D-098).

Plain SQL on the brain's database and nothing else, so any module may import this: the Head
trader, the Researcher, the meeting, the decision cycle and the brain service. Every read is
guarded: on an older database without these tables the answer is simply "nothing".
"""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from typing import Any

HEAD = "head_trader"
ASKS_PER_DAY = 3  # questions to the Researcher: each one costs up to an hour of backtests
ASKS_WAITING = 2
MEETING_GAP_MS = 12 * 3_600_000  # a called meeting at most this often
MAX_NOTES = 30  # active notes the Head trader may keep
LOSSES_FOR_A_MEETING = 3
LOSSES_REASON = "three losses in a row"


def losing_streak(conn: sqlite3.Connection) -> int | None:
    """When the Head trader's last three closed trades all lost and the newest of them closed
    after the last meeting started (any kind): the moment that newest loss closed. Else None.
    The gateway's own count of losses in a row cannot be used: it is reset when it pauses."""
    try:
        last = conn.execute(
            "SELECT net_pnl, exit_ms FROM trades WHERE bundle_id=? ORDER BY exit_ms DESC LIMIT ?",
            (HEAD, LOSSES_FOR_A_MEETING),
        ).fetchall()
        met = conn.execute("SELECT MAX(started_ms) FROM meetings").fetchone()[0]
    except sqlite3.Error:
        return None
    if len(last) < LOSSES_FOR_A_MEETING or any(float(r[0]) >= 0 for r in last):
        return None
    newest = int(last[0][1])
    return newest if met is None or newest > int(met) else None


def ask_after_losses(conn: sqlite3.Connection, now_ms: int) -> bool:
    """Ask for a floor meeting once for a losing streak (see `losing_streak`). True when a
    request was written. A streak already asked for is not asked for again."""
    newest = losing_streak(conn)
    if newest is None:
        return False
    try:
        asked = conn.execute(
            "SELECT 1 FROM meeting_requests WHERE status='queued' OR created_ms >= ? LIMIT 1",
            (newest,),
        ).fetchone()
        if asked is not None:
            return False
        conn.execute(
            "INSERT INTO meeting_requests(created_ms, asked_by, reason) VALUES (?,?,?)",
            (now_ms, "brain", LOSSES_REASON),
        )
    except sqlite3.Error:
        return False
    return True


def _clean(text: Any, n: int) -> str:
    return " ".join(str(text).split())[:n]


def queue_question(
    conn: sqlite3.Connection, now_ms: int, asked_by: str, question: str
) -> dict[str, Any]:
    """Put a question to the Researcher, within the limits that hold for everyone who asks: at
    most three in 24 hours and two waiting. Returns {"status": "asked", "id"} or a refusal that
    says why."""
    try:
        day = conn.execute(
            "SELECT COUNT(*) FROM research_requests WHERE created_ms > ? "
            "AND asked_by != 'researcher'",  # its own ideas do not use up the askers' share
            (now_ms - 86_400_000,),
        ).fetchone()[0]
        waiting = conn.execute(
            "SELECT COUNT(*) FROM research_requests WHERE status IN ('queued', 'running')"
        ).fetchone()[0]
    except sqlite3.Error:  # an older database without the table
        return {"status": "refused", "error": "the Researcher is not set up on this database"}
    if day >= ASKS_PER_DAY:
        return {
            "status": "refused",
            "error": f"{day} questions were asked in the last 24 hours (at most {ASKS_PER_DAY})",
        }
    if waiting >= ASKS_WAITING:
        return {
            "status": "refused",
            "error": f"{waiting} questions are still waiting for an answer; wait for those",
        }
    cur = conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (now_ms, asked_by, _clean(question, 600)),
    )
    return {"status": "asked", "id": cur.lastrowid}


def request_meeting(
    conn: sqlite3.Connection, now_ms: int, asked_by: str, reason: str
) -> dict[str, Any]:
    """Ask for a floor meeting. Refused when one was asked for in the last 12 hours."""
    try:
        last = conn.execute("SELECT MAX(created_ms) FROM meeting_requests").fetchone()[0]
    except sqlite3.Error:
        return {"status": "refused", "error": "floor meetings are not set up on this database"}
    if last is not None and now_ms - int(last) < MEETING_GAP_MS:
        hours = (now_ms - int(last)) / 3_600_000
        return {
            "status": "refused",
            "error": f"a meeting was asked for {hours:.0f} h ago; at most one in 12 hours",
        }
    cur = conn.execute(
        "INSERT INTO meeting_requests(created_ms, asked_by, reason) VALUES (?,?,?)",
        (now_ms, asked_by, _clean(reason, 400)),
    )
    return {"status": "asked", "id": cur.lastrowid}


def active_guidance(conn: sqlite3.Connection, agent: str) -> str:
    """What the Head trader told this agent at a floor meeting, or "" when nothing stands."""
    try:
        row = conn.execute(
            "SELECT text FROM agent_guidance WHERE agent=? AND active=1 ORDER BY id DESC LIMIT 1",
            (agent,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    return str(row[0]) if row else ""


def guidance_line(conn: sqlite3.Connection, agent: str) -> str:
    """The sentence an agent is shown, or ""."""
    text = active_guidance(conn, agent)
    return f"Guidance from the Head trader (last floor meeting): {text}" if text else ""


def last_meeting_lines(conn: sqlite3.Connection, agent: str = HEAD) -> str:
    """For the Head trader's own message: the last finished meeting's summary and date, its own
    guidance and its score with the Coach's reason. "- none yet" before the first meeting."""
    try:
        m = conn.execute(
            "SELECT id, finished_ms, kind, summary FROM meetings WHERE status='done' "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if m is None:
            return "- none yet"
        score = conn.execute(
            "SELECT score, why FROM agent_scores WHERE agent=? AND meeting_id=? "
            "ORDER BY id DESC LIMIT 1",
            (agent, m[0]),
        ).fetchone()
    except sqlite3.Error:
        return "- none yet"
    when = datetime.fromtimestamp(float(m[1] or 0) / 1000.0, UTC).strftime("%Y-%m-%d %H:%M UTC")
    lines = [f"- {when} ({m[2]}): {_clean(m[3] or '', 600)}"]
    text = active_guidance(conn, agent)
    if text:
        lines.append(f"- What you set yourself to do: {text}")
    if score is not None:
        lines.append(f"- The Coach scored you {score[0]} of 5: {_clean(score[1], 300)}")
    return "\n".join(lines)
