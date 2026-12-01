"""Read model for the dashboard: plain functions from a SQLite connection to JSON-ready dicts.

Everything here is a SELECT. No secrets and no config are returned. Telegram chat text is not
returned (only counts); `chat()` returns only the conversation typed into the dashboard itself
(chat id 0), which is stored redacted.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

STALE_AFTER_S = 60


# The same three helpers exist in `chat/tools.py`, but importing that module would pull gateway
# code into this process; the dashboard must import nothing that can reach the broker.
def rows(cur: sqlite3.Cursor) -> list[dict[str, Any]]:
    return [dict(r) for r in cur.fetchall()]


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    q = "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?"
    return conn.execute(q, (name,)).fetchone() is not None


def period_start_ms(period: str, now_ms: int) -> int:
    """UTC start of ``today`` or of this ISO ``week`` (Monday)."""
    day = datetime.fromtimestamp(now_ms / 1000, tz=UTC).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    if period == "week":
        day -= timedelta(days=day.weekday())
    return int(day.timestamp() * 1000)


RUNNING_WINDOW_MS = 180_000  # an unfinished run older than this is treated as abandoned
# The Researcher's one run lasts up to an hour, most of it inside a backtest.
LONG_RUNNING_MS = {"researcher": 2 * 3_600_000}


def running_window_ms(agent: str) -> int:
    return LONG_RUNNING_MS.get(agent, RUNNING_WINDOW_MS)


# (key in agent_runs / llm_calls, label, role). Order is the order of the cards.
LLM_AGENTS: tuple[tuple[str, str, str], ...] = (
    ("head_trader", "Head trader", "Decides entries, exits and stop moves itself"),
    ("researcher", "Researcher", "Tests the Head trader's ideas on years of history"),
    ("coach", "Coach", "Scores every agent on the measured facts and advises the Head trader"),
    ("strategy", "Strategy", "Proposes enter / exit / wait each cycle"),
    ("risk_advisor", "Risk advisor", "Advises a risk budget (0-100) each cycle"),
    ("research", "Research", "Reads news and extracts gold-relevant events"),
    ("weekly_research", "Weekly research", "Proposes hypotheses to test"),
    ("review", "Review", "Post-mortem after each closed trade"),
    ("daily_brief", "Daily brief", "Writes the daily and weekly brief"),
    ("chat", "Chat", "Answers the owner here and on Telegram"),
)
CODE_AGENTS: tuple[tuple[str, str, str], ...] = (
    ("execution", "Execution", "Deterministic: the only component that reaches the broker"),
    ("risk_engine", "Risk engine", "Deterministic: hard limits on every order"),
    ("health", "Health", "Deterministic: heartbeats, alerts, incidents"),
    (
        "telegram_signals",
        "Telegram signals",
        "Reads the channels you follow, alerts you and shows fresh signals to Strategy",
    ),
)


def _loads(text: Any, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def _clip(text: Any, n: int = 400) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= n else s[: n - 1] + "…"


def _one(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> dict[str, Any] | None:
    r = conn.execute(sql, args).fetchone()
    return dict(r) if r is not None else None


def summarise_output(agent: str, out: Any) -> str:
    """One or two sentences in words for an agent's last output (`agent_runs.output_json`)."""
    if not isinstance(out, dict):
        return ""
    if agent == "strategy":
        head = str(out.get("action") or "?").upper()
        if out.get("side"):
            head += f" {out['side']}"
        if out.get("confidence") is not None:
            head += f" (confidence {out['confidence']})"
        return _clip(f"{head}: {out.get('thesis') or ''}")
    if agent == "risk_advisor":
        reasons = out.get("reasons") or []
        return _clip(f"Budget {out.get('budget')}: " + "; ".join(str(r) for r in reasons))
    if agent == "research":
        events = out.get("events") or []
        if not events:
            return f"No relevant events; {len(out.get('dropped') or [])} items dropped"
        return _clip(
            f"{len(events)} event(s): "
            + "; ".join(str(e.get("summary") or "") for e in events if isinstance(e, dict))
        )
    if agent == "weekly_research":
        hyps = out.get("hypotheses") or []
        return _clip(
            f"{len(hyps)} hypothesis(es): "
            + "; ".join(str(h.get("title") or "") for h in hyps if isinstance(h, dict))
        )
    if agent == "review":
        lessons = out.get("lessons") or []
        return _clip(f"{out.get('outcome_class') or '?'}: " + "; ".join(str(x) for x in lessons))
    if agent == "chat":
        return "Answered the owner"  # the text itself stays in the chat
    for key in ("summary", "thesis", "text", "headline", "answer"):
        if out.get(key):
            return _clip(out[key])
    return ""


# --------------------------------------------------------------------------------------- parts
def processes(conn: sqlite3.Connection, now_ms: int) -> list[dict[str, Any]]:
    out = rows(conn.execute("SELECT process, last_ms, status FROM heartbeats ORDER BY process"))
    for h in out:
        h["age_s"] = round((now_ms - int(h["last_ms"])) / 1000, 1)
        h["stale"] = h["age_s"] > STALE_AFTER_S
    return out


def agents(conn: sqlite3.Connection, now_ms: int) -> list[dict[str, Any]]:
    day = period_start_ms("today", now_ms)
    breakers = {
        r["agent"]: r
        for r in rows(
            conn.execute("SELECT agent, state, failures, next_trial_ms FROM breaker_state")
        )
    }
    today = {
        r["agent"]: r
        for r in rows(
            conn.execute(
                "SELECT agent, COUNT(*) AS calls, ROUND(COALESCE(SUM(cost_usd),0), 4) AS cost_usd, "
                "SUM(CASE WHEN status='ok' THEN 0 ELSE 1 END) AS failed "
                "FROM llm_calls WHERE created_ms >= ? GROUP BY agent",
                (day,),
            )
        )
    }
    out: list[dict[str, Any]] = []
    for key, label, role in LLM_AGENTS:
        last = _one(
            conn,
            "SELECT run_id, started_ms, finished_ms, status, turns, cost_usd, degraded, "
            "failure_reason, output_json FROM agent_runs WHERE agent=? "
            "ORDER BY started_ms DESC LIMIT 1",
            (key,),
        )
        model = _one(
            conn, "SELECT model_id FROM llm_calls WHERE agent=? ORDER BY id DESC LIMIT 1", (key,)
        )
        running = False
        if last is not None:
            output = _loads(last.pop("output_json"), None)
            last["summary"] = summarise_output(key, output)
            last["failure_reason"] = _clip(last["failure_reason"], 200) or None
            last["degraded"] = bool(last["degraded"])
            running = last["finished_ms"] is None and now_ms - last[
                "started_ms"
            ] < running_window_ms(key)
        t = today.get(key, {})
        b = breakers.get(key)
        out.append(
            {
                "key": key,
                "label": label,
                "role": role,
                "kind": "llm",
                "model": model["model_id"] if model else None,
                "running": running,
                "last": last,
                "breaker": b["state"] if b else "closed",
                "breaker_failures": b["failures"] if b else 0,
                "calls_today": int(t.get("calls") or 0),
                "failed_today": int(t.get("failed") or 0),
                "cost_today": float(t.get("cost_usd") or 0.0),
            }
        )
    card = _lab_agent_card(conn, now_ms, day)
    if card is not None:
        out.append(card)
    out.extend(_code_agents(conn, now_ms, day))
    return out


LAB_AGENT = (
    "lab_research",
    "Research lab",
    "Looks for a trading rule with a real edge, each night",
)


def _lab_agent_card(conn: sqlite3.Connection, now_ms: int, day: int) -> dict[str, Any] | None:
    """The research agent (D-085) as a card. Its model calls are recorded in the lab's own ledger,
    not in this database, so the card is built from the lab's session log and notebook."""
    if not table_exists(conn, "research_runs"):
        return None
    last = _one(
        conn,
        "SELECT id, started_ms, finished_ms, status, proposed, tested, passed_gate2, passed_gate4, "
        "cost_usd, summary_json FROM research_runs ORDER BY id DESC LIMIT 1",
    )
    n_today, cost_today = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(cost_usd), 0) FROM research_runs WHERE started_ms >= ?",
        (day,),
    ).fetchone()
    total, lessons, on_paper = conn.execute(
        "SELECT COUNT(*), SUM(lesson IS NOT NULL), SUM(paper_bundle IS NOT NULL) FROM research_ideas"
    ).fetchone()
    run = None
    running = False
    if last is not None:
        info = _loads(last.pop("summary_json"), {}) or {}
        ag = info.get("agent") or {}
        running = last["status"] == "running" and now_ms - last["started_ms"] < 3 * 3_600_000
        text = (
            f"Session in progress: {total or 0} rules in the notebook so far."
            if running
            else f"Last session tested {last['tested']} rules: {last['passed_gate2']} positive in all "
            f"three periods, {last['passed_gate4']} past four gates. "
            + (
                f"The agent proposed {ag.get('ideas', 0)} and wrote {ag.get('lessons', 0)} lessons. "
                if ag.get("on")
                else "The agent was off, so the rules were made by code. "
            )
            + f"In all: {total or 0} rules tested, {lessons or 0} lessons, {on_paper or 0} on paper. "
            "Details are on the Research lab page."
        )
        run = {
            "run_id": f"lab-{last['id']}",
            "started_ms": last["started_ms"],
            "finished_ms": last["finished_ms"],
            "status": "ok" if last["status"] in ("done", "running") else last["status"],
            "turns": 1,
            "cost_usd": float(last["cost_usd"] or 0.0),
            "degraded": False,
            "failure_reason": None,
            "summary": text,
        }
    return {
        "key": LAB_AGENT[0],
        "label": LAB_AGENT[1],
        "role": LAB_AGENT[2],
        "kind": "llm",
        "model": None,
        "running": running,
        "last": run,
        "breaker": "closed",
        "breaker_failures": 0,
        "calls_today": int(n_today or 0),
        "failed_today": 0,
        "cost_today": float(cost_today or 0.0),
        "page": "lab",
    }


