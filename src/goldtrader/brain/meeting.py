"""The floor meeting and the Coach (step 3 of D-098).

The Head trader holds a meeting with the agents. It runs in its OWN process
(`goldctl floor-meeting`), never inside the brain loop, and goes like this:

    1 the pack      code measures what every desk did in the period (`build_pack`)
    2 reports       the Researcher, the Reviewer and the News desk each say in a few lines what
                    they did, what went wrong and one suggestion; the Risk desk's is written by code
    3 the Coach     scores every agent on the measured facts and advises the Head trader
    4 the chair     the Head trader reads it all and decides: a plan, guidance for the agents,
                    questions for the Researcher, notes and skills to retire
    5 the record    code applies the decisions (all of them or none), stores the minutes and
                    tells the owner

Every model step has a fallback in code, so a meeting always finishes, and a meeting that does
not end 'done' tells the owner why. Nothing here can place an order, change config or touch a
limit: the decisions are notes, guidance text and research questions. No circuit breaker
(`breaker=None`); the shared budget and a daily cap bound it.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from goldtrader.brain.floor import HEAD, MAX_NOTES, active_guidance, queue_question
from goldtrader.contracts import Strict
from goldtrader.llm.budget import Budget, day_start_ms
from goldtrader.llm.prompts import register
from goldtrader.llm.runtime import AgentSpec, run_agent

log = logging.getLogger(__name__)

REPORT_AGENT, COACH, CHAIR = "meeting_report", "coach", "head_trader_chair"
MEETING_AGENTS = (REPORT_AGENT, COACH, CHAIR)
ASKED_BY = "floor_meeting"  # who a question decided at the meeting is asked by
DAILY_USD = 0.60  # all meetings of one UTC day together
RUNNING_MS = 30 * 60_000  # a meeting still 'running' after this did not finish
PERIOD_MAX_MS = 7 * 86_400_000
KINDS = ("daily", "weekly", "called")
BENCHMARK = "paper_flip_wide"  # the rule that traded before the Head trader, kept on paper
PLAN_PREFIX = "Meeting plan: "
BUDGET_SUMMARY = "meeting budget used for today"
SHARED_BUDGET_SUMMARY = "the AI budget for today is used up"
NO_WORK = "Nothing to report: no work in this period."
NO_REPORT = "No report (the model call failed)."
# what is kept of each free text: a longer one is cut, never refused
SAID, SHORT, LONG = 500, 300, 600

# who reports with a model call, who may be given guidance, and what each is called
REPORTERS = ("researcher", "review", "research")
GUIDED = (HEAD, "researcher", "review", "research")
QUIET = ("daily_brief", "chat")
STOOD_DOWN = ("nightly_review", "strategy_ideas")  # in the pack only when they ran
NAMES = {
    HEAD: "Head trader",
    "researcher": "Researcher",
    "review": "Reviewer",
    "research": "News desk",
    "nightly_review": "Night analyst",
    "strategy_ideas": "Idea desk",
    "daily_brief": "Briefing",
    "chat": "Assistant",
    "gateway": "Risk desk",
    "brain": "Floor manager",
}

REPORT_PROMPT = register(
    "meeting_report.system",
    2,
    "You are one desk of a gold trading floor, speaking at the floor meeting the Head trader "
    "holds. You are told which desk you are and given the measured facts of your own work in "
    "the period, and the guidance the Head trader gave you last time, if any. Say in plain "
    "words, in two or three sentences (under 500 characters): what you did, what went wrong or "
    "was wasted, and whether you followed the guidance. Use the numbers you are given and no "
    "others. Then give at most one suggestion (one sentence, under 300 characters) that would "
    "make your own work more useful to the Head trader, or null. Do not praise yourself, do not "
    "promise results, and never suggest raising a risk limit.\n"
    "Output the Report JSON only.",
)
COACH_PROMPT = register(
    "coach.system",
    3,
    "You are the Coach of a gold (XAUUSD) trading floor on a demo account. Before the Head "
    "trader decides anything at the floor meeting, you score every agent and advise.\n\n"
    "How to judge:\n"
    "- Judge on the measured facts in the pack, not on how a report sounds. A confident report "
    "with poor numbers is poor.\n"
    "- A few trades prove little. With a handful of trades say that the record is too short to "
    "judge, instead of reading a pattern into it.\n"
    "- Costs count: money spent on model calls with nothing to show for it is a fault.\n"
    "- 'Nothing happened' is not a fault for a support desk: a desk with no work in the period "
    "did nothing wrong.\n"
    "- The owner's aim for this demo is an active desk that gathers evidence: one to three "
    "small trades on a normal day with the market open. One wait is a decision. A whole "
    "open-market day of waits, or levels named again and again and not traded when price got "
    "there, is the Head trader's fault to name, on winning and on losing days alike. Advise how "
    "to meet the aim (which setup, which level), never 'be patient'. This is not trading more "
    "to make up a loss: the size and the loss limits stay as they are.\n"
    "- The Head trader answers only for what happened since it took charge (the date is given). "
    "Orders the risk desk lists as 'from others' are not the Head trader's.\n"
    "- Never ask anyone to raise a limit, trade bigger or trade more often to make up a loss.\n\n"
    "Scores are 1 (poor) to 5 (very good), 3 is 'doing its job'. Give one score for the "
    "head_trader always, and one for each other agent that had activity in the period; use the "
    "agent keys exactly as they appear in the pack. `why` cites the numbers, in one or two "
    "sentences (under 300 characters). `weakest` is the key of the agent that most needs the "
    "Head trader's attention, or null. `advice` is up to four concrete things for the Head "
    "trader to tell an agent (or itself), each under 300 characters. `summary` is the state of "
    "the floor in two or three plain sentences (under 600 characters).\n"
    "Output the CoachReview JSON only.",
)
CHAIR_PROMPT = register(
    "head_trader_chair.system",
    3,
    "You are the Head trader of a gold (XAUUSD) trading desk on a demo account, chairing the "
    "floor meeting. You decide; the others serve your decisions. You have the measured facts of "
    "the period, each desk's report and the Coach's scores and advice (or a note that the Coach "
    "could not review). You answer only for what happened since you took charge (the date is "
    "given); orders the risk desk lists as 'from others' are not yours.\n\n"
    "Decide, plainly:\n"
    "- `plan`: what you will do until the next meeting, and what you will stop doing, in two to "
    "four sentences (under 600 characters). It replaces your last meeting plan in your notes "
    "and is shown to you at every look, so it must help you act. The owner's aim is one to three "
    "small trades on a normal open-market day, to learn what works: name the setups you will "
    "take and what you will change, and do not write 'stay patient' or 'wait for a clear "
    "setup' as a plan. A lost small trade is the cost of learning, not a reason to trade less.\n"
    "- `guidance`: for an agent that is doing something badly, or could serve you better, one "
    "instruction it can act on, under 300 characters (agents: head_trader, researcher, review, "
    "research). It replaces that agent's earlier guidance and is shown to it every time it "
    "works. Give none where none is needed.\n"
    "- `questions`: up to two setups for the Researcher to test on history, described in words. "
    "Only what you would trade if it held.\n"
    "- `retire_notes`, `retire_skills`: numbers of your own notes and of the tested skills you "
    "were shown that the period proved wrong.\n"
    "- `summary`: what the meeting found and decided, for the owner, in two or three sentences "
    "(under 600 characters).\n\n"
    "Be honest about your own record: you are scored too. A few trades prove little. You cannot "
    "change a risk limit and must not ask for it.\n"
    "Output the Decisions JSON only.",
)


# Free text has a minimum and no maximum: a text that runs long is cut where it is stored or
# shown, never sent back, so a wordy answer cannot cost the meeting.
class Report(Strict):
    said: str = Field(min_length=20)
    suggestion: str | None = None


class Score(Strict):
    agent: str = Field(min_length=2)
    score: int = Field(ge=1, le=5)
    why: str = Field(min_length=20)


class Advice(Strict):
    agent: str = Field(min_length=2)
    text: str = Field(min_length=20)


class CoachReview(Strict):
    scores: list[Score] = Field(max_length=12)
    weakest: str | None = None
    advice: list[Advice] = Field(max_length=4)
    summary: str = Field(min_length=20)


class Decisions(Strict):
    plan: str = Field(min_length=20)
    guidance: list[Advice] = Field(max_length=4)
    questions: list[str] = Field(max_length=2)
    retire_notes: list[int] = Field(max_length=30)
    retire_skills: list[int] = Field(max_length=30)
    summary: str = Field(min_length=20)


def _clean(text: Any, n: int) -> str:
    return " ".join(str(text).split())[:n]


def _date(ms: int | float) -> str:
    return datetime.fromtimestamp(float(ms) / 1000.0, UTC).strftime("%Y-%m-%d %H:%M UTC")


# ------------------------------------------------------------------ 1. the pack (code only)
def _has(conn: Any, table: str) -> bool:
    q = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
    return conn.execute(q, (table,)).fetchone() is not None


def _n(conn: Any, sql: str, args: tuple = ()) -> int:
    return int(conn.execute(sql, args).fetchone()[0] or 0)


def _runs_cost(conn: Any, agent: str, since: int) -> tuple[int, float]:
    runs = cost = 0
    if _has(conn, "agent_runs"):
        runs = _n(
            conn,
            "SELECT COUNT(*) FROM agent_runs WHERE agent=? AND started_ms >= ?",
            (agent, since),
        )
    if _has(conn, "llm_calls"):
        cost = conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE agent=? AND created_ms >= ?",
            (agent, since),
        ).fetchone()[0]
    return runs, round(float(cost or 0.0), 4)


def _trades(conn: Any, table: str, where: str, args: tuple) -> dict[str, Any]:
    n, wins, net, sum_r = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(net_pnl > 0), 0), COALESCE(SUM(net_pnl), 0), "
        f"COALESCE(SUM(r_multiple), 0) FROM {table} WHERE {where}",  # noqa: S608 - fixed text
        args,
    ).fetchone()
    return {
        "trades": int(n),
        "won": int(wins),
        "net_usd": round(float(net), 2),
        "total_r": round(float(sum_r), 2),
    }


def in_charge_since(conn: Any) -> int | None:
    """The Head trader's first run: nothing before it is the Head trader's doing."""
    if not _has(conn, "agent_runs"):
        return None
    first = conn.execute("SELECT MIN(started_ms) FROM agent_runs WHERE agent=?", (HEAD,)).fetchone()
    return int(first[0]) if first and first[0] is not None else None


def _scoreboard(conn: Any, since: int | None) -> dict[str, Any]:
    """The Head trader's closed trades against the rule that traded before it (on paper, same
    lot), both from the Head trader's first run. Doing nothing is the third line: zero."""
    if since is None:
        return {"since_ms": None}
    out: dict[str, Any] = {"since_ms": int(since), "doing_nothing_usd": 0.0}
    out["head_trader"] = _trades(conn, "trades", "bundle_id=? AND entry_ms >= ?", (HEAD, since))
    if _has(conn, "shadow_trades"):
        out["the_old_rule_on_paper"] = _trades(
            conn,
            "shadow_trades",
            "bundle_id=? AND entry_ms >= ? AND exit_ms IS NOT NULL",
            (BENCHMARK, since),
        )
    return out


