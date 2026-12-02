"""The CEO agent (2026-12-02): the part of the CEO's job that runs without a chat session.

The owner made Claude the company's CEO and CFO and asked for "your clone in the company as well,
coz if in case this session goes so all gone". Once a day, before the daily report is sent, this
agent reads the company statement and decides the few things a CEO may change without a code
change. Code applies its decision and keeps every limit:

- budget moved **between** roles: each line between 0 and its config value + 0.30 USD, and the
  lines together never above what the config lines add up to (the owner's 60 USD a month);
- the practice book's daily cap, only at or under the config value;
- the area the setup factory searches next;
- a note for the owner, recorded decisions with reasons, and asks that need the owner's yes.

It has no tools. Nothing here reaches an order, a risk limit, the total budget, the code or a
real account: those levers do not exist in what it returns.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any, Literal

from pydantic import Field

from goldtrader.brain.setups import SetupSpec
from goldtrader.contracts import Strict
from goldtrader.llm.budget import Budget, day_start_ms
from goldtrader.llm.prompts import register
from goldtrader.llm.runtime import AgentSpec, run_agent
from goldtrader.report import company

log = logging.getLogger(__name__)

AGENT = "ceo"
BY = "ceo_agent"
LINE_STEP_UP = 0.30  # how far above its config value a role's line may be set
ROLE_KEYS = tuple(r[0] for r in company.ROLES)

PROMPT = register(
    "ceo.system",
    1,
    "You are the chief executive and chief financial officer of a small AI gold-trading company "
    "that trades one demo account (XAUUSD, 0.01 lot). The owner is not a programmer, pays the AI "
    "bill with real money (60 USD a month at most) and wants results reported plainly, bad news "
    "first. Profit has never been promised and you never promise it.\n\n"
    "Once a day you read the company statement and decide. The roles: the Head trader trades "
    "three books (proven: tested setups; practice: a few real demo orders a day on untested "
    "ideas; paper: free calls that are not sent). The setup factory is code and costs nothing: "
    "each night it tests thousands of setups on several years of prices, and a setup passes "
    "only if it also makes money on years it never saw. The Researcher, the Coach and the floor "
    "meeting, the Reviewer and the News desk support them.\n\n"
    "What you may change, and nothing else:\n"
    "- budget: the daily AI line of a role, in USD. Give only the roles you change. Move money "
    "to where it buys results; a role that spends and produces nothing gets less; 0 stands a "
    "role down. The lines together cannot exceed the total you are shown.\n"
    "- practice_per_day: lower the practice book's cap when practice trades keep losing, or "
    "set it back up to the maximum you are shown.\n"
    "- factory_focus: narrow tonight's search to an area that came close (a side, hours in UTC, "
    "the 4-hour or the daily move, the previous day's range), or clear it to search everywhere.\n"
    "- decisions: what you decided and why, one line each. Record a decision only when you "
    "change something or deliberately keep something that looks wrong.\n"
    "- asks: only what needs the owner's yes (more money, a risk limit, a download, a real "
    "account). Do not repeat an ask that is already open.\n"
    "- note: three to five plain sentences for the owner: the result, what it cost, what "
    "research found, what you changed, what you need. No jargon, no hedging, no promises.\n\n"
    "Judge on the numbers in front of you. A few trades prove nothing either way: say so "
    "instead of reacting to one day. Change little, and only with a reason from the statement.",
)


class Line(Strict):
    role: Literal["head_trader", "researcher", "meeting", "ceo", "review", "research", "chat"]
    usd: float = Field(ge=0, le=5)


class Focus(Strict):
    side: Literal["long", "short"] | None = None
    hour_from: int | None = Field(None, ge=0, le=23)
    hour_to: int | None = Field(None, ge=1, le=24)
    move_240: Literal["up", "down"] | None = None
    move_1440: Literal["up", "down"] | None = None
    prev_day: Literal["above_high", "below_low", "inside_upper", "inside_lower"] | None = None


class Said(Strict):
    decision: str = Field(min_length=10, max_length=240)
    reason: str = Field(min_length=10, max_length=300)


class CeoDecision(Strict):
    note: str = Field(min_length=40, max_length=900)
    budget: list[Line] = Field(default_factory=list, max_length=7)
    practice_per_day: int | None = Field(None, ge=0, le=10)
    factory_focus: Focus | None = None
    clear_factory_focus: bool = False
    decisions: list[Said] = Field(default_factory=list, max_length=4)
    asks: list[str] = Field(default_factory=list, max_length=2)


def _set(conn: sqlite3.Connection, key: str, value: Any, now_ms: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO company_settings(key, value_json, at_ms, by) VALUES (?,?,?,?)",
        (key, json.dumps(value), now_ms, BY),
    )


def _decide(conn: sqlite3.Connection, now_ms: int, decision: str, reason: str) -> None:
    conn.execute(
        "INSERT INTO ceo_decisions(at_ms, by, decision, reason) VALUES (?,?,?,?)",
        (now_ms, BY, decision, reason),
    )


def messages(conn: sqlite3.Connection, cfg: Any, now_ms: int) -> list[dict[str, Any]]:
    rep = company.daily(conn, cfg, now_ms)
    base = {str(k): float(v) for k, v in (cfg.llm.agent_daily_usd or {}).items()}
    now_lines = company.lines(conn, cfg)
    past = []
    for h in company.history(conn, 8):
        if h.get("day") == rep["day"]:
            continue
        b = h.get("books") or {}
        past.append(
            f"- {h.get('day')}: proven {b.get('proven', {}).get('trades', 0)} trades "
            f"{b.get('proven', {}).get('net_usd', 0):+.2f} USD, practice "
            f"{b.get('practice', {}).get('trades', 0)} trades "
            f"{b.get('practice', {}).get('net_usd', 0):+.2f} USD, paper "
            f"{b.get('paper', {}).get('r', 0):+.2f} R, AI {(h.get('costs') or {}).get('day_usd', 0):.2f} "
            f"USD, setups tested {(h.get('research') or {}).get('tested_day', 0)}"
        )
    targets = company.setting(conn, "targets", []) or []
    text = (
        f"{company.text(rep)}\n\n"
        "Earlier days:\n" + ("\n".join(past) or "- none yet") + "\n\n"
        "Role lines now (USD a day; config value in brackets):\n"
        + "\n".join(f"- {k}: {now_lines.get(k, 0):.2f} ({base.get(k, 0):.2f})" for k in ROLE_KEYS)
        + f"\nTotal you may hand out: {sum(base.values()):.2f} USD a day. A line may be at most "
        f"its config value + {LINE_STEP_UP:.2f}.\n\n"
        f"Practice cap now: {practice_cap(conn, cfg)} a day (maximum "
        f"{int(cfg.head_trader.practice_per_day)}).\n"
        f"Factory focus now: {json.dumps(company.setting(conn, 'factory_focus', None))}\n"
        f"Factory last night: {json.dumps(company.setting(conn, 'factory_last', None))}\n"
        "The Researcher's plan for half of tonight's search: "
        f"{json.dumps(company.setting(conn, 'factory_plan', None))}\n\n"
        "Targets:\n"
        + (
            "\n".join(f"- by {t.get('by')}: {t.get('text')} [{t.get('status')}]" for t in targets)
            or "- none"
        )
        + "\n\nReturn the decision JSON."
    )
    return [{"role": "user", "content": text}]


def practice_cap(conn: sqlite3.Connection, cfg: Any) -> int:
    """The practice book's cap today: the config value, or the lower one the CEO set."""
    top = int(cfg.head_trader.practice_per_day)
    got = company.setting(conn, "practice_per_day", None)
    try:
        return top if got is None else max(0, min(top, int(got)))
    except (TypeError, ValueError):
        return top