def _code_agents(conn: sqlite3.Connection, now_ms: int, day: int) -> list[dict[str, Any]]:
    hb = {p["process"]: p for p in processes(conn, now_ms)}
    gw = hb.get("gateway")
    attempt = _one(
        conn,
        "SELECT sent_ms, kind, stage, retcode, risk_code FROM order_attempts "
        "ORDER BY sent_ms DESC LIMIT 1",
    )
    n_orders = conn.execute(
        "SELECT COUNT(*) FROM order_attempts WHERE stage='send' AND sent_ms >= ?", (day,)
    ).fetchone()[0]
    reject = _one(
        conn,
        "SELECT sent_ms, risk_code FROM order_attempts WHERE stage='risk' AND risk_code IS NOT NULL "
        "ORDER BY sent_ms DESC LIMIT 1",
    )
    n_rejects = conn.execute(
        "SELECT COUNT(*) FROM order_attempts WHERE stage='risk' AND risk_code IS NOT NULL "
        "AND sent_ms >= ?",
        (day,),
    ).fetchone()[0]
    n_alerts = conn.execute("SELECT COUNT(*) FROM alerts WHERE created_ms >= ?", (day,)).fetchone()[
        0
    ]
    n_inc = conn.execute("SELECT COUNT(*) FROM incidents WHERE closed_ms IS NULL").fetchone()[0]
    gw_ok = bool(gw) and not gw["stale"]
    info = {
        "execution": (
            gw_ok,
            attempt["sent_ms"] if attempt else (gw["last_ms"] if gw else None),
            f"{n_orders} order(s) sent today"
            + (f"; last: {attempt['kind']} ({attempt['stage']})" if attempt else ""),
        ),
        "risk_engine": (
            gw_ok,
            reject["sent_ms"] if reject else None,
            f"{n_rejects} rejection(s) today"
            + (f"; last reason: {reject['risk_code']}" if reject else ""),
        ),
        "health": (
            bool(hb)
            and not any(p["stale"] for k, p in hb.items() if k != "signals")  # optional
            and n_inc == 0,
            max((p["last_ms"] for p in hb.values()), default=None),
            f"{n_inc} open incident(s); {n_alerts} alert(s) today",
        ),
    }
    sg = hb.get("signals")
    n_sig, last_sig = (0, None)
    if table_exists(conn, "signals"):
        n_sig, last_sig = conn.execute(
            "SELECT COUNT(*), MAX(posted_ms) FROM signals WHERE posted_ms >= ?", (day,)
        ).fetchone()
    info["telegram_signals"] = (
        bool(sg) and not sg["stale"],
        last_sig or (sg["last_ms"] if sg else None),
        f"{n_sig} signal(s) read today" if sg else "not set up yet (goldctl signals-login)",
    )
    out = []
    for key, label, role in CODE_AGENTS:
        ok, at, summary = info[key]
        out.append(
            {
                "key": key,
                "label": label,
                "role": role,
                "kind": "code",
                "model": None,
                "running": ok,
                "last": {"started_ms": at, "finished_ms": at, "status": "ok" if ok else "down"}
                | {"summary": summary, "degraded": False, "failure_reason": None},
                "breaker": None,
                "breaker_failures": 0,
                "calls_today": 0,
                "failed_today": 0,
                "cost_today": 0.0,
            }
        )
    return out


def cycles(conn: sqlite3.Connection, limit: int = 30) -> list[dict[str, Any]]:
    """Latest decision cycles, newest first; the first one carries its steps."""
    out = rows(
        conn.execute(
            "SELECT cycle_id, started_ms, finished_ms, status, proposal_id, gate_reason, "
            "risk_budget, steps_json FROM brain_cycles ORDER BY started_ms DESC LIMIT ?",
            (limit,),
        )
    )
    for i, c in enumerate(out):
        steps = _loads(c.pop("steps_json"), [])
        if i == 0:
            c["steps"] = steps if isinstance(steps, list) else []
    return out


def proposals(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    out = rows(
        conn.execute(
            "SELECT proposal_id, created_ms, bot, action, side, stop_atr, target_atr, confidence, "
            "thesis, invalidation, agrees_with_signal, gate_status, gate_reason FROM proposals "
            "ORDER BY created_ms DESC LIMIT ?",
            (limit,),
        )
    )
    for p in out:
        p["thesis"] = _clip(p["thesis"], 600)
        p["invalidation"] = _clip(p["invalidation"], 300)
    return out


def trades(conn: sqlite3.Connection, now_ms: int, limit: int = 20) -> dict[str, Any]:
    recent = rows(
        conn.execute(
            "SELECT trade_id, side, volume, entry_ms, exit_ms, entry_price, exit_price, net_pnl, "
            "r_multiple, exit_reason FROM trades ORDER BY exit_ms DESC LIMIT ?",
            (limit,),
        )
    )
    day = period_start_ms("today", now_ms)
    n, net = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(net_pnl),0) FROM trades WHERE exit_ms >= ?", (day,)
    ).fetchone()
    n_all, net_all, wins = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(net_pnl),0), "
        "COALESCE(SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END),0) FROM trades"
    ).fetchone()
    return {
        "recent": recent,
        "today": {"n": n, "net_pnl": round(net, 2)},
        "all": {
            "n": n_all,
            "net_pnl": round(net_all, 2),
            "hit_rate": round(wins / n_all, 3) if n_all else None,
        },
    }


