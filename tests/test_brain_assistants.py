"""Assistants an agent creates for itself: a brief, one cheap call, no tools, inside its line."""

from __future__ import annotations

from goldtrader.brain import assistants
from goldtrader.config.loader import parse_config
from goldtrader.db import connect, migrate
from goldtrader.llm.budget import Budget, role_of
from goldtrader.llm.fake import FakeProvider
from goldtrader.llm.store import LLMStore

NOW = 1_793_887_200_000
BRIEF = "Argue against my plan: name the strongest reason it fails."


def _cfg(line: float = 1.0):
    return parse_config(
        {
            "owner": {"mode": "demo"},
            "llm": {"daily_budget_usd": 2.2, "agent_daily_usd": {"head_trader": line}},
            "head_trader": {"enabled": True},
            "strategies": [{"id": "t1", "kind": "trend_atr", "enabled": True}],
        }
    )


def test_an_agent_hires_asks_and_the_list_cannot_grow():
    conn = connect(None)
    migrate(conn)
    cfg, fake, store = _cfg(), FakeProvider(), LLMStore(conn)
    assert assistants.hire(conn, "head_trader", "x", "short", NOW)["status"] == "refused"
    assert assistants.hire(conn, "head_trader", "Critic", BRIEF, NOW)["status"] == "hired"
    assert assistants.hire(conn, "head_trader", "critic", BRIEF + " Be brief.", NOW) == {
        "status": "brief changed",
        "name": "critic",
    }
    out = assistants.ask(conn, cfg, fake, store, "head_trader", "nobody", "Is it?", {}, NOW)
    assert out["status"] == "refused" and "you have: critic" in out["error"]

    fake.script("fast", [{"answer": "Price is at the top of its 4-hour range.", "sure": True}])
    out = assistants.ask(
        conn, cfg, fake, store, "head_trader", "critic", "Why not buy here?", {"bid": 3660.5}, NOW
    )
    assert out == {
        "status": "answered",
        "name": "critic",
        "answer": "Price is at the top of its 4-hour range.",
        "sure": True,
    }
    req = fake.requests[0]
    told = str(req.messages[0]["content"])
    assert "Your brief: Argue against my plan" in told and "3660.5" in told
    assert not req.tools  # it can reach nothing
    assert "critic (asked 1 times)" in assistants.lines(conn, "head_trader")
    # its cost is the Head trader's: same budget line
    assert role_of("head_trader_assistant")[0] == "head_trader"
    run = conn.execute("SELECT agent, status FROM agent_runs").fetchone()
    assert tuple(run) == ("head_trader_assistant", "ok")
    assert Budget.of(cfg.llm).role_spent_today(store, NOW, "head_trader") == store.spent_since(0)

    # a fourth assistant dismisses the one unused for longest; another agent's are its own
    for i, n in enumerate(("news reader", "level keeper", "risk voice")):
        got = assistants.hire(conn, "head_trader", n, BRIEF, NOW - 10 + i)
    assert got["dismissed"] == "news reader"  # 'critic' was used later than it was hired
    names = [a["name"] for a in assistants.listing(conn, "head_trader")]
    assert names == ["critic", "level keeper", "risk voice"]
    assert assistants.listing(conn, "researcher") == []


def test_an_assistant_is_refused_when_its_owners_line_is_spent_or_the_day_is_full():
    conn = connect(None)
    migrate(conn)
    fake, store = FakeProvider(), LLMStore(conn)
    assistants.hire(conn, "head_trader", "critic", BRIEF, NOW)
    out = assistants.ask(conn, _cfg(0.0), fake, store, "head_trader", "critic", "Why not?", {}, NOW)
    assert out["status"] == "refused" and not fake.requests
    for i in range(assistants.ASKS_PER_DAY):
        conn.execute(
            "INSERT INTO agent_runs(run_id, agent, started_ms, status) VALUES (?,?,?,'ok')",
            (f"r{i}", "head_trader_assistant", NOW + i),
        )
    out = assistants.ask(
        conn, _cfg(), fake, store, "head_trader", "critic", "Why not?", {}, NOW + 99
    )
    assert out["status"] == "refused" and "questions today" in out["error"]