def apply(conn: sqlite3.Connection, cfg: Any, d: CeoDecision, now_ms: int) -> list[str]:
    """Carry out what the CEO decided, inside the limits. Returns what was refused and why."""
    refused: list[str] = []
    base = {str(k): float(v) for k, v in (cfg.llm.agent_daily_usd or {}).items()}
    if d.budget and base:
        new = dict(company.lines(conn, cfg))
        ok = True
        for ln in d.budget:
            if ln.role not in base:
                refused.append(f"budget: {ln.role} has no line in the config")
                ok = False
            elif ln.usd > base[ln.role] + LINE_STEP_UP + 1e-9:
                refused.append(
                    f"budget: {ln.role} {ln.usd:.2f} is above {base[ln.role] + LINE_STEP_UP:.2f}"
                )
                ok = False
            else:
                new[ln.role] = round(float(ln.usd), 2)
        total, cap = sum(new.get(k, 0.0) for k in base), sum(base.values())
        if ok and total > cap + 1e-9:
            refused.append(f"budget: the lines add up to {total:.2f}, above {cap:.2f} USD a day")
            ok = False
        if ok:
            _set(conn, "agent_daily_usd", {k: new[k] for k in base}, now_ms)
            _decide(
                conn,
                now_ms,
                "Role lines set: " + ", ".join(f"{x.role} {x.usd:.2f}" for x in d.budget) + " USD",
                "CEO agent's daily budget decision",
            )
    if d.practice_per_day is not None:
        top = int(cfg.head_trader.practice_per_day)
        if d.practice_per_day > top:
            refused.append(f"practice cap {d.practice_per_day} is above the maximum {top}")
        elif d.practice_per_day != practice_cap(conn, cfg):
            _set(conn, "practice_per_day", int(d.practice_per_day), now_ms)
            _decide(
                conn,
                now_ms,
                f"Practice book: at most {d.practice_per_day} a day",
                "CEO agent's decision on the practice cap",
            )
    if d.clear_factory_focus:
        conn.execute("DELETE FROM company_settings WHERE key='factory_focus'")
    elif d.factory_focus is not None:
        focus = {k: v for k, v in d.factory_focus.model_dump().items() if v is not None}
        try:
            if (
                "hour_from" in focus
                and "hour_to" in focus
                and focus["hour_from"] >= focus["hour_to"]
            ):
                raise ValueError("hour_from must be before hour_to")
            SetupSpec(**{"name": "focus", "side": "long", "stop_atr": 2, "target_r": 1, **focus})
            if focus:
                _set(conn, "factory_focus", focus, now_ms)
        except Exception as e:  # noqa: BLE001 - a focus the tester cannot read is not stored
            refused.append(f"factory focus refused: {e}")
    for s in d.decisions:
        _decide(conn, now_ms, s.decision, s.reason)
    open_asks = {
        str(r[0]).strip().lower()
        for r in conn.execute("SELECT text FROM owner_asks WHERE closed_ms IS NULL")
    }
    for a in d.asks:
        a = " ".join(a.split())[:300]
        if len(a) >= 10 and a.lower() not in open_asks:
            conn.execute(
                "INSERT INTO owner_asks(created_ms, by, text) VALUES (?,?,?)", (now_ms, BY, a)
            )
    _set(conn, f"ceo_note:{company.day_name(day_start_ms(now_ms))}", d.note, now_ms)
    for r in refused:
        _decide(conn, now_ms, "A CEO agent decision was refused by code", r)
    return refused