def open_positions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Fallback when the gateway is unreachable: what the table last recorded as open."""
    return rows(
        conn.execute(
            "SELECT position_id, side, volume, price_open, sl, tp, opened_ms FROM positions "
            "WHERE closed_ms IS NULL AND status='open' ORDER BY opened_ms"
        )
    )


def equity_series(conn: sqlite3.Connection, max_points: int = 300) -> list[list[float]]:
    data = conn.execute(
        "SELECT read_ms, equity FROM (SELECT read_ms, equity FROM account_snapshots "
        "WHERE equity IS NOT NULL ORDER BY read_ms DESC LIMIT 5000) ORDER BY read_ms"
    ).fetchall()
    step = max(1, len(data) // max_points)
    picked = data[::step]
    if data and picked[-1] is not data[-1]:
        picked.append(data[-1])
    return [[r[0], r[1]] for r in picked]


def news(conn: sqlite3.Connection, limit: int = 8) -> list[dict[str, Any]]:
    return rows(
        conn.execute(
            "SELECT created_ms, relevance, event_type, direction_for_gold, magnitude, confidence, "
            "summary FROM news_events ORDER BY created_ms DESC LIMIT ?",
            (limit,),
        )
    )


def calendar(conn: sqlite3.Connection, now_ms: int, limit: int = 8) -> list[dict[str, Any]]:
    if not table_exists(conn, "events"):
        return []
    return rows(
        conn.execute(
            "SELECT time_ms, title, country, impact, forecast, previous FROM events "
            "WHERE time_ms >= ? ORDER BY time_ms LIMIT ?",
            (now_ms, limit),
        )
    )


def incidents(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return rows(
        conn.execute(
            "SELECT id, opened_ms, severity, kind, summary FROM incidents WHERE closed_ms IS NULL "
            "ORDER BY opened_ms DESC LIMIT 20"
        )
    )


def costs(conn: sqlite3.Connection, now_ms: int) -> dict[str, Any]:
    def total(since: int) -> float:
        return round(
            conn.execute(
                "SELECT COALESCE(SUM(cost_usd),0) FROM llm_calls WHERE created_ms >= ?", (since,)
            ).fetchone()[0],
            4,
        )

    return {
        "today": total(period_start_ms("today", now_ms)),
        "week": total(period_start_ms("week", now_ms)),
        "all": total(0),
    }


def feed(conn: sqlite3.Connection, limit: int = 40) -> list[dict[str, Any]]:
    """One merged timeline, newest first: agent runs, cycles, trades, alerts, news."""
    items: list[dict[str, Any]] = []
    for r in conn.execute(
        "SELECT agent, started_ms, status, failure_reason, output_json FROM agent_runs "
        "ORDER BY started_ms DESC LIMIT ?",
        (limit,),
    ):
        text = summarise_output(r["agent"], _loads(r["output_json"], None))
        if r["status"] != "ok" and r["failure_reason"]:
            text = _clip(r["failure_reason"], 160)
        items.append(
            {
                "at_ms": r["started_ms"],
                "kind": "agent",
                "who": r["agent"],
                "level": "ok" if r["status"] == "ok" else "warn",
                "text": _clip(text, 220),
            }
        )
    for r in conn.execute(
        "SELECT started_ms, status, gate_reason, risk_budget FROM brain_cycles "
        "ORDER BY started_ms DESC LIMIT ?",
        (limit,),
    ):
        items.append(
            {
                "at_ms": r["started_ms"],
                "kind": "cycle",
                "who": "cycle",
                "level": "ok" if r["status"] in ("sent", "wait", "gated") else "warn",
                "text": f"Decision: {r['status']}"
                + (
                    f" ({r['gate_reason']})"
                    if r["gate_reason"] and r["gate_reason"] != r["status"]
                    else ""
                )
                + (f", risk budget {r['risk_budget']}" if r["risk_budget"] is not None else ""),
            }
        )
    for r in conn.execute(
        "SELECT exit_ms, side, net_pnl, r_multiple, exit_reason FROM trades "
        "ORDER BY exit_ms DESC LIMIT ?",
        (limit,),
    ):
        items.append(
            {
                "at_ms": r["exit_ms"],
                "kind": "trade",
                "who": "execution",
                "level": "good" if r["net_pnl"] > 0 else "bad",
                "text": f"Closed {r['side']} {r['net_pnl']:+.2f} USD ({r['exit_reason']})",
            }
        )
    for r in conn.execute(
        "SELECT created_ms, severity, kind, message FROM alerts ORDER BY created_ms DESC LIMIT ?",
        (limit,),
    ):
        items.append(
            {
                "at_ms": r["created_ms"],
                "kind": "alert",
                "who": "health",
                "level": "warn" if r["severity"] in ("warning", "warn", "info") else "bad",
                "text": _clip(f"{r['kind']}: {r['message']}", 220),
            }
        )
    for r in conn.execute(
        "SELECT created_ms, direction_for_gold, summary FROM news_events "
        "ORDER BY created_ms DESC LIMIT ?",
        (limit,),
    ):
        items.append(
            {
                "at_ms": r["created_ms"],
                "kind": "news",
                "who": "research",
                "level": "ok",
                "text": _clip(f"[{r['direction_for_gold']}] {r['summary']}", 220),
            }
        )
    items.sort(key=lambda x: x["at_ms"] or 0, reverse=True)
    return items[:limit]


# ------------------------------------------------------------------------------------ top level
def snapshot(
    conn: sqlite3.Connection, gateway: Any, now_ms: int, symbol: str = "XAUUSDm"
) -> dict[str, Any]:
    """Everything the page needs except the bars. `gateway` is GatewayClient-like or None."""
    state = None
    if gateway is not None:
        try:
            st = gateway.state()
            state = st.model_dump(mode="json") if st is not None else None
        except Exception:  # noqa: BLE001 - an unreachable gateway is a fact, not a crash
            state = None
    if state is not None:
        state.pop("owner_hash", None)
    chat_n, chat_last = conn.execute(
        "SELECT COUNT(*), MAX(created_ms) FROM chat_messages WHERE created_ms >= ?",
        (period_start_ms("today", now_ms),),
    ).fetchone()
    return {
        "now_ms": now_ms,
        "symbol": symbol,
        "processes": processes(conn, now_ms),
        "gateway": state,
        "gateway_reachable": state is not None,
        "positions": state["positions"] if state is not None else open_positions(conn),
        "incidents": incidents(conn),
        "agents": agents(conn, now_ms),
        "cycles": cycles(conn),
        "proposals": proposals(conn),
        "trades": trades(conn, now_ms),
        "equity": equity_series(conn),
        "news": news(conn),
        "calendar": calendar(conn, now_ms),
        "costs": costs(conn, now_ms),
        "chat": {"messages_today": chat_n, "last_ms": chat_last},
        "feed": feed(conn),
        "paper": paper(conn),
        "positioning": positioning(conn, now_ms),
        "veto": stored_report(conn, "veto"),
        "signals": signal_channels(conn, now_ms),
        "learning": stored_report(conn, "learning"),
    }


def signal_channels(conn: sqlite3.Connection, now_ms: int) -> dict[str, Any] | None:
    """Telegram signal channels and how their signals played out on our prices (D-061)."""
    from goldtrader.signals.report import scorecard

    return scorecard(conn, now_ms)


TIMEFRAMES = (1, 5, 15, 60)  # minutes


def bars(
    conn: sqlite3.Connection, symbol: str, minutes: int = 1, limit: int = 240
) -> dict[str, Any]:
    """Bid candles built from the stored 1-minute bars, oldest first: [time_s, o, h, l, c]."""
    if minutes not in TIMEFRAMES:
        minutes = 1
    limit = max(10, min(int(limit), 600))
    span = minutes * 60
    raw = conn.execute(
        "SELECT time_s, bid_open, bid_high, bid_low, bid_close, ask_close FROM bars "
        "WHERE symbol=? AND seconds=60 ORDER BY time_s DESC LIMIT ?",
        (symbol, limit * minutes),
    ).fetchall()
    out: list[list[float]] = []
    for r in reversed(raw):
        t = r[0] - r[0] % span
        if out and out[-1][0] == t:
            c = out[-1]
            c[2] = max(c[2], r[2])
            c[3] = min(c[3], r[3])
            c[4] = r[4]
        else:
            out.append([t, r[1], r[2], r[3], r[4]])
    return {
        "symbol": symbol,
        "minutes": minutes,
        "candles": out[-limit:],
        "last_ask": raw[0][5] if raw else None,
    }


# ------------------------------------------------------------------------------------ live view
LOCAL_CHAT_ID = 0  # same value as goldtrader.chat.local.LOCAL_CHAT_ID (not imported: isolation)
CHAT_CURSOR = "dashboard_chat_offset"
DEFAULT_CYCLE_S = 300


def live(conn: sqlite3.Connection, gateway: Any, now_ms: int) -> dict[str, Any]:
    """The small, once-a-second part: who is working right now, the cycle in flight, the tick."""
    tick = None
    if gateway is not None:
        try:
            st = gateway.state()
        except Exception:  # noqa: BLE001
            st = None
        if st is not None:
            tick = {
                "bid": st.bid,
                "ask": st.ask,
                "spread_pips": st.spread_pips,
                "session": st.session,
                "equity": st.equity,
                "day_pnl": st.day_pnl,
            }
    runs = rows(
        conn.execute(
            "SELECT run_id, agent, started_ms, finished_ms, status, output_json FROM agent_runs "
            "WHERE started_ms >= ? OR (agent='researcher' AND finished_ms IS NULL "
            "AND started_ms >= ?) ORDER BY started_ms",
            (now_ms - 15 * 60_000, now_ms - running_window_ms("researcher")),
        )
    )
    for r in runs:
        r["running"] = r["finished_ms"] is None and now_ms - r["started_ms"] < running_window_ms(
            r["agent"]
        )
        out = _loads(r.pop("output_json"), None)
        r["summary"] = "" if r["running"] else summarise_output(r["agent"], out)
    two = rows(
        conn.execute(
            "SELECT cycle_id, started_ms, finished_ms, status, gate_reason, risk_budget, steps_json "
            "FROM brain_cycles ORDER BY started_ms DESC LIMIT 2"
        )
    )
    cycle = None
    every_s = DEFAULT_CYCLE_S
    if two:
        cycle = two[0]
        steps = _loads(cycle.pop("steps_json"), [])
        cycle["steps"] = steps if isinstance(steps, list) else []
        cycle["running"] = (
            cycle["finished_ms"] is None and now_ms - cycle["started_ms"] < RUNNING_WINDOW_MS
        )
        if len(two) == 2:
            gap = round((two[0]["started_ms"] - two[1]["started_ms"]) / 1000)
            if 30 <= gap <= 3600:
                every_s = gap
    return {
        "now_ms": now_ms,
        "tick": tick,
        "processes": processes(conn, now_ms),
        "runs": runs,
        "cycle": cycle,
        "cycle_every_s": every_s,
    }


def chat(conn: sqlite3.Connection, after_id: int = 0, limit: int = 60) -> dict[str, Any]:
    """The dashboard's own conversation (chat id 0) and what is still waiting for the brain."""
    if not table_exists(conn, "dashboard_chat_inbox"):
        return {"ready": False, "messages": [], "waiting": [], "thinking": False}
    msgs = rows(
        conn.execute(
            "SELECT id, created_ms, role, text FROM (SELECT id, created_ms, role, text FROM "
            "chat_messages WHERE chat_id=? AND id > ? ORDER BY id DESC LIMIT ?) ORDER BY id",
            (LOCAL_CHAT_ID, int(after_id), int(limit)),
        )
    )
    cur = conn.execute("SELECT value FROM notify_cursors WHERE name=?", (CHAT_CURSOR,)).fetchone()
    start = int(cur[0]) if cur else 0
    queued = rows(
        conn.execute(
            "SELECT id, created_ms, text FROM dashboard_chat_inbox WHERE id >= ? ORDER BY id",
            (start,),
        )
    )
    # a question the brain has picked up is already in chat_messages while the model answers it
    taken = {
        r[0]
        for r in conn.execute(
            "SELECT update_id FROM chat_messages WHERE chat_id=? AND update_id >= ?",
            (LOCAL_CHAT_ID, start),
        )
    }
    return {
        "ready": True,
        "messages": msgs,
        "waiting": [q for q in queued if q["id"] not in taken],
        "thinking": any(q["id"] in taken for q in queued),
    }


