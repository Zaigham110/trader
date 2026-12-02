"""The Researcher directs the setup factory (2026-12-03, the restructure's open part).

Until now the Researcher tested rules by hand, one at a time, while the factory tried thousands a
night with nobody reading what came out. Once after each factory night the Researcher now reads
the result: what every condition has produced over all nights, the near misses, and how the half
of the search it directed did against the half that searched everywhere. It answers with a plan
for the next night: conditions to prefer, conditions to leave out, a side or none.

The plan steers only half of the new setups (`factory.PLAN_SHARE`), so the search never narrows
to one opinion, and it changes nothing about what passes: the search years, the wider spread and
the unseen years decide that, as before. One call a night, no tools, on the Researcher's budget
line. It cannot reach an order, a limit or the code.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Literal

from pydantic import Field

from goldtrader.contracts import Strict
from goldtrader.llm.budget import Budget
from goldtrader.llm.prompts import register
from goldtrader.llm.runtime import AgentSpec, run_agent
from goldtrader.report import company
from goldtrader.research import factory

log = logging.getLogger(__name__)

AGENT = "researcher"  # the Researcher's own budget line pays for it
BY = "researcher"
MIN_TRIED = 100  # a condition tried less often than this is not left out yet
MAX_PREFER, MAX_AVOID = 6, 10

PROMPT = register(
    "researcher.direction",
    1,
    "You are the Researcher of a small AI gold-trading company (XAUUSD, 1-minute candles, one "
    "demo account). A program called the setup factory tests about 3,000 new setups each night "
    "at no cost. A setup is a side (long or short), one to four conditions from a fixed list, "
    "and an exit. It passes only with at least 150 trades since 2024, a mean of +0.05 R or more, "
    "a t-value of 3 or more, a profit in every year, a profit with the spread 1.5 times as wide, "
    "and then a profit on years it never saw. Almost nothing passes; that is expected.\n\n"
    "Your job, once a night: read the factory's results and say where it should look next. "
    "Half of tomorrow's new setups follow your plan, the other half search everywhere.\n"
    "- prefer: up to 6 conditions; every setup of your half contains one of them.\n"
    "- avoid: up to 10 conditions your half never uses.\n"
    "- side: long or short to search one side only, or null for both.\n"
    "- reason: two or three plain sentences with the numbers you relied on.\n"
    "- finding: one plain sentence for the owner on what the search has shown so far.\n\n"
    "How to judge. The table gives, per condition, how many setups used it, their mean t-value "
    "and how many reached a t-value of 2. A mean t-value near zero over many setups means the "
    "condition adds nothing; clearly negative means it hurts (the opposite condition may help). "
    "A condition tried fewer than 100 times is not judged yet: do not avoid it. Prefer what "
    "came close for a reason you can name, not the single luckiest setup. If your half did no "
    "better than the free half last night, change the plan or return empty lists. Use only "
    "condition names from the table, written exactly. Never claim an edge was found unless a "
    "setup passed.",
)


class Direction(Strict):
    prefer: list[str] = Field(default_factory=list, max_length=MAX_PREFER)
    avoid: list[str] = Field(default_factory=list, max_length=MAX_AVOID)
    side: Literal["long", "short"] | None = None
    reason: str = Field(min_length=20, max_length=600)
    finding: str = Field(min_length=20, max_length=300)


def _rows(stats: dict[str, Any]) -> list[tuple[str, int, float, int]]:
    out = []
    for tag in ("long", "short", *factory.TAGS):
        row = stats.get(tag)
        if isinstance(row, list) and len(row) == 3 and row[0]:
            out.append((tag, int(row[0]), float(row[1]) / int(row[0]), int(row[2])))
    return out


def messages(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    last = company.setting(conn, "factory_last", None) or {}
    stats = company.setting(conn, "factory_stats", None) or {}
    table = "\n".join(
        f"- {tag}: {n} setups, mean t {mean:+.2f}, {good} reached t 2"
        for tag, n, mean, good in sorted(_rows(stats), key=lambda r: r[2], reverse=True)
    )
    never = [t for t in factory.TAGS if t not in stats]
    near = []
    for name, body in conn.execute(
        "SELECT name, result_json FROM setups WHERE agent=? AND status='active' "
        "ORDER BY tested_ms DESC LIMIT 40",
        (factory.AGENT,),
    ):
        try:
            r = json.loads(body or "{}")
        except ValueError:
            continue
        near.append((float(r.get("t") or 0), name, r))
    near.sort(key=lambda x: x[0], reverse=True)
    near_lines = "\n".join(
        f"- {name}: {r.get('n', 0)} trades, {float(r.get('mean_r') or 0):+.3f} R, t {t:.1f}; "
        f"{'PASSES' if r.get('passes') else str(r.get('why_not', ''))[:140]}"
        for t, name, r in near[:12]
    )
    prev = company.setting(conn, "factory_plan", None)
    slim = {k: last.get(k) for k in ("night", "tested", "screened", "unseen_checked", "passed")}
    text = (
        f"Last factory night: {json.dumps(slim)}\n"
        f"Setups tried in all: {last.get('tried_all', 0)}\n"
        f"Best of the night: {json.dumps(last.get('best'))}\n\n"
        "Your plan for that night and how each half did (setups with 50 trades or more):\n"
        f"{json.dumps(last.get('plan')) if last.get('plan') else 'no plan yet: the whole night searched everywhere'}\n"
        f"Your reason then: {(prev or {}).get('reason', 'none')}\n\n"
        "Per condition, all nights since the count began (best first):\n"
        f"{table or '- nothing counted yet'}\n"
        + (f"Not counted yet: {', '.join(never)}\n" if never else "")
        + "\nClosest setups (newest results):\n"
        f"{near_lines or '- none'}\n\n"
        "Return the plan JSON."
    )
    return [{"role": "user", "content": text}]


def apply(conn: sqlite3.Connection, d: Direction, now_ms: int) -> list[str]:
    """Store the plan for the next factory night. Returns what was left out and why."""
    stats = company.setting(conn, "factory_stats", None) or {}
    tried = {tag: n for tag, n, _, _ in _rows(stats)}
    dropped: list[str] = []
    for t in [*d.prefer, *d.avoid]:
        if t not in factory.TAGS:
            dropped.append(f"'{t}' is not a condition of the factory")
    avoid = []
    for t in d.avoid:
        if t in factory.TAGS and tried.get(t, 0) < MIN_TRIED:
            dropped.append(f"'{t}' was tried only {tried.get(t, 0)} times: not left out yet")
        elif t in factory.TAGS:
            avoid.append(t)
    plan = factory.clean_plan({"prefer": d.prefer, "avoid": avoid, "side": d.side})
    body = {**(plan or {"prefer": [], "avoid": [], "side": None}), "reason": d.reason}
    conn.execute(
        "INSERT OR REPLACE INTO company_settings(key, value_json, at_ms, by) VALUES (?,?,?,?)",
        ("factory_plan", json.dumps(body), now_ms, BY),
    )
    said = (
        "Researcher's plan for the next factory night: "
        + (f"prefer {', '.join(body['prefer'])}; " if body["prefer"] else "")
        + (f"leave out {', '.join(body['avoid'])}; " if body["avoid"] else "")
        + (f"{body['side']} only; " if body["side"] else "")
        + ("" if plan else "search everywhere; ")
        + f"{d.finding} Why: {d.reason}"
    )
    conn.execute(
        "INSERT INTO agent_activity(at_ms, agent, kind, text) VALUES (?,?,?,?)",
        (now_ms, BY, "note", said),
    )
    for why in dropped:
        log.info("research direction: %s", why)
    return dropped


def spec(cfg: Any, conn: sqlite3.Connection) -> AgentSpec:
    std = cfg.llm.tiers["standard"]
    return AgentSpec(
        name=AGENT,
        tier="standard",
        system_prompt=PROMPT,
        build_messages=lambda _ctx: messages(conn),
        output_model=Direction,
        timeout_s=90.0,
        max_turns=2,
        max_cost_usd=0.10,
        effort=std.effort,
        max_tokens=1536,
    )


def run_nightly(conn: sqlite3.Connection, cfg: Any, provider: Any, store: Any, now_ms: int) -> str:
    """Direct the next night once the factory has reported a night nobody has read yet."""
    last = company.setting(conn, "factory_last", None)
    night = (last or {}).get("night") if isinstance(last, dict) else None
    if not night:
        return "no factory night yet"
    key = f"direction:{night}"
    if company.setting(conn, key, None) is not None:
        return "already directed"
    if provider is None:
        return "no model"
    conn.execute(
        "INSERT OR REPLACE INTO company_settings(key, value_json, at_ms, by) VALUES (?,?,?,?)",
        (key, json.dumps(now_ms), now_ms, BY),
    )
    run = run_agent(
        spec(cfg, conn),
        {"now_ms": now_ms},
        provider,
        store,
        now_ms=now_ms,
        breaker=None,
        budget=Budget.of(cfg.llm),
    )
    if run.status != "ok" or not isinstance(run.output, Direction):
        log.warning("research direction: %s (%s)", run.status, run.failure_reason)
        return f"run {run.status}"
    dropped = apply(conn, run.output, now_ms)
    return "directed" + (f"; {len(dropped)} left out" if dropped else "")