def _head_facts(conn: Any, since: int) -> dict[str, Any]:
    runs, cost = _runs_cost(conn, HEAD, since)
    by_action: dict[str, int] = {}
    refused: dict[str, int] = {}
    sent = executed = 0
    if _has(conn, "proposals"):
        for action, status, reason, n in conn.execute(
            "SELECT action, gate_status, gate_reason, COUNT(*) FROM proposals "
            "WHERE bot=? AND created_ms >= ? GROUP BY action, gate_status, gate_reason",
            (HEAD, since),
        ):
            by_action[action] = by_action.get(action, 0) + int(n)
            if action == "wait":
                continue
            if status == "sent":
                sent += int(n)
                if reason == "executed":
                    executed += int(n)
                    continue
            key = _clean(reason or status or "unknown", 80)
            refused[key] = refused.get(key, 0) + int(n)
    out: dict[str, Any] = {
        "runs": runs,
        "decisions_by_action": by_action,
        "orders_sent": sent,
        "orders_executed": executed,
        "orders_refused_by_reason": refused,
        "closed_trades": _trades(conn, "trades", "bundle_id=? AND exit_ms >= ?", (HEAD, since)),
        "alarms_set": 0,
        "alarms_fired": 0,
        "notes_written": 0,
        "questions_asked": 0,
        "cost_usd": cost,
    }
    if _has(conn, "agent_alarms"):
        out["alarms_set"] = _n(
            conn,
            "SELECT COUNT(*) FROM agent_alarms WHERE agent=? AND created_ms >= ?",
            (HEAD, since),
        )
        out["alarms_fired"] = _n(
            conn, "SELECT COUNT(*) FROM agent_alarms WHERE agent=? AND fired_ms >= ?", (HEAD, since)
        )
    if _has(conn, "agent_notes"):
        out["notes_written"] = _n(
            conn,
            "SELECT COUNT(*) FROM agent_notes WHERE agent=? AND created_ms >= ?",
            (HEAD, since),
        )
    if _has(conn, "research_requests"):
        # the ones it asked itself with its tool, not those decided at a meeting
        out["questions_asked"] = _n(
            conn,
            "SELECT COUNT(*) FROM research_requests WHERE asked_by=? AND created_ms >= ?",
            (HEAD, since),
        )
    out["active"] = bool(runs or out["closed_trades"]["trades"])
    return out