# --------------------------------------------------------------------------------- time machine
TM_STALE_MS = 15 * 60_000  # a "running" row older than this lost its process


def timemachine_list(
    conn: sqlite3.Connection, now_ms: int, limit: int = 20
) -> list[dict[str, Any]]:
    """Newest runs first, with the headline numbers but without the heavy result body."""
    if not table_exists(conn, "timemachine_runs"):
        return []
    out = rows(
        conn.execute(
            "SELECT id, created_ms, finished_ms, status, params_json, error, "
            "json_extract(result_json, '$.metrics.n_trades') AS n_trades, "
            "json_extract(result_json, '$.metrics.net_pnl') AS net_pnl, "
            "json_extract(result_json, '$.metrics.net_return_pct') AS net_return_pct "
            "FROM timemachine_runs ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    )
    for r in out:
        r["params"] = _loads(r.pop("params_json"), {})
        if r["status"] == "running" and now_ms - r["created_ms"] > TM_STALE_MS:
            r["status"], r["error"] = "error", "the run did not finish"
    return out


def timemachine_get(conn: sqlite3.Connection, run_id: int) -> dict[str, Any] | None:
    if not table_exists(conn, "timemachine_runs"):
        return None
    r = _one(
        conn,
        "SELECT id, created_ms, finished_ms, status, params_json, result_json, error "
        "FROM timemachine_runs WHERE id=?",
        (int(run_id),),
    )
    if r is None:
        return None
    r["params"] = _loads(r.pop("params_json"), {})
    r["result"] = _loads(r.pop("result_json"), None)
    return r


# ------------------------------------------------------------------------------- paper candidates
def paper(conn: sqlite3.Connection, limit: int = 30) -> list[dict[str, Any]]:
    """Strategies simulated on live bars next to the live system (D-059), with results so far."""
    if not table_exists(conn, "paper_candidates"):
        return []
    out = rows(
        conn.execute(
            "SELECT bundle_id, kind, params_json, label, created_ms, active FROM paper_candidates "
            "ORDER BY created_ms"
        )
    )
    for c in out:
        c["params"] = _loads(c.pop("params_json"), {})
        c["active"] = bool(c["active"])
        trades = rows(
            conn.execute(
                "SELECT side, entry_ms, exit_ms, entry_price, exit_price, sl, tp, net_pnl, "
                "r_multiple, exit_reason, status FROM shadow_trades WHERE bundle_id=? "
                "ORDER BY entry_ms DESC LIMIT ?",
                (c["bundle_id"], limit),
            )
        )
        n, net, wins, mean_r = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(net_pnl),0), "
            "COALESCE(SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END),0), AVG(r_multiple) "
            "FROM shadow_trades WHERE bundle_id=? AND status='closed'",
            (c["bundle_id"],),
        ).fetchone()
        c["closed"] = n
        c["net_pnl"] = round(net, 2)
        c["wins"] = wins
        c["mean_r"] = None if mean_r is None else round(mean_r, 3)
        c["open"] = [t for t in trades if t["status"] == "open"]
        c["recent"] = [t for t in trades if t["status"] == "closed"]
    return out


# ------------------------------------------------------------------- positioning and veto report
def positioning(conn: sqlite3.Connection, now_ms: int) -> dict[str, Any] | None:
    """Latest CFTC gold futures positioning against the last ~3 years (D-060)."""
    if not table_exists(conn, "cot_reports"):
        return None
    got = conn.execute(
        "SELECT report_date, mm_long, mm_short FROM cot_reports ORDER BY report_date DESC LIMIT 156"
    ).fetchall()
    if len(got) < 2:
        return None
    nets = [int(r[1]) - int(r[2]) for r in got]
    return {
        "report_date": got[0][0],
        "net": nets[0],
        "change": nets[0] - nets[1],
        "percentile": round(100.0 * sum(1 for n in nets if n < nets[0]) / (len(nets) - 1)),
        "reports": len(nets),
        "history": [[r[0], n] for r, n in zip(got, nets, strict=True)][:52][::-1],
    }


def company(conn: sqlite3.Connection) -> dict[str, Any]:
    """The Company page (2026-12-02): the latest daily statement, the last 14 days, the tested
    setups, the CEO's decisions and targets, and what waits for the owner."""
    out: dict[str, Any] = {
        "today": stored_report(conn, "company:latest"),
        "history": [],
        "setups": [],
        "decisions": [],
        "asks": [],
        "targets": [],
    }
    if table_exists(conn, "stored_reports"):
        for (body,) in conn.execute(
            "SELECT body_json FROM stored_reports WHERE name LIKE 'company:2%' "
            "ORDER BY name DESC LIMIT 14"
        ):
            rep = _loads(body, None)
            if isinstance(rep, dict):
                out["history"].append(
                    {
                        "day": rep.get("day"),
                        "final": rep.get("final"),
                        "books": rep.get("books"),
                        "demo_net_usd": rep.get("demo_net_usd"),
                        "ai_usd": (rep.get("costs") or {}).get("day_usd"),
                        "tested": (rep.get("research") or {}).get("tested_day"),
                        "looks": rep.get("looks"),
                    }
                )
    if table_exists(conn, "setups"):
        for r in conn.execute(
            "SELECT id, agent, name, passes, status, tested_ms, result_json FROM setups "
            "ORDER BY passes DESC, tested_ms DESC LIMIT 60"
        ):
            res = _loads(r[6], {}) or {}
            out["setups"].append(
                {
                    "id": r[0],
                    "by": r[1],
                    "name": r[2],
                    "passes": bool(r[3]),
                    "status": r[4],
                    "tested_ms": r[5],
                    "trades": res.get("n"),
                    "won_pct": res.get("won_pct"),
                    "mean_r": res.get("mean_r"),
                    "why_not": res.get("why_not"),
                }
            )
    if table_exists(conn, "ceo_decisions"):
        out["decisions"] = [
            {"at_ms": r[0], "by": r[1], "decision": r[2], "reason": r[3]}
            for r in conn.execute(
                "SELECT at_ms, by, decision, reason FROM ceo_decisions ORDER BY at_ms DESC LIMIT 30"
            )
        ]
    if table_exists(conn, "owner_asks"):
        out["asks"] = [
            {"id": r[0], "created_ms": r[1], "text": r[2]}
            for r in conn.execute(
                "SELECT id, created_ms, text FROM owner_asks WHERE closed_ms IS NULL ORDER BY id"
            )
        ]
    if table_exists(conn, "company_settings"):
        r = conn.execute("SELECT value_json FROM company_settings WHERE key='targets'").fetchone()
        got = _loads(r[0], []) if r else []
        out["targets"] = got if isinstance(got, list) else []
    return out


def stored_report(conn: sqlite3.Connection, name: str) -> dict[str, Any] | None:
    if not table_exists(conn, "stored_reports"):
        return None
    r = conn.execute("SELECT body_json FROM stored_reports WHERE name=?", (name,)).fetchone()
    return _loads(r[0], None) if r else None


# ----------------------------------------------------------------------- trades page (D-083)
PERIODS = ("today", "week", "month", "all")
R_BUCKETS: tuple[tuple[str, float, float], ...] = (
    ("under -1", -1e9, -1.0),
    ("-1 to -0.5", -1.0, -0.5),
    ("-0.5 to 0", -0.5, 0.0),
    ("0 to 0.5", 0.0, 0.5),
    ("0.5 to 1", 0.5, 1.0),
    ("1 to 2", 1.0, 2.0),
    ("over 2", 2.0, 1e9),
)
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def period_from_ms(period: str, now_ms: int) -> int:
    if period in ("today", "week"):
        return period_start_ms(period, now_ms)
    if period == "month":
        d = datetime.fromtimestamp(now_ms / 1000, tz=UTC)
        return int(d.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)
    return 0


def ai_opinion(conn: sqlite3.Connection, at_ms: int | None) -> str:
    """What the Strategy agent said in the decision made at `at_ms`: agree / low_confidence /
    wait / unavailable. The same rule as `report/veto.py:ai_opinion` (not imported: this process
    loads no trading code)."""
    if at_ms is None:
        return "unavailable"
    p = conn.execute(
        "SELECT bot, action, gate_reason FROM proposals WHERE bot LIKE 'strategy%' "
        "AND created_ms BETWEEN ? AND ? ORDER BY ABS(created_ms - ?) LIMIT 1",
        (at_ms - 60_000, at_ms + 5_000, at_ms),
    ).fetchone()
    if p is None or p["bot"] != "strategy":
        return "unavailable"
    if p["action"] != "enter":
        return "wait"
    return "low_confidence" if (p["gate_reason"] or "").startswith("confidence") else "agree"