def spec(cfg: Any, conn: sqlite3.Connection) -> AgentSpec:
    std = cfg.llm.tiers["standard"]
    return AgentSpec(
        name=AGENT,
        tier="standard",
        system_prompt=PROMPT,
        build_messages=lambda ctx: messages(conn, cfg, int(ctx["now_ms"])),
        output_model=CeoDecision,
        timeout_s=90.0,
        max_turns=2,
        max_cost_usd=0.10,
        effort=std.effort,
        max_tokens=2048,
    )


def run_daily(conn: sqlite3.Connection, cfg: Any, provider: Any, store: Any, now_ms: int) -> str:
    """One run of the CEO agent for today, at most once a UTC day. Returns what happened."""
    key = f"ceo_ran:{company.day_name(day_start_ms(now_ms))}"
    if company.setting(conn, key, None) is not None:
        return "already ran today"
    if provider is None:
        return "no model"
    _set(conn, key, now_ms, now_ms)
    run = run_agent(
        spec(cfg, conn),
        {"now_ms": now_ms},
        provider,
        store,
        now_ms=now_ms,
        breaker=None,
        budget=Budget.of(cfg.llm),
    )
    if run.status != "ok" or not isinstance(run.output, CeoDecision):
        log.warning("ceo agent: %s (%s)", run.status, run.failure_reason)
        return f"run {run.status}"
    refused = apply(conn, cfg, run.output, now_ms)
    return "decided" + (f"; {len(refused)} refused" if refused else "")
