"""The company's daily statement (2026-12-02 restructure): what the desk traded, what the AI cost,
what research found and what waits for the owner, for one UTC day.

Pure SQL over the brain's database; it loads no trading code, so the dashboard may import it. The
trading result is demo money and the AI cost is real money: the statement shows both and never
adds them into one figure without saying so.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

from goldtrader.llm.budget import GROUPS, day_start_ms, month_start_ms

DAY_MS = 86_400_000
LATEST = "company:latest"

# role key (the budget line), the name the owner reads, what it is for
ROLES: tuple[tuple[str, str, str], ...] = (
    ("head_trader", "Head trader", "Trades the three books and manages open trades"),
    ("researcher", "Researcher", "Directs the setup factory and tests ideas on history"),
    ("meeting", "Coach and floor meeting", "Scores the day and sets tomorrow's plan"),
    ("ceo", "CEO agent", "Reads this statement each day, moves budget, directs research"),
    ("review", "Reviewer", "Writes a post-mortem on each closed trade"),
    ("research", "News desk", "Reads the news feeds"),
    ("chat", "Assistant", "Answers the owner's questions"),
)
BOOKS = ("proven", "practice", "paper", "guide", "other")
BOOK_NAMES = {
    "proven": "Proven (tested setups, demo account)",
    "practice": "Practice (untested ideas, demo account)",
    "paper": "Free (paper only)",
    "guide": "New York 10:00 guide (paper only)",
    "other": "Other (placed by hand or by old rules)",
}


def _has(conn: sqlite3.Connection, table: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        is not None
    )


def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def day_name(day_ms: int) -> str:
    return datetime.fromtimestamp(day_ms / 1000, tz=UTC).strftime("%Y-%m-%d")


def report_name(day_ms: int) -> str:
    return f"company:{day_name(day_ms)}"


def setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    """A value the CEO set in `company_settings`, or `default`."""
    if not _has(conn, "company_settings"):
        return default
    r = conn.execute("SELECT value_json FROM company_settings WHERE key=?", (key,)).fetchone()
    if r is None:
        return default
    try:
        return json.loads(r[0])
    except ValueError:
        return default


def lines(conn: sqlite3.Connection, cfg: Any) -> dict[str, float]:
    """Each role's daily line in USD: the config, overridden by what the CEO set."""
    out = {str(k): float(v) for k, v in (getattr(cfg.llm, "agent_daily_usd", None) or {}).items()}
    over = setting(conn, "agent_daily_usd", {})
    if isinstance(over, dict):
        for k, v in over.items():
            try:
                out[str(k)] = float(v)
            except (TypeError, ValueError):
                continue
    return out


def _book(bot: str | None, book: str | None, thesis: str | None) -> str:
    if book in ("proven", "practice"):
        return book
    if bot != "head_trader":
        return "other"
    return "proven" if (thesis or "").startswith("[setup #") else "practice"


def _empty() -> dict[str, Any]:
    return {"trades": 0, "won": 0, "net_usd": 0.0, "r": 0.0}


def _books(conn: sqlite3.Connection, start: int, end: int) -> dict[str, dict[str, Any]]:
    out = {b: _empty() for b in BOOKS}
    book_col = "p.book" if "book" in _cols(conn, "proposals") else "NULL"
    for bot, book, thesis, net, r in conn.execute(
        f"SELECT p.bot, {book_col}, p.thesis, t.net_pnl, t.r_multiple FROM trades t "
        "LEFT JOIN proposals p ON p.proposal_id = t.proposal_id "
        "WHERE t.exit_ms >= ? AND t.exit_ms < ?",
        (start, end),
    ):
        b = out[_book(bot, book, thesis)]
        b["trades"] += 1
        b["won"] += 1 if (net or 0.0) > 0 else 0
        b["net_usd"] += float(net or 0.0)
        b["r"] += float(r or 0.0)
    if _has(conn, "paper_trades"):
        for agent, r in conn.execute(
            "SELECT agent, r FROM paper_trades WHERE closed_ms >= ? AND closed_ms < ?",
            (start, end),
        ):
            b = out["guide" if agent == "guide_ny10" else "paper"]
            b["trades"] += 1
            b["won"] += 1 if (r or 0.0) > 0 else 0
            b["r"] += float(r or 0.0)
    for b in out.values():
        b["net_usd"], b["r"] = round(b["net_usd"], 2), round(b["r"], 2)
    return out