def _researcher_facts(conn: Any, since: int) -> dict[str, Any]:
    _runs, cost = _runs_cost(conn, "researcher", since)
    out: dict[str, Any] = {
        "questions_taken": 0,
        "done": 0,
        "failed": 0,
        "rules_tested": 0,
        "positive_in_all_periods": 0,
        "confirmed_on_unseen": 0,
        "held_on_unseen": 0,
        "skills_kept": 0,
        "unseen_uses_in_total": 0,
        "cost_usd": cost,
    }
    if _has(conn, "research_requests"):
        for status, results in conn.execute(
            "SELECT status, results_json FROM research_requests WHERE started_ms >= ?", (since,)
        ):
            out["questions_taken"] += 1
            if status in ("done", "failed"):
                out[status] += 1
            try:
                res = json.loads(results) if results else {}
            except ValueError:
                res = {}
            tests = res.get("tests") if isinstance(res, dict) else None
            for t in tests if isinstance(tests, list) else []:
                out["rules_tested"] += 1
                out["positive_in_all_periods"] += bool(t.get("positive_in_all_periods"))
            unseen = res.get("unseen") if isinstance(res, dict) else None
            if isinstance(unseen, dict):
                out["confirmed_on_unseen"] += 1
                out["held_on_unseen"] += bool(unseen.get("holds"))
    if _has(conn, "skills"):
        out["skills_kept"] = _n(conn, "SELECT COUNT(*) FROM skills WHERE created_ms >= ?", (since,))
    if _has(conn, "unseen_uses"):
        out["unseen_uses_in_total"] = _n(conn, "SELECT COUNT(*) FROM unseen_uses")
    out["active"] = bool(out["questions_taken"])
    return out


def _review_facts(conn: Any, since: int) -> dict[str, Any]:
    runs, cost = _runs_cost(conn, "review", since)
    out = {"runs": runs, "postmortems_written": 0, "lessons_added": 0, "cost_usd": cost}
    if _has(conn, "postmortems"):
        out["postmortems_written"] = _n(
            conn, "SELECT COUNT(*) FROM postmortems WHERE created_ms >= ?", (since,)
        )
    if _has(conn, "lessons"):
        # the Reviewer's own: a lesson that came out of a post-mortem, not one written elsewhere
        out["lessons_added"] = _n(
            conn,
            "SELECT COUNT(*) FROM lessons WHERE created_ms >= ? AND postmortem_id IS NOT NULL",
            (since,),
        )
    out["active"] = bool(runs or out["postmortems_written"])
    return out