def _group(out: dict[str, dict[str, Any]], key: str, t: dict[str, Any]) -> None:
    g = out.setdefault(key, {"n": 0, "wins": 0, "net": 0.0, "sum_r": 0.0})
    g["n"] += 1
    g["wins"] += 1 if t["net_pnl"] > 0 else 0
    g["net"] = round(g["net"] + t["net_pnl"], 2)
    g["sum_r"] = round(g["sum_r"] + (t["r_multiple"] or 0.0), 3)


def trade_stats(ts: list[dict[str, Any]]) -> dict[str, Any]:
    """Summary and breakdowns of closed trades given oldest first. Money is net of all costs."""
    wins = [t["net_pnl"] for t in ts if t["net_pnl"] > 0]
    losses = [t["net_pnl"] for t in ts if t["net_pnl"] <= 0]
    rs = [t["r_multiple"] for t in ts if t["r_multiple"] is not None]
    by: dict[str, dict[str, dict[str, Any]]] = {
        k: {} for k in ("exit_reason", "hour", "weekday", "side", "ai")
    }
    hist = {name: 0 for name, _lo, _hi in R_BUCKETS}
    curve: list[list[float]] = []
    cum = peak = max_dd = 0.0
    cost = {"spread": 0.0, "slippage": 0.0, "commission": 0.0, "swap": 0.0}
    held = 0.0
    for t in ts:
        cum += t["net_pnl"]
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
        curve.append([t["exit_ms"], round(cum, 2), round(cum - peak, 2)])
        entry = datetime.fromtimestamp(t["entry_ms"] / 1000, tz=UTC)
        _group(by["exit_reason"], str(t["exit_reason"] or "unknown"), t)
        _group(by["hour"], f"{entry.hour:02d}", t)
        _group(by["weekday"], WEEKDAYS[entry.weekday()], t)
        _group(by["side"], t["side"], t)
        _group(by["ai"], t["ai"], t)
        if t["r_multiple"] is not None:
            for name, lo, hi in R_BUCKETS:
                if lo <= t["r_multiple"] < hi:
                    hist[name] += 1
                    break
        cost["spread"] += t["spread_cost"] or 0.0
        cost["slippage"] += t["slippage_cost"] or 0.0
        cost["commission"] += t["commission"] or 0.0
        cost["swap"] += t["swap"] or 0.0
        held += (t["exit_ms"] - t["entry_ms"]) / 60_000
    n = len(ts)
    cost = {k: round(v, 2) for k, v in cost.items()}
    cost["total"] = round(cost["spread"] + cost["slippage"] + cost["commission"] - cost["swap"], 2)
    return {
        "n": n,
        "wins": len(wins),
        "losses": len(losses),
        "hit_rate": round(len(wins) / n, 3) if n else None,
        "net": round(sum(t["net_pnl"] for t in ts), 2),
        "avg_win": round(sum(wins) / len(wins), 2) if wins else None,
        "avg_loss": round(sum(losses) / len(losses), 2) if losses else None,
        "profit_factor": round(sum(wins) / -sum(losses), 2) if wins and sum(losses) < 0 else None,
        "expectancy_usd": round(sum(t["net_pnl"] for t in ts) / n, 2) if n else None,
        "expectancy_r": round(sum(rs) / len(rs), 3) if rs else None,
        "best": max((t["net_pnl"] for t in ts), default=None),
        "worst": min((t["net_pnl"] for t in ts), default=None),
        "max_drawdown_usd": round(max_dd, 2),
        "avg_hold_min": round(held / n, 1) if n else None,
        "costs": cost,
        "curve": curve,
        "by": by,
        "r_hist": [[name, hist[name]] for name, _lo, _hi in R_BUCKETS],
    }


def trades_page(conn: sqlite3.Connection, now_ms: int, period: str = "all") -> dict[str, Any]:
    """Every closed trade of the period with the Strategy agent's opinion at entry, and the
    statistics of the period. At most the latest 2,000 trades."""
    if period not in PERIODS:
        period = "all"
    ts = rows(
        conn.execute(
            "SELECT t.trade_id, t.position_id, t.bundle_id, t.side, t.volume, t.entry_ms, "
            "t.exit_ms, t.entry_price, t.exit_price, t.gross_pnl, t.spread_cost, t.slippage_cost, "
            "t.commission, t.swap, t.net_pnl, t.r_multiple, t.exit_reason, t.risk_pct_of_equity, "
            "p.created_ms AS decided_ms, p.bot AS opened_by FROM trades t "
            "LEFT JOIN proposals p ON p.proposal_id = t.proposal_id "
            "WHERE t.exit_ms >= ? ORDER BY t.exit_ms DESC LIMIT 2000",
            (period_from_ms(period, now_ms),),
        )
    )[::-1]
    for t in ts:
        t["ai"] = ai_opinion(conn, t["decided_ms"])
    return {"period": period, "now_ms": now_ms, "stats": trade_stats(ts), "trades": ts[::-1]}


def trade_detail(conn: sqlite3.Connection, symbol: str, trade_id: str) -> dict[str, Any] | None:
    """One closed trade end to end: the decision that opened it, every order request with its
    slippage, the stop's moves, the price around it, and how far it went for and against."""
    t = _one(conn, "SELECT * FROM trades WHERE trade_id=?", (trade_id,))
    if t is None:
        return None
    pos = _one(conn, "SELECT * FROM positions WHERE position_id=?", (t["position_id"],)) or {}
    opened = _one(
        conn,
        "SELECT proposal_id, created_ms, bot, action, side, stop_atr, target_atr, confidence, "
        "thesis, gate_status, gate_reason FROM proposals WHERE proposal_id=?",
        (t["proposal_id"],),
    )
    at = opened["created_ms"] if opened else None
    agent = None
    cycle = None
    if at is not None:
        agent = _one(
            conn,
            "SELECT created_ms, bot, action, side, confidence, thesis, invalidation, gate_reason "
            "FROM proposals WHERE bot LIKE 'strategy%' AND created_ms BETWEEN ? AND ? "
            "ORDER BY ABS(created_ms - ?) LIMIT 1",
            (at - 60_000, at + 5_000, at),
        )
        c = _one(
            conn,
            "SELECT cycle_id, started_ms, finished_ms, status, gate_reason, risk_budget, "
            "steps_json FROM brain_cycles WHERE started_ms BETWEEN ? AND ? "
            "ORDER BY ABS(started_ms - ?) LIMIT 1",
            (at - 5_000, at + 5_000, at),
        )
        if c is not None:
            c["steps"] = _loads(c.pop("steps_json"), [])
            cycle = c
    orders: list[dict[str, Any]] = []
    stops: list[list[float]] = []
    if pos.get("initial_stop"):
        stops.append([t["entry_ms"], pos["initial_stop"]])
    for o in conn.execute(
        "SELECT sent_ms, kind, stage, retcode, risk_code, requested_price, filled_price, "
        "slippage_points, volume, request_json, intent_id FROM order_attempts "
        "WHERE position_id=? OR (intent_id IS NOT NULL AND intent_id=?) ORDER BY sent_ms, id",
        (t["position_id"], pos.get("intent_id")),
    ):
        o = dict(o)
        req = _loads(o.pop("request_json"), {})
        o["sl"] = req.get("sl") or None
        o["trail"] = str(o.pop("intent_id") or "").startswith("trail:")
        orders.append(o)
        if o["kind"] == "sltp" and o["retcode"] == 10009 and o["sl"]:
            stops.append([o["sent_ms"], o["sl"]])
    lo_s, hi_s = t["entry_ms"] // 1000 - 2700, t["exit_ms"] // 1000 + 1800
    raw = conn.execute(
        "SELECT time_s, bid_open, bid_high, bid_low, bid_close, ask_high, ask_low FROM bars "
        "WHERE symbol=? AND seconds=60 AND time_s BETWEEN ? AND ? ORDER BY time_s",
        (symbol, lo_s, hi_s),
    ).fetchall()
    span = next((m for m in TIMEFRAMES if len(raw) / m <= 600), 60) * 60
    candles: list[list[float]] = []
    best = worst = 0.0
    long_ = t["side"] == "long"
    for r in raw:
        k = r[0] - r[0] % span
        if candles and candles[-1][0] == k:
            c2 = candles[-1]
            c2[2], c2[3], c2[4] = max(c2[2], r[2]), min(c2[3], r[3]), r[4]
        else:
            candles.append([k, r[1], r[2], r[3], r[4]])
        if t["entry_ms"] // 1000 <= r[0] <= t["exit_ms"] // 1000:
            if long_:
                best = max(best, r[2] - t["entry_price"])
                worst = max(worst, t["entry_price"] - r[3])
            else:
                best = max(best, t["entry_price"] - r[6])
                worst = max(worst, r[5] - t["entry_price"])
    dist = abs(t["entry_price"] - pos["initial_stop"]) if pos.get("initial_stop") else None
    return {
        "trade": t,
        "position": {
            k: pos.get(k) for k in ("initial_stop", "sl", "tp", "risk_pct", "risk_usd", "source")
        },
        "ai": ai_opinion(conn, at),
        "opened_by": opened,
        "agent": agent,
        "cycle": cycle,
        "orders": orders,
        "stops": stops,
        "candles": candles,
        "candle_minutes": span // 60,
        "excursion": {
            "mfe": round(best, 3),
            "mae": round(worst, 3),
            "mfe_r": round(best / dist, 2) if dist else None,
            "mae_r": round(worst / dist, 2) if dist else None,
            "stop_distance": round(dist, 3) if dist else None,
        },
    }