def _costs(conn: sqlite3.Connection, cfg: Any, start: int, end: int) -> dict[str, Any]:
    by_agent = {
        str(a): float(v or 0.0)
        for a, v in conn.execute(
            "SELECT agent, SUM(cost_usd) FROM llm_calls WHERE created_ms >= ? AND created_ms < ? "
            "GROUP BY agent",
            (start, end),
        )
    }
    line = lines(conn, cfg)
    roles, seen = [], set()
    for key, name, job in ROLES:
        members = GROUPS.get(key, (key,))
        seen.update(members)
        roles.append(
            {
                "role": key,
                "name": name,
                "job": job,
                "spent_usd": round(sum(by_agent.get(m, 0.0) for m in members), 3),
                "line_usd": line.get(key),
            }
        )
    rest = round(sum(v for a, v in by_agent.items() if a not in seen), 3)
    if rest:
        roles.append(
            {"role": "other", "name": "Other", "job": "", "spent_usd": rest, "line_usd": None}
        )
    month0 = month_start_ms(start)
    month = float(
        conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE created_ms >= ? AND created_ms < ?",
            (month0, end),
        ).fetchone()[0]
        or 0.0
    )
    days = max(1.0, (min(end, start + DAY_MS) - month0) / DAY_MS)
    return {
        "roles": roles,
        "day_usd": round(sum(by_agent.values()), 3),
        "day_limit_usd": float(cfg.llm.daily_budget_usd),
        "month_usd": round(month, 2),
        "month_limit_usd": float(cfg.llm.monthly_budget_usd),
        "month_pace_usd": round(month / days * 30, 2),
    }


def _research(conn: sqlite3.Connection, start: int, end: int) -> dict[str, Any]:
    out: dict[str, Any] = {"tested_day": 0, "tested_all": 0, "passing": 0, "best": None}
    if not _has(conn, "setups"):
        return out
    out["tested_day"] = int(
        conn.execute(
            "SELECT COUNT(*) FROM setups WHERE tested_ms >= ? AND tested_ms < ?", (start, end)
        ).fetchone()[0]
    )
    out["tested_all"] = int(conn.execute("SELECT COUNT(*) FROM setups").fetchone()[0])
    out["passing"] = int(
        conn.execute("SELECT COUNT(*) FROM setups WHERE passes=1 AND status='active'").fetchone()[0]
    )
    best: tuple[float, str, int] | None = None
    for name, body in conn.execute("SELECT name, result_json FROM setups WHERE status='active'"):
        try:
            res = json.loads(body or "{}")
        except ValueError:
            continue
        if int(res.get("n") or 0) < 30 or res.get("mean_r") is None:
            continue
        if best is None or float(res["mean_r"]) > best[0]:
            best = (float(res["mean_r"]), str(name), int(res["n"]))
    if best is not None:
        out["best"] = {"name": best[1], "mean_r": round(best[0], 3), "trades": best[2]}
    plan = setting(conn, "factory_plan", None)
    if isinstance(plan, dict):
        out["plan"] = plan
    factory = setting(conn, "factory_last", None)
    if isinstance(factory, dict):
        out["factory"] = factory
    return out


def daily(conn: sqlite3.Connection, cfg: Any, now_ms: int, day_ms: int | None = None) -> dict:
    """The statement for the UTC day that starts at `day_ms` (default: the day of `now_ms`)."""
    start = day_start_ms(now_ms) if day_ms is None else day_ms
    end = start + DAY_MS
    books = _books(conn, start, end)
    costs = _costs(conn, cfg, start, min(end, now_ms + 1))
    demo_net = round(books["proven"]["net_usd"] + books["practice"]["net_usd"], 2)
    looks = int(
        conn.execute(
            "SELECT COUNT(*) FROM agent_runs WHERE agent='head_trader' AND started_ms >= ? "
            "AND started_ms < ?",
            (start, end),
        ).fetchone()[0]
    )
    trouble = [
        {"at_ms": int(r[0]), "kind": str(r[1]), "message": str(r[2])[:200]}
        for r in conn.execute(
            "SELECT created_ms, kind, message FROM alerts WHERE severity='critical' "
            "AND created_ms >= ? AND created_ms < ? ORDER BY created_ms",
            (start, end),
        )
    ]
    asks, decisions = [], []
    if _has(conn, "owner_asks"):
        asks = [
            {"id": int(r[0]), "text": str(r[1])}
            for r in conn.execute("SELECT id, text FROM owner_asks WHERE closed_ms IS NULL")
        ]
    if _has(conn, "ceo_decisions"):
        decisions = [
            {"at_ms": int(r[0]), "by": str(r[1]), "decision": str(r[2]), "reason": str(r[3])}
            for r in conn.execute(
                "SELECT at_ms, by, decision, reason FROM ceo_decisions WHERE at_ms >= ? "
                "AND at_ms < ? ORDER BY at_ms",
                (start, end),
            )
        ]
    return {
        "day": day_name(start),
        "day_ms": start,
        "made_ms": now_ms,
        "final": now_ms >= end,
        "books": books,
        "demo_net_usd": demo_net,
        "costs": costs,
        "research": _research(conn, start, end),
        "looks": looks,
        "trouble": trouble,
        "needs_owner": asks,
        "decisions": decisions,
        "ceo_note": setting(conn, f"ceo_note:{day_name(start)}", None),
    }