def _news_facts(conn: Any, since: int) -> dict[str, Any]:
    runs, cost = _runs_cost(conn, "research", since)
    kept = dropped = 0
    if _has(conn, "agent_runs"):
        for (js,) in conn.execute(
            "SELECT output_json FROM agent_runs WHERE agent='research' AND started_ms >= ? "
            "AND output_json IS NOT NULL",
            (since,),
        ):
            try:
                out = json.loads(js)
            except ValueError:
                continue
            if isinstance(out, dict):
                kept += len(out.get("events") or [])
                dropped += len(out.get("dropped") or [])
    return {
        "runs": runs,
        "events_kept": kept,
        "items_dropped": dropped,
        "cost_usd": cost,
        "active": bool(runs),
    }


def _code_facts(conn: Any, since: int, starts: dict[str, int] | None) -> dict[str, Any]:
    """The risk desk's orders, split by who sent them: the Head trader, or anyone else (the
    owner's commands, the rules that traded before it, paper rules put on the account)."""
    orders = {
        "from_head_trader": {"received": 0, "refused_by_reason": {}},
        "from_others": {"received": 0, "refused_by_reason": {}},
    }
    if _has(conn, "intents"):
        join = (
            "LEFT JOIN proposals p ON p.proposal_id = i.proposal_id"
            if _has(conn, "proposals")
            else ""
        )
        bot = "p.bot" if join else "NULL"
        for who, code, n in conn.execute(
            f"SELECT {bot}, i.risk_code, COUNT(*) FROM intents i {join} "  # noqa: S608 - fixed text
            "WHERE i.created_ms >= ? GROUP BY 1, 2",
            (since,),
        ):
            side = orders["from_head_trader" if who == HEAD else "from_others"]
            side["received"] += int(n)
            if code:
                side["refused_by_reason"][str(code)] = side["refused_by_reason"].get(
                    str(code), 0
                ) + int(n)
    incidents: list[str] = []
    if _has(conn, "incidents"):
        incidents = [
            str(r[0])
            for r in conn.execute(
                "SELECT kind FROM incidents WHERE closed_ms IS NULL ORDER BY id LIMIT 10"
            )
        ]
    out: dict[str, Any] = {"risk_desk_orders": orders, "open_incidents": incidents}
    if starts is not None:  # known only where the processes' exit logs could be read
        out["process_starts"] = starts
    return out


def process_starts(log_dir: str | Path, since_ms: int, now_ms: int) -> dict[str, int] | None:
    """How often the gateway and the brain were started in the period, from their exit logs
    (`<dir>/gateway.exit.log`, `<dir>/brain.exit.log`: one JSON line per start and exit). None
    when neither file can be read: then nothing is claimed about restarts at all."""
    out: dict[str, int] = {}
    for name in ("gateway", "brain"):
        try:
            text = (Path(log_dir) / f"{name}.exit.log").read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            continue
        n = 0
        for line in text.splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if (
                isinstance(row, dict)
                and row.get("event") == "start"
                and isinstance(row.get("ms"), (int, float))
                and since_ms <= row["ms"] <= now_ms
            ):
                n += 1
        out[name] = n
    return out or None


def build_pack(
    conn: Any,
    now_ms: int,
    since_ms: int,
    account: dict[str, Any] | None = None,
    starts: dict[str, int] | None = None,
) -> dict[str, Any]:
    """What every desk did in the period: measured facts only, no opinion. The period never
    starts before the Head trader's first run: what the rules before it did is not this
    meeting's business. Each agent's block carries `active`: whether it did any work.
    `account` is passed through as the caller read it from the gateway (None when it could not
    be reached); `starts` is `process_starts(...)` where the exit logs could be read."""
    first = in_charge_since(conn)
    since = max(int(since_ms), first) if first is not None else int(since_ms)
    since = min(since, int(now_ms))
    agents: dict[str, Any] = {
        HEAD: _head_facts(conn, since),
        "researcher": _researcher_facts(conn, since),
        "review": _review_facts(conn, since),
        "research": _news_facts(conn, since),
    }
    for key in QUIET + STOOD_DOWN:
        runs, cost = _runs_cost(conn, key, since)
        if runs or key in QUIET:
            agents[key] = {"runs": runs, "cost_usd": cost, "active": bool(runs)}
    return {
        "period": {
            "since_ms": since,
            "until_ms": int(now_ms),
            "hours": round((now_ms - since) / 3_600_000, 1),
        },
        "head_trader_in_charge_since_ms": first,
        "account": account,
        "scoreboard": _scoreboard(conn, first),
        "agents": agents,
        "code_desks": _code_facts(conn, since, starts),
    }


def period_start(conn: Any, now_ms: int, kind: str) -> int:
    """A weekly meeting looks at seven days; any other at the time since the last meeting that
    finished, seven days at most. (`build_pack` then never goes back past the Head trader's
    first run.)"""
    floor_ms = now_ms - PERIOD_MAX_MS
    if kind == "weekly":
        return floor_ms
    last = conn.execute(
        "SELECT MAX(finished_ms) FROM meetings WHERE status='done' AND finished_ms <= ?", (now_ms,)
    ).fetchone()[0]
    return max(floor_ms, int(last)) if last is not None else floor_ms


def spent_today(conn: Any, now_ms: int, since_ms: int | None = None) -> float:
    """USD the meeting's three agents cost since UTC midnight (or since `since_ms`)."""
    marks = ",".join("?" * len(MEETING_AGENTS))
    v = conn.execute(
        f"SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE agent IN ({marks}) "  # noqa: S608
        "AND created_ms >= ?",
        (*MEETING_AGENTS, day_start_ms(now_ms) if since_ms is None else since_ms),
    ).fetchone()[0]
    return float(v or 0.0)