def results_by_bundle(conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    """Closed trades of the account per strategy id (bundle)."""
    out: dict[str, dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT COALESCE(bundle_id, 'unknown') AS b, COUNT(*) AS n, "
        "SUM(CASE WHEN net_pnl > 0 THEN 1 ELSE 0 END) AS wins, SUM(net_pnl) AS net, "
        "AVG(r_multiple) AS mean_r, MIN(entry_ms) AS first_ms FROM trades GROUP BY 1"
    ):
        out[r["b"]] = {
            "n": r["n"],
            "wins": r["wins"],
            "net": round(r["net"] or 0.0, 2),
            "mean_r": None if r["mean_r"] is None else round(r["mean_r"], 3),
            "first_ms": r["first_ms"],
        }
    return out


# ------------------------------------------------------------------ risk and health (D-083)
def _meter(
    key: str, label: str, used: float | None, limit: float | None, unit: str, text: str
) -> dict:
    pct = None if used is None or not limit else max(0.0, min(1.0, used / limit))
    return {
        "key": key,
        "label": label,
        "used": None if used is None else round(used, 2),
        "limit": limit,
        "unit": unit,
        "pct": None if pct is None else round(pct, 3),
        "text": text,
    }


def risk_page(
    conn: sqlite3.Connection, now_ms: int, state: dict[str, Any] | None, limits: dict[str, Any]
) -> dict[str, Any]:
    """Every limit next to how much of it is used right now, and why entries were refused in the
    last 7 days. `state` is the gateway's view (None when it cannot be reached)."""
    g, r = state or {}, limits or {}
    meters: list[dict[str, Any]] = []
    if r:
        eq, day0, week0, peak = (
            g.get("equity"),
            g.get("start_equity_day"),
            g.get("start_equity_week"),
            g.get("equity_peak"),
        )
        day_cap = day0 * r["daily_loss_pct"] / 100 if day0 else None
        week_cap = week0 * r["weekly_loss_pct"] / 100 if week0 else None
        meters.append(
            _meter(
                "day",
                "Loss today",
                max(0.0, -g["day_pnl"]) if "day_pnl" in g else None,
                day_cap,
                "USD",
                f"New entries stop for the day once the account is down {r['daily_loss_pct']}% from where "
                "it started the day (counting open trades).",
            )
        )
        meters.append(
            _meter(
                "week",
                "Loss this week",
                max(0.0, -g["week_pnl"]) if "week_pnl" in g else None,
                week_cap,
                "USD",
                f"New entries stop for the week once the account is down {r['weekly_loss_pct']}% from "
                "where it started the week.",
            )
        )
        dd = (peak - eq) / peak * 100 if peak and eq is not None else None
        meters.append(
            _meter(
                "drawdown",
                "Fall from the highest equity",
                None if dd is None else max(0.0, dd),
                r["max_drawdown_pct"],
                "%",
                "At this fall the kill switch closes everything and stops trading until you reset it.",
            )
        )
        meters.append(
            _meter(
                "positions",
                "Open positions",
                g.get("open_positions"),
                r["max_positions"],
                "",
                "A new entry is refused while this many positions are already open.",
            )
        )
        meters.append(
            _meter(
                "spread",
                "Spread now",
                g.get("spread_pips"),
                r["max_spread_pips"],
                "pips",
                "No entry while the gap between buy and sell price is above this.",
            )
        )
        meters.append(
            _meter(
                "losses",
                "Losses in a row",
                g.get("consecutive_losses"),
                r["consecutive_loss_pause"],
                "",
                f"After this many losing trades in a row, entries pause for {r['cooldown_min']} minutes.",
            )
        )
        open_risk = conn.execute(
            "SELECT MAX(risk_pct) FROM positions WHERE status='open'"
        ).fetchone()[0]
        meters.append(
            _meter(
                "trade",
                "Risk on the open trade",
                open_risk,
                r["risk_per_trade_pct"],
                "% of account",
                "The most one trade may lose if its stop is hit. An entry that would risk more is refused.",
            )
        )
    week = now_ms - 7 * 86_400_000
    refused: dict[str, int] = {}
    for code, n in conn.execute(
        "SELECT risk_code, COUNT(*) FROM intents WHERE risk_code IS NOT NULL AND created_ms >= ? "
        "GROUP BY 1",
        (week,),
    ):
        refused[code] = refused.get(code, 0) + n
    for reason, n in conn.execute(
        "SELECT gate_reason, COUNT(*) FROM proposals WHERE gate_status='gated' AND created_ms >= ? "
        "AND gate_reason IS NOT NULL GROUP BY 1",
        (week,),
    ):
        key = "confidence" if reason.startswith("confidence") else reason
        refused[key] = refused.get(key, 0) + n
    cooldown = int(g.get("cooldown_until_ms") or 0)
    return {
        "now_ms": now_ms,
        "reachable": state is not None,
        "limits": r,
        "meters": meters,
        "cooldown_until_ms": cooldown if cooldown > now_ms else 0,
        "kill_switch": bool(g.get("kill_switch")),
        "paused": bool(g.get("paused")),
        "entries_allowed": bool(g.get("entries_allowed")),
        "session": g.get("session"),
        "refused": sorted(refused.items(), key=lambda kv: -kv[1]),
    }


def health_page(conn: sqlite3.Connection, now_ms: int) -> dict[str, Any]:
    """How reliably the system has been running: processes, the go-live checklist, alerts,
    incidents, and what the AI calls cost per day and agent."""
    week = now_ms - 7 * 86_400_000
    cost_rows = rows(
        conn.execute(
            "SELECT strftime('%Y-%m-%d', created_ms / 1000, 'unixepoch') AS day, agent, "
            "COUNT(*) AS calls, SUM(cost_usd) AS cost, "
            "SUM(CASE WHEN status != 'ok' THEN 1 ELSE 0 END) AS failed "
            "FROM llm_calls WHERE created_ms >= ? GROUP BY 1, 2 ORDER BY 1 DESC, 4 DESC",
            (week,),
        )
    )
    days: dict[str, dict[str, Any]] = {}
    for c in cost_rows:
        d = days.setdefault(
            c["day"], {"day": c["day"], "cost": 0.0, "calls": 0, "failed": 0, "agents": []}
        )
        d["cost"] = round(d["cost"] + (c["cost"] or 0.0), 4)
        d["calls"] += c["calls"]
        d["failed"] += c["failed"]
        d["agents"].append(
            {"agent": c["agent"], "calls": c["calls"], "cost": round(c["cost"] or 0.0, 4)}
        )
    exits = (
        rows(
            conn.execute(
                "SELECT process, exit_code, started_ms, exited_ms, reason FROM process_exits "
                "ORDER BY exited_ms DESC LIMIT 30"
            )
        )
        if table_exists(conn, "process_exits")
        else []
    )
    return {
        "now_ms": now_ms,
        "processes": processes(conn, now_ms),
        "golive": stored_report(conn, "golive"),
        "exits": exits,
        "alerts": rows(
            conn.execute(
                "SELECT created_ms, severity, kind, message, delivered_ms FROM alerts "
                "WHERE kind != 'channel_signal' ORDER BY id DESC LIMIT 40"
            )
        ),
        "incidents": rows(
            conn.execute(
                "SELECT opened_ms, severity, kind, summary, acknowledged_ms, closed_ms "
                "FROM incidents ORDER BY id DESC LIMIT 30"
            )
        ),
        "ai_cost": list(days.values()),
    }


def commands(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    """The latest owner commands sent from this page and what became of them."""
    if not table_exists(conn, "dashboard_commands"):
        return []
    return rows(
        conn.execute(
            "SELECT id, created_ms, kind, position_id, status, detail, handled_ms "
            "FROM dashboard_commands ORDER BY id DESC LIMIT ?",
            (limit,),
        )
    )


# ------------------------------------------------------------------ research lab (D-085)
LAB_GATES = ("trades", "periods", "robust", "luck", "blind")


def lab(conn: sqlite3.Connection, now_ms: int) -> dict[str, Any] | None:
    """The research lab's notebook for the page: the funnel, the latest sessions, the rules that
    got furthest, where rules fail and what was learned. None before the lab has ever run."""
    if not table_exists(conn, "research_ideas"):
        return None
    funnel = {"proposed": 0, "tested": 0, "awaiting_blind": 0, "on_paper": 0}
    funnel.update(dict.fromkeys(LAB_GATES, 0))
    fails: dict[str, int] = {}
    by_source: dict[str, dict[str, int]] = {}
    for status, gate, failed_at, paper, tested, source in conn.execute(
        "SELECT status, gate, failed_at, paper_bundle, tested_ms, source FROM research_ideas"
    ):
        funnel["proposed"] += 1
        funnel["tested"] += tested is not None
        for i, g in enumerate(LAB_GATES, 1):
            funnel[g] += gate >= i
        funnel["awaiting_blind"] += status == "awaiting_blind"
        funnel["on_paper"] += paper is not None
        if failed_at:
            fails[failed_at] = fails.get(failed_at, 0) + 1
        s_ = by_source.setdefault(source, {"n": 0, "past_periods": 0})
        s_["n"] += 1
        s_["past_periods"] += gate >= 2

    def idea(r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["spec"] = _loads(d.pop("spec_json"), {})
        d["results"] = _loads(d.pop("results_json"), None)
        return d

    cols = (
        "id, created_ms, tested_ms, source, spec_json, what, rationale, expectation, status, gate, "
        "failed_at, results_json, lesson, paper_bundle"
    )
    best = [
        idea(r)
        for r in conn.execute(
            f"SELECT {cols} FROM research_ideas WHERE tested_ms IS NOT NULL OR gate >= 2 "  # noqa: S608
            "ORDER BY gate DESC, id DESC LIMIT 20"
        )
    ]
    lessons = rows(
        conn.execute(
            "SELECT id, what, lesson, status, gate, tested_ms FROM research_ideas "
            "WHERE lesson IS NOT NULL ORDER BY tested_ms DESC LIMIT 20"
        )
    )
    runs = rows(
        conn.execute(
            "SELECT id, started_ms, finished_ms, status, proposed, tested, passed_gate2, "
            "passed_gate4, cost_usd FROM research_runs ORDER BY id DESC LIMIT 10"
        )
    )
    return {
        "now_ms": now_ms,
        "funnel": funnel,
        "fails": sorted(fails.items(), key=lambda kv: -kv[1]),
        "by_source": by_source,
        "best": best,
        "lessons": lessons,
        "runs": runs,
        "running": any(r["status"] == "running" for r in runs),
    }


# ------------------------------------------------------------------------------- trading floor
# D-099: the live page that shows the team at work. (key in agent_runs, name, what it does).
FLOOR_DESKS: tuple[tuple[str, str, str], ...] = (
    ("research", "News desk", "Reads the news and marks what matters for gold"),
    ("review", "Reviewer", "Goes over every closed trade and writes the lesson"),
    ("daily_brief", "Briefing", "Writes the daily and weekly brief"),
    ("chat", "Assistant", "Answers the owner here and on Telegram"),
    (
        "researcher",
        "Researcher",
        "Tests the Head trader's ideas on years of history and writes the skills that hold",
    ),
    ("coach", "Coach", "Scores every agent on the measured facts and advises the Head trader"),
)
RESEARCH_RUNNING_MS = 2 * 3_600_000  # a question worked on for longer than this is abandoned
FLOOR_OLD: tuple[tuple[str, str, str], ...] = (
    ("strategy", "Strategy agent", "Said yes or no to a code signal"),
    ("risk_advisor", "Risk advisor", "Advised a risk budget each cycle"),
    # nothing reads their output while the Head trader decides: the nightly run does its
    # code steps only (the Coach scored both 2 of 5 for cost with no use)
    ("nightly_review", "Night analyst", "Each night: what the results say, as a playbook"),
    ("strategy_ideas", "Idea desk", "Each night: new variations to try on paper"),
)
FLOOR_CODE: tuple[tuple[str, str, str], ...] = (
    (
        "gateway",
        "Risk desk",
        "Code: checks every order against the limits, the only way to the broker",
    ),
    ("brain", "Floor manager", "Code: wakes the agents and keeps the record"),
    ("signals", "Channel watch", "Code: reads the Telegram signal channels"),
)
FLOOR_NEXT: tuple[tuple[str, str], ...] = ()  # everyone planned has been hired
HEAD = "head_trader"
# D-100: what the Head trader is measured against. The rule that traded this account before it
# (1-minute trend flip, stop 5.5 and target 16.5 x ATR) keeps trading on paper, same lot.
BENCHMARK = "paper_flip_wide"


def scoreboard(conn: sqlite3.Connection) -> dict[str, Any]:
    """The Head trader against the old rule on paper, from the moment the Head trader started.
    Closed trades only. Doing nothing is the third line: zero."""
    since = conn.execute(
        "SELECT MIN(started_ms) FROM agent_runs WHERE agent=?", (HEAD,)
    ).fetchone()[0]
    if since is None:
        return {"since_ms": None, "rows": []}

    def line(name: str, what: str, sql: str, args: tuple) -> dict[str, Any]:
        n, wins, net, sum_r = conn.execute(sql, args).fetchone()
        return {
            "name": name,
            "what": what,
            "trades": n,
            "won": int(wins),
            "net_usd": round(float(net), 2),
            "total_r": round(float(sum_r), 2),
        }

    agg = (
        "SELECT COUNT(*), COALESCE(SUM(net_pnl > 0), 0), COALESCE(SUM(net_pnl), 0), "
        "COALESCE(SUM(r_multiple), 0) FROM "
    )
    rows_ = [
        line(
            "Head trader",
            "real demo trades it opened",
            agg + "trades WHERE bundle_id=? AND entry_ms >= ?",
            (HEAD, since),
        )
    ]
    if table_exists(conn, "shadow_trades"):
        rows_.append(
            line(
                "The old rule",
                "on paper, same lot: the rule that traded before",
                agg + "shadow_trades WHERE bundle_id=? AND entry_ms >= ? AND exit_ms IS NOT NULL",
                (BENCHMARK, since),
            )
        )
    rows_.append(
        {
            "name": "Doing nothing",
            "what": "no trades, no costs",
            "trades": 0,
            "won": 0,
            "net_usd": 0.0,
            "total_r": 0.0,
        }  # fmt: skip
    )
    return {"since_ms": since, "rows": rows_}


def _floor_run(conn: sqlite3.Connection, agent: str, now_ms: int, day_ms: int) -> dict[str, Any]:
    r = _one(
        conn,
        "SELECT started_ms, finished_ms, status, output_json FROM agent_runs WHERE agent=? "
        "ORDER BY started_ms DESC LIMIT 1",
        (agent,),
    )
    n, cost = conn.execute(
        "SELECT COUNT(DISTINCT run_id), COALESCE(SUM(cost_usd), 0) FROM llm_calls "
        "WHERE agent=? AND created_ms >= ?",
        (agent, day_ms),
    ).fetchone()
    out = {"working": False, "last_ms": None, "status": None, "text": ""}
    if r is not None:
        working = r["finished_ms"] is None and now_ms - r["started_ms"] < running_window_ms(agent)
        out = {
            "working": working,
            "last_ms": r["started_ms"],
            "status": r["status"],
            "text": "" if working else summarise_output(agent, _loads(r["output_json"], None)),
        }
    return {**out, "runs_today": n, "cost_today": round(cost, 4)}


MEETING_RUNNING_MS = 30 * 60_000  # a meeting 'running' for longer than this did not finish


def _floor_meetings(conn: sqlite3.Connection, now_ms: int) -> dict[str, Any]:
    """The meeting in progress, the last five that finished (with reports, scores and what was
    decided, from the minutes) and the guidance that stands for each agent."""
    out: dict[str, Any] = {
        "meeting": {"running": False, "id": None, "kind": None, "started_ms": None},
        "meetings": [],
        "meetings_held": 0,
        "guidance": {},
        "scores": {},
    }
    if table_exists(conn, "meetings"):
        now = _one(
            conn,
            "SELECT id, kind, started_ms FROM meetings WHERE status='running' AND started_ms > ? "
            "ORDER BY id DESC LIMIT 1",
            (now_ms - MEETING_RUNNING_MS,),
        )
        if now is not None:
            out["meeting"] = {"running": True, **now}
        out["meetings_held"] = conn.execute(
            "SELECT COUNT(*) FROM meetings WHERE status != 'running'"
        ).fetchone()[0]
        for m in rows(
            conn.execute(
                "SELECT id, kind, reason, started_ms, finished_ms, status, summary, cost_usd, "
                "minutes_json FROM meetings WHERE status != 'running' ORDER BY id DESC LIMIT 5"
            )
        ):
            minutes = _loads(m.pop("minutes_json"), {})
            minutes = minutes if isinstance(minutes, dict) else {}
            dec = minutes.get("decisions") if isinstance(minutes.get("decisions"), dict) else {}
            m["reports"] = [
                {"agent": r.get("agent"), "said": r.get("said"), "suggestion": r.get("suggestion")}
                for r in minutes.get("reports") or []
                if isinstance(r, dict)
            ]
            m["scores"] = [
                {"agent": s.get("agent"), "score": s.get("score"), "why": s.get("why")}
                for s in minutes.get("scores") or []
                if isinstance(s, dict)
            ]
            # what was decided, each marked with whether code applied it
            done = minutes.get("applied") if isinstance(minutes.get("applied"), dict) else None
            took = list((done or {}).get("guidance") or [])
            asked = list((done or {}).get("questions") or [])
            guidance = []
            for g in dec.get("guidance") or []:
                if not isinstance(g, dict):
                    continue
                ok = g.get("agent") in took
                if ok:
                    took.remove(g.get("agent"))
                guidance.append({"agent": g.get("agent"), "text": g.get("text"), "applied": ok})
            questions = []
            for i, q in enumerate(dec.get("questions") or []):
                res = asked[i] if i < len(asked) and isinstance(asked[i], dict) else {}
                questions.append(
                    {
                        "text": q,
                        "asked": res.get("status") == "asked",
                        "why": res.get("error"),
                    }
                )
            m["decisions"] = {
                "plan": dec.get("plan"),
                "applied": done is not None,
                "guidance": guidance,
                "questions": questions,
                "notes_retired": (done or {}).get("notes_retired", 0),
                "skills_retired": (done or {}).get("skills_retired", 0),
            }
            out["meetings"].append(m)
    if table_exists(conn, "agent_guidance"):
        for g in rows(
            conn.execute(
                "SELECT agent, text, created_ms FROM agent_guidance WHERE active=1 ORDER BY id"
            )
        ):
            out["guidance"][g["agent"]] = {"text": g["text"], "created_ms": g["created_ms"]}
    if table_exists(conn, "agent_scores"):
        for s in rows(
            conn.execute(
                "SELECT agent, score, why, at_ms FROM agent_scores WHERE id IN "
                "(SELECT MAX(id) FROM agent_scores GROUP BY agent)"
            )
        ):
            out["scores"][s["agent"]] = {"score": s["score"], "why": s["why"], "at_ms": s["at_ms"]}
    return out


def _floor_research(conn: sqlite3.Connection) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(tested skills still in use, the last five questions to the Researcher), newest first."""
    skills: list[dict[str, Any]] = []
    if table_exists(conn, "skills"):
        for s in rows(
            conn.execute(
                "SELECT id, name, text, created_ms, evidence_json FROM skills "
                "WHERE status='tested' ORDER BY id DESC LIMIT 30"
            )
        ):
            ev = _loads(s.pop("evidence_json"), {})
            ev = ev if isinstance(ev, dict) else {}
            for part in ("discovery", "unseen"):
                e = ev.get(part) if isinstance(ev.get(part), dict) else {}
                s[part] = {
                    "n": e.get("n"),
                    "mean_r": e.get("mean_r"),
                    "net": e.get("net_usd"),
                    "days": e.get("days"),
                }
            skills.append(s)
    research: list[dict[str, Any]] = []
    if table_exists(conn, "research_requests"):
        research = rows(
            conn.execute(
                "SELECT id, question, status, answer, created_ms, started_ms, finished_ms "
                "FROM research_requests ORDER BY id DESC LIMIT 5"
            )
        )
    return skills, research


def floor(conn: sqlite3.Connection, gateway: Any, now_ms: int, after: int = 0) -> dict[str, Any]:
    """Everything the Trading floor page shows, small enough to ask for every second or two."""
    day = now_ms - now_ms % 86_400_000
    state = None
    if gateway is not None:
        try:
            state = gateway.state()
        except Exception:  # noqa: BLE001
            state = None
    tick = None
    if state is not None:
        tick = {
            "bid": state.bid,
            "ask": state.ask,
            "spread_pips": state.spread_pips,
            "session": state.session,
            "equity": state.equity,
            "day_pnl": state.day_pnl,
            "paused": state.paused,
            "kill_switch": state.kill_switch,
        }
    positions = list(state.positions or []) if state is not None else open_positions(conn)
    head_run = _floor_run(conn, HEAD, now_ms, day)
    # "on" means it is the one in charge, which a weekend does not change: a week without a run
    # is what says it was switched off
    head_on = head_run["last_ms"] is not None and now_ms - head_run["last_ms"] < 7 * 86_400_000
    has = {t: table_exists(conn, t) for t in ("agent_activity", "agent_alarms", "agent_notes")}
    sleep = None
    if has["agent_activity"]:
        sleep = _one(
            conn,
            "SELECT value FROM agent_activity WHERE agent=? AND kind='sleep' ORDER BY id DESC LIMIT 1",
            (HEAD,),
        )
    n, wins, net, sum_r = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(net_pnl > 0), 0), COALESCE(SUM(net_pnl), 0), "
        "COALESCE(SUM(r_multiple), 0) FROM trades WHERE bundle_id=?",
        (HEAD,),
    ).fetchone()
    alarms: list[dict[str, Any]] = []
    if has["agent_alarms"]:
        alarms = rows(
            conn.execute(
                "SELECT id, kind, value, reason, created_ms FROM agent_alarms WHERE agent=? "
                "AND status='active' ORDER BY id",
                (HEAD,),
            )
        )
    notes: list[dict[str, Any]] = []
    if has["agent_notes"]:
        notes = rows(
            conn.execute(
                "SELECT id, kind, text, created_ms FROM agent_notes WHERE agent=? AND active=1 "
                "ORDER BY id DESC LIMIT 30",
                (HEAD,),
            )
        )
    head = {
        **head_run,
        "on": head_on,
        "next_wake_ms": sleep["value"] if sleep else None,
        "decision": _one(
            conn,
            "SELECT created_ms, action, side, confidence, thesis, invalidation, gate_status, "
            "gate_reason FROM proposals WHERE bot=? ORDER BY created_ms DESC LIMIT 1",
            (HEAD,),
        ),
        "alarms": alarms,
        "notes": notes,
        "record": {
            "trades": n,
            "won": int(wins),
            "net_usd": round(float(net), 2),
            "total_r": round(float(sum_r), 2),
        },
    }
    desks = [
        {"key": k, "name": name, "role": role, **_floor_run(conn, k, now_ms, day)}
        for k, name, role in FLOOR_DESKS
    ]
    skills, research = _floor_research(conn)
    # One question takes the Researcher up to an hour, mostly inside a backtest with no model
    # call: its desk is at work for as long as a request is marked running.
    busy = next(
        (
            r
            for r in research
            if r["status"] == "running" and now_ms - (r["started_ms"] or 0) < RESEARCH_RUNNING_MS
        ),
        None,
    )
    for d in desks:
        if d["key"] == "researcher":
            d["working"] = busy is not None
            if busy is not None:
                d["last_ms"], d["text"] = busy["started_ms"], "Testing: " + _clip(busy["question"])
            elif research and research[0]["answer"]:
                d["text"] = _clip(research[0]["answer"])
    old = []
    for k, name, role in FLOOR_OLD:
        r = _floor_run(conn, k, now_ms, day)
        # with the Head trader deciding, the signal cycle and its two agents do not run (D-098)
        r["stood_down"] = head_on and (r["last_ms"] is None or r["last_ms"] < head_run["last_ms"])
        old.append({"key": k, "name": name, "role": role, **r})
    code = []
    for proc, name, role in FLOOR_CODE:
        hb = _one(conn, "SELECT last_ms, status FROM heartbeats WHERE process=?", (proc,))
        code.append(
            {
                "key": proc,
                "name": name,
                "role": role,
                "alive": hb is not None and now_ms - hb["last_ms"] < 90_000,
                "last_ms": hb["last_ms"] if hb else None,
            }
        )
    activity: list[dict[str, Any]] = []
    if has["agent_activity"] and after > 0:
        activity = rows(
            conn.execute(
                "SELECT id, at_ms, agent, kind, text FROM agent_activity WHERE id > ? ORDER BY id "
                "LIMIT 100",
                (after,),
            )
        )
    elif has["agent_activity"]:
        activity = rows(
            conn.execute(
                "SELECT id, at_ms, agent, kind, text FROM agent_activity ORDER BY id DESC LIMIT 60"
            )
        )[::-1]
    return {
        "now_ms": now_ms,
        "tick": tick,
        "positions": positions,
        "head": head,
        "desks": desks,
        "stood_down": old,
        "code": code,
        "next_hires": [{"name": a, "role": b} for a, b in FLOOR_NEXT],
        "scoreboard": scoreboard(conn),
        "skills": skills,
        "research": research,
        **_floor_meetings(conn, now_ms),
        "activity": activity,
        "trades": rows(
            conn.execute(
                "SELECT bundle_id, side, exit_ms, net_pnl, r_multiple, exit_reason FROM trades "
                "ORDER BY exit_ms DESC LIMIT 6"
            )
        ),
        "ai_cost_today": round(
            conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE created_ms >= ?", (day,)
            ).fetchone()[0],
            4,
        ),
    }