def text(rep: dict[str, Any]) -> str:
    """The statement as the short message the owner gets each day."""
    out = [f"Daily report {rep['day']} (UTC)"]
    if rep.get("ceo_note"):
        out += ["", f"CEO: {rep['ceo_note']}"]
    out += ["", "Trading (demo money)"]
    for key in BOOKS:
        b = rep["books"][key]
        if key == "other" and not b["trades"]:
            continue
        if not b["trades"]:
            out.append(f"- {BOOK_NAMES[key]}: no trades")
        elif key in ("paper", "guide"):
            out.append(
                f"- {BOOK_NAMES[key]}: {b['trades']} trades, {b['won']} won, {b['r']:+.2f} R"
            )
        else:
            out.append(
                f"- {BOOK_NAMES[key]}: {b['trades']} trades, {b['won']} won, "
                f"{b['net_usd']:+.2f} USD ({b['r']:+.2f} R)"
            )
    c = rep["costs"]
    out += ["", f"AI cost (real money): {c['day_usd']:.2f} of {c['day_limit_usd']:.2f} USD today"]
    for r in c["roles"]:
        if not r["spent_usd"] and r["line_usd"] is None:
            continue
        cap = f" of {r['line_usd']:.2f}" if r["line_usd"] is not None else ""
        out.append(f"- {r['name']}: {r['spent_usd']:.2f}{cap}")
    out.append(
        f"Month so far: {c['month_usd']:.2f} of {c['month_limit_usd']:.0f} USD "
        f"(at this pace {c['month_pace_usd']:.0f} USD for the month)"
    )
    res = rep["research"]
    out += ["", "Research"]
    out.append(
        f"- Setups tested today: {res['tested_day']} ({res['tested_all']} in all), "
        f"passing now: {res['passing']}"
    )
    if res.get("best"):
        b = res["best"]
        out.append(f"- Best so far: {b['name']}: {b['mean_r']:+.3f} R over {b['trades']} trades")
    f = res.get("factory")
    if f:
        out.append(
            f"- Factory last night: {f.get('tested', 0)} tested, {f.get('passed', 0)} passed"
        )
    p = res.get("plan")
    if p:
        where = "; ".join(
            x
            for x in (
                f"prefer {', '.join(p['prefer'])}" if p.get("prefer") else "",
                f"leave out {', '.join(p['avoid'])}" if p.get("avoid") else "",
                f"{p['side']} only" if p.get("side") else "",
            )
            if x
        )
        out.append(f"- Researcher's plan for tonight: {where or 'search everywhere'}")
    out.append(f"- Head trader looks: {rep['looks']}")
    if rep["decisions"]:
        out += ["", "Decisions"]
        out += [f"- {d['decision']} ({d['reason']})" for d in rep["decisions"]]
    if rep["trouble"]:
        out += ["", f"Trouble: {len(rep['trouble'])} critical alerts"]
        out += [f"- {t['kind']}: {t['message']}" for t in rep["trouble"][:4]]
    out += ["", "Needs your yes"]
    out += [f"- {a['text']}" for a in rep["needs_owner"]] or ["- Nothing"]
    return "\n".join(out)


def store(conn: sqlite3.Connection, rep: dict[str, Any], now_ms: int) -> None:
    """Keep the statement under its day and as the latest one."""
    for name in (report_name(int(rep["day_ms"])), LATEST):
        conn.execute(
            "INSERT INTO stored_reports(name, at_ms, body_json) VALUES (?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET at_ms=excluded.at_ms, body_json=excluded.body_json",
            (name, now_ms, json.dumps(rep)),
        )


def stored(conn: sqlite3.Connection, day_ms: int) -> dict[str, Any] | None:
    r = conn.execute(
        "SELECT body_json FROM stored_reports WHERE name=?", (report_name(day_ms),)
    ).fetchone()
    if r is None:
        return None
    try:
        return json.loads(r[0])
    except ValueError:
        return None


def history(conn: sqlite3.Connection, limit: int = 14) -> list[dict[str, Any]]:
    out = []
    for (body,) in conn.execute(
        "SELECT body_json FROM stored_reports WHERE name LIKE 'company:2%' ORDER BY name DESC "
        "LIMIT ?",
        (limit,),
    ):
        try:
            out.append(json.loads(body))
        except ValueError:
            continue
    return out