def fail_stuck(conn: Any, now_ms: int) -> bool:
    """Mark a meeting that has been 'running' for over half an hour failed. Returns True when a
    meeting is running now (so another must not start)."""
    try:
        stuck = conn.execute(
            "SELECT id, kind FROM meetings WHERE status='running' AND started_ms < ?",
            (now_ms - RUNNING_MS,),
        ).fetchall()
        for mid, kind in stuck:
            conn.execute(
                "UPDATE meetings SET status='failed', finished_ms=?, summary=? WHERE id=?",
                (now_ms, "The meeting did not finish.", mid),
            )
            _warn(conn, now_ms, kind, "its process stopped before the end")
        return conn.execute("SELECT 1 FROM meetings WHERE status='running'").fetchone() is not None
    except sqlite3.Error:  # an older database without the table
        return False


def _warn(conn: Any, now_ms: int, kind: str, why: str) -> None:
    """Tell the owner that a meeting did not finish. Same insert as the other alerts."""
    conn.execute(
        "INSERT INTO alerts(created_ms, severity, kind, message, details_json) "
        "VALUES (?,?,?,?,'{}')",
        (
            now_ms,
            "warning",
            "floor_meeting",
            f"Floor meeting ({kind}) did not finish: {_clean(why, 400)}"[:500],
        ),
    )


def record_failed_start(conn: Any, now_ms: int, kind: str, reason: str, why: str) -> int | None:
    """For the command: the meeting could not even begin (config, provider). It is still on the
    record as failed, and the owner is told. Never raises."""
    try:
        cur = conn.execute(
            "INSERT INTO meetings(started_ms, finished_ms, kind, reason, status, summary) "
            "VALUES (?,?,?,?,'failed',?)",
            (
                now_ms,
                now_ms,
                kind if kind in KINDS else "called",
                _clean(reason, 400),
                _clean(why, LONG),
            ),
        )
        _warn(conn, now_ms, kind, why)
        return int(cur.lastrowid)
    except Exception:  # noqa: BLE001
        log.exception("could not record the meeting that did not start")
        return None


# ------------------------------------------------------------------ the three agents
def _j(v: Any) -> str:
    return json.dumps(v, indent=1, default=str)


def _report_messages(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    text = (
        f"You are the {ctx['name']} (key `{ctx['agent']}`).\n\n"
        f"Your work in the last {ctx['hours']} hours, measured by code:\n{_j(ctx['facts'])}\n\n"
        f"Guidance the Head trader gave you last time: {ctx['guidance'] or 'none'}\n\n"
        "Return the Report JSON."
    )
    return [{"role": "user", "content": text}]


def _opening(ctx: dict[str, Any]) -> str:
    first = ctx["pack"].get("head_trader_in_charge_since_ms")
    charge = (
        f"The Head trader has been in charge since {_date(first)}; nothing before that is its "
        "doing, and the pack starts no earlier.\n\n"
        if first is not None
        else "The Head trader has not run yet.\n\n"
    )
    return (
        f"Floor meeting ({ctx['kind']}). Why it was called: {ctx['reason'] or 'the regular one'}.\n\n"
        + charge
        + f"The pack, measured by code:\n{_j(ctx['pack'])}\n\n"
        f"What each desk reported:\n{_j(ctx['reports'])}\n\n"
    )


def _coach_messages(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    text = (
        _opening(ctx) + f"Guidance that stands from earlier meetings:\n{_j(ctx['guidance'])}\n\n"
        "Return the CoachReview JSON."
    )
    return [{"role": "user", "content": text}]


def _chair_messages(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    coach = _j(ctx["coach"]) if ctx["coach"] else "The Coach could not review this time."
    text = (
        _opening(ctx) + f"The Coach:\n{coach}\n\n"
        f"Guidance that stands from earlier meetings:\n{_j(ctx['guidance'])}\n\n"
        f"Your active notes (number, kind, text):\n{_j(ctx['notes'])}\n\n"
        f"Tested skills in use (number, name):\n{_j(ctx['skills'])}\n\n"
        "Return the Decisions JSON."
    )
    return [{"role": "user", "content": text}]


def _coach_check(out: CoachReview) -> list[str]:
    bad = []
    seen = [s.agent for s in out.scores]
    if HEAD not in seen:
        bad.append("scores must include one for head_trader")
    if len(set(seen)) != len(seen):
        bad.append("one score per agent")
    unknown = sorted(set(seen) - set(NAMES))
    if unknown:
        bad.append(f"unknown agent keys in scores: {unknown}; use the keys of the pack")
    return bad


def specs(cfg: Any) -> dict[str, AgentSpec]:
    fast, std = cfg.llm.tiers["fast"], cfg.llm.tiers["standard"]
    return {
        REPORT_AGENT: AgentSpec(
            name=REPORT_AGENT,
            tier="fast",
            system_prompt=REPORT_PROMPT,
            build_messages=_report_messages,
            output_model=Report,
            timeout_s=60.0,
            max_turns=2,
            max_cost_usd=0.05,
            effort=fast.effort,
            max_tokens=2048,
        ),
        COACH: AgentSpec(
            name=COACH,
            tier="standard",
            system_prompt=COACH_PROMPT,
            build_messages=_coach_messages,
            output_model=CoachReview,
            check=_coach_check,
            timeout_s=180.0,
            max_turns=3,
            max_cost_usd=0.25,
            effort=std.effort,
            max_tokens=4096,
        ),
        CHAIR: AgentSpec(
            name=CHAIR,
            tier="standard",
            system_prompt=CHAIR_PROMPT,
            build_messages=_chair_messages,
            output_model=Decisions,
            timeout_s=180.0,
            max_turns=3,
            max_cost_usd=0.25,
            effort=std.effort,
            max_tokens=4096,
        ),
    }


# ------------------------------------------------------------------ the meeting
def run_meeting(
    cfg: Any,
    conn: Any,
    provider: Any,
    store: Any,
    clock_ms: Callable[[], int],
    *,
    kind: str,
    reason: str = "",
    account: dict[str, Any] | None = None,
    exit_log_dir: str | Path | None = None,
) -> int:
    """Hold one floor meeting and return its id. Never raises: whatever fails, the meeting row
    ends 'done' or 'failed' with a summary that says what happened, and a meeting that did not
    end 'done' tells the owner. `exit_log_dir` is where the processes' exit logs are (the
    instance's state directory); without it nothing is said about restarts."""
    kind = kind if kind in KINDS else "called"
    now = clock_ms()
    mid = int(
        conn.execute(
            "INSERT INTO meetings(started_ms, kind, reason, status) VALUES (?,?,?,'running')",
            (now, kind, _clean(reason, 400)),
        ).lastrowid
    )
    try:
        m = _Meeting(cfg, conn, provider, store, clock_ms, mid, kind, _clean(reason, 400))
        m.hold(account, exit_log_dir)
    except Exception as e:  # noqa: BLE001 - the last resort: `hold` handles its own failures
        log.exception("floor meeting %s broke", mid)
        try:
            conn.execute(
                "UPDATE meetings SET status='failed', finished_ms=?, summary=? "
                "WHERE id=? AND status='running'",
                (clock_ms(), f"The meeting broke ({type(e).__name__}).", mid),
            )
        except Exception:  # noqa: BLE001 - the brain fails it after half an hour
            log.exception("could not mark meeting %s failed", mid)
    return mid


class _Meeting:
    def __init__(
        self,
        cfg: Any,
        conn: Any,
        provider: Any,
        store: Any,
        clock_ms: Callable[[], int],
        mid: int,
        kind: str,
        reason: str,
    ) -> None:
        self.cfg, self.c, self.provider, self.store = cfg, conn, provider, store
        self.clock_ms, self.mid, self.kind, self.reason = clock_ms, mid, kind, reason
        self.started = clock_ms()
        self.budget = Budget(cfg.llm.daily_budget_usd, cfg.llm.monthly_budget_usd)
        self.specs = specs(cfg)
        self.minutes: dict[str, Any] = {}

    # --- helpers
    def say(self, agent: str, text: str) -> None:
        """One line for the Trading floor page, under the speaker's name. Never raises."""
        try:
            self.c.execute(
                "INSERT INTO agent_activity(at_ms, agent, run_id, kind, text, value) "
                "VALUES (?,?,?,?,?,?)",
                (self.clock_ms(), agent, None, "meeting", _clean(text, 500), None),
            )
        except Exception:  # noqa: BLE001
            log.exception("floor log write failed")

    def _no_money(self) -> str | None:
        """Why no model call may be made now, or None: this meeting's own daily cap, then the
        desk's shared budget."""
        now = self.clock_ms()
        if spent_today(self.c, now) >= DAILY_USD:
            return BUDGET_SUMMARY
        if self.budget.refusal(self.store, now) is not None:
            return SHARED_BUDGET_SUMMARY
        return None

    def _ask(self, agent: str, ctx: dict[str, Any]) -> Any:
        """One model step. None when it failed for any reason: the caller has a fallback."""
        if self.provider is None:
            return None
        try:
            run = run_agent(
                self.specs[agent],
                ctx,
                self.provider,
                self.store,
                now_ms=self.clock_ms(),
                breaker=None,
                budget=self.budget,
            )
        except Exception:  # noqa: BLE001
            log.exception("meeting step %s crashed", agent)
            return None
        if run.status != "ok" or run.output is None:
            log.warning("meeting step %s: %s (%s)", agent, run.status, run.failure_reason)
            self.minutes.setdefault("failed_steps", []).append(
                {"step": agent, "who": ctx.get("agent"), "status": run.status}
            )
            return None
        return run.output

    def _cost(self) -> float:
        try:
            return round(spent_today(self.c, self.clock_ms(), self.started), 4)
        except Exception:  # noqa: BLE001
            return 0.0

    def _end(self, status: str, summary: str) -> None:
        self.c.execute(
            "UPDATE meetings SET status=?, finished_ms=?, summary=?, minutes_json=?, cost_usd=? "
            "WHERE id=?",
            (
                status,
                self.clock_ms(),
                _clean(summary, LONG),
                json.dumps(self.minutes, default=str),
                self._cost(),
                self.mid,
            ),
        )

    def _fail(self, why: str) -> None:
        """The meeting ends without decisions: on the record with what was gathered and what it
        cost, and the owner is told why."""
        self._end("failed", f"The meeting did not finish: {why}.")
        _warn(self.c, self.clock_ms(), self.kind, why)

    def _guidance(self) -> dict[str, str]:
        return {a: t for a in GUIDED if (t := active_guidance(self.c, a))}

    # --- the meeting itself
    def hold(self, account: dict[str, Any] | None, exit_log_dir: str | Path | None = None) -> None:
        try:
            self._hold(account, exit_log_dir)
        except Exception as e:  # noqa: BLE001 - recorded with what was gathered so far
            log.exception("floor meeting %s broke", self.mid)
            try:
                self.c.execute("ROLLBACK")
            except Exception:  # noqa: BLE001 - no transaction was open
                pass
            self.minutes.pop("applied", None)
            self._fail(f"it broke ({type(e).__name__})")

    def _hold(self, account: dict[str, Any] | None, exit_log_dir: str | Path | None) -> None:
        now = self.started
        why_not = self._no_money()
        if why_not is not None:
            self._fail(why_not)
            return
        for spec in self.specs.values():
            if self.provider is not None:
                self.store.record_prompt(spec.system_prompt)
        since = period_start(self.c, now, self.kind)
        first = in_charge_since(self.c)  # the same cut `build_pack` makes: nothing before it
        if first is not None:
            since = max(since, first)
        starts = process_starts(exit_log_dir, since, now) if exit_log_dir is not None else None
        pack = build_pack(self.c, now, since, account, starts)
        self.minutes = {"pack": pack, "reports": [], "scores": [], "coach": None}
        why = f": {self.reason}" if self.reason else ""
        self.say(CHAIR, f"Opened the floor meeting ({self.kind}){why}")

        # 2. the reports
        hours = pack["period"]["hours"]
        guidance = self._guidance()
        for agent in REPORTERS:
            facts = pack["agents"][agent]
            if not facts.get("active"):
                said, suggestion = NO_WORK, None
            else:
                out = self._ask(
                    REPORT_AGENT,
                    {
                        "agent": agent,
                        "name": NAMES[agent],
                        "facts": facts,
                        "hours": hours,
                        "guidance": guidance.get(agent, ""),
                    },
                )
                said, suggestion = NO_REPORT, None
                if out is not None:
                    said = _clean(out.said, SAID)
                    suggestion = _clean(out.suggestion, SHORT) if out.suggestion else None
            self.minutes["reports"].append({"agent": agent, "said": said, "suggestion": suggestion})
            self.say(agent, said + (f" Suggestion: {suggestion}" if suggestion else ""))
        risk = self._risk_report(pack["code_desks"])
        self.minutes["reports"].append({"agent": "gateway", "said": risk, "suggestion": None})
        self.say("gateway", risk)

        # 3. the Coach
        base = {
            "kind": self.kind,
            "reason": self.reason,
            "pack": pack,
            "reports": self.minutes["reports"],
            "guidance": guidance,
        }
        why_not = self._no_money()
        coach = self._ask(COACH, base) if why_not is None else None
        if coach is not None:
            scores = [
                {"agent": s.agent, "score": int(s.score), "why": _clean(s.why, SHORT)}
                for s in coach.scores
                if s.agent in NAMES
            ]
            self.minutes["coach"] = {
                "scores": scores,
                "weakest": coach.weakest if coach.weakest in NAMES else None,
                "advice": [{"agent": a.agent, "text": _clean(a.text, SHORT)} for a in coach.advice],
                "summary": _clean(coach.summary, LONG),
            }
            for s in scores:
                self.c.execute(
                    "INSERT INTO agent_scores(meeting_id, at_ms, agent, score, why) "
                    "VALUES (?,?,?,?,?)",
                    (self.mid, self.clock_ms(), s["agent"], s["score"], s["why"]),
                )
            self.minutes["scores"] = scores
            self.say(COACH, self.minutes["coach"]["summary"])
        else:
            if why_not is not None:
                self.minutes["coach_skipped"] = why_not
            self.say(COACH, "No scores this time: the review could not be made.")

        # 4. the Head trader chairs
        why_not = self._no_money()
        if why_not is not None:
            self.say(CHAIR, f"The meeting stops here: {why_not}.")
            self._fail(why_not)
            return
        notes = [
            [r[0], r[1], _clean(r[2], 200)]
            for r in self.c.execute(
                "SELECT id, kind, text FROM agent_notes WHERE agent=? AND active=1 "
                "ORDER BY id DESC LIMIT ?",
                (HEAD, MAX_NOTES),
            )
        ]
        skills: list[list[Any]] = []
        if _has(self.c, "skills"):
            skills = [
                [r[0], r[1]]
                for r in self.c.execute(
                    "SELECT id, name FROM skills WHERE status='tested' ORDER BY id DESC LIMIT 12"
                )
            ]
        decided = self._ask(
            CHAIR, {**base, "coach": self.minutes["coach"], "notes": notes, "skills": skills}
        )
        if decided is None:
            why = (
                "the Head trader could not chair it (the model call failed): the reports were "
                "heard, no decisions were taken"
            )
            self.say(CHAIR, f"The meeting did not finish: {why}.")
            self._fail(why)
            return
        plan, summary = _clean(decided.plan, LONG), _clean(decided.summary, LONG)
        self.minutes["decisions"] = {
            "plan": plan,
            "guidance": [
                {"agent": g.agent, "text": _clean(g.text, SHORT)} for g in decided.guidance
            ],
            "questions": [_clean(q, LONG) for q in decided.questions],
            "retire_notes": list(decided.retire_notes),
            "retire_skills": list(decided.retire_skills),
            "summary": summary,
        }

        # 5. all of the decisions or none of them, together with the record of the meeting
        shown = {int(s[0]) for s in skills}
        lines: list[str] = []
        self.c.execute("BEGIN IMMEDIATE")
        try:
            self.minutes["applied"] = self._apply(self.minutes["decisions"], shown, lines)
            self._end("done", summary)
            self.c.execute(
                "INSERT INTO alerts(created_ms, severity, kind, message, details_json) "
                "VALUES (?,?,?,?,'{}')",
                (
                    self.clock_ms(),
                    "info",
                    "floor_meeting",
                    f"Floor meeting ({self.kind}): {summary}"[:500],
                ),
            )
            self.c.execute("COMMIT")
        except Exception as e:  # noqa: BLE001 - nothing half-applied
            log.exception("floor meeting %s: the decisions could not be written", self.mid)
            try:
                self.c.execute("ROLLBACK")
            except Exception:  # noqa: BLE001
                pass
            self.minutes.pop("applied", None)
            why = f"the decisions could not be written ({type(e).__name__}): nothing was applied"
            self.say(CHAIR, f"The meeting did not finish: {why}.")
            self._fail(why)
            return
        for line in lines:
            self.say(CHAIR, line)
        self.say(CHAIR, f"Decided: {plan}")
        self.say(CHAIR, f"Closed the meeting: {summary}")

    @staticmethod
    def _risk_report(code: dict[str, Any]) -> str:
        def orders(label: str, side: dict[str, Any]) -> str:
            refused = side["refused_by_reason"]
            if not side["received"]:
                return f"{label}: no orders"
            return f"{label}: {side['received']} order(s), " + (
                "refused " + ", ".join(f"{v} for {k}" for k, v in sorted(refused.items()))
                if refused
                else "none refused by the risk engine"
            )

        o = code["risk_desk_orders"]
        parts = [
            orders("From the Head trader", o["from_head_trader"]),
            orders("From others (the owner's commands, other rules)", o["from_others"]),
        ]
        starts = code.get("process_starts")
        if starts:  # said only when it is known
            parts.append(
                "Process starts in the period: "
                + ", ".join(f"{k} {v}" for k, v in sorted(starts.items()))
            )
        inc = code["open_incidents"]
        parts.append(f"Open incidents: {', '.join(inc)}" if inc else "No open incident")
        return ". ".join(parts) + "."

    def _apply(self, d: dict[str, Any], shown_skills: set[int], lines: list[str]) -> dict[str, Any]:
        """Write what was decided. Runs inside the caller's transaction. `lines` collects what
        to say on the floor once it is committed."""
        now = self.clock_ms()
        applied: dict[str, Any] = {
            "guidance": [],
            "ignored_guidance": [],
            "questions": [],
            "ignored_skills": [],
        }
        # retire first, so the new plan below cannot be among them
        notes = skills = 0
        for nid in dict.fromkeys(d["retire_notes"]):
            notes += self.c.execute(
                "UPDATE agent_notes SET active=0 WHERE id=? AND agent=? AND active=1",
                (int(nid), HEAD),
            ).rowcount
        for sid in dict.fromkeys(d["retire_skills"]):
            if int(sid) not in shown_skills:  # only what it was shown at this meeting
                applied["ignored_skills"].append(int(sid))
                continue
            skills += self.c.execute(
                "UPDATE skills SET status='retired' WHERE id=? AND status='tested'", (int(sid),)
            ).rowcount
        applied["notes_retired"], applied["skills_retired"] = notes, skills
        # the plan replaces the last meeting's plan in the Head trader's notes
        self.c.execute(
            "UPDATE agent_notes SET active=0 WHERE agent=? AND kind='plan' AND active=1 "
            "AND text LIKE ?",
            (HEAD, PLAN_PREFIX + "%"),
        )
        made_room = []
        while (
            _n(self.c, "SELECT COUNT(*) FROM agent_notes WHERE agent=? AND active=1", (HEAD,))
            >= MAX_NOTES
        ):
            # the notebook is full: the oldest plan gives way; never a skill while anything else
            row = None
            for kinds in ("kind='plan'", "kind != 'skill'", "1=1"):
                row = self.c.execute(
                    f"SELECT id FROM agent_notes WHERE agent=? AND active=1 AND {kinds} "  # noqa: S608
                    "ORDER BY id LIMIT 1",
                    (HEAD,),
                ).fetchone()
                if row is not None:
                    break
            if row is None:
                break
            self.c.execute("UPDATE agent_notes SET active=0 WHERE id=?", (row[0],))
            made_room.append(int(row[0]))
        applied["notes_retired_to_make_room"] = made_room
        cur = self.c.execute(
            "INSERT INTO agent_notes(agent, created_ms, kind, text) VALUES (?,?,?,?)",
            (HEAD, now, "plan", PLAN_PREFIX + d["plan"]),
        )
        applied["plan_note_id"] = cur.lastrowid
        done: set[str] = set()
        for g in d["guidance"]:
            agent = g["agent"]
            if agent not in GUIDED or agent in done:
                applied["ignored_guidance"].append(agent)
                continue
            done.add(agent)
            # the old one first: only one row per agent may be active
            self.c.execute(
                "UPDATE agent_guidance SET active=0 WHERE agent=? AND active=1", (agent,)
            )
            self.c.execute(
                "INSERT INTO agent_guidance(created_ms, meeting_id, agent, text) VALUES (?,?,?,?)",
                (now, self.mid, agent, g["text"]),
            )
            applied["guidance"].append(agent)
            lines.append(f"To the {NAMES[agent]}: {g['text']}")
        for q in d["questions"]:
            if len(q) < 15:
                applied["questions"].append({"status": "refused", "error": "too short"})
                continue
            res = queue_question(self.c, now, ASKED_BY, q)
            applied["questions"].append(res)
            if res["status"] == "asked":
                lines.append(f"Asked the Researcher: {q}")
        return applied
