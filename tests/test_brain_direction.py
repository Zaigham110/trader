"""The Researcher's nightly plan for the setup factory: once per factory night, kept in bounds."""

from __future__ import annotations

import json

from goldtrader.brain import direction
from goldtrader.config.loader import parse_config
from goldtrader.db import connect, migrate
from goldtrader.llm.fake import FakeProvider
from goldtrader.llm.store import LLMStore
from goldtrader.report import company

NOW = 1_793_887_200_000


def _cfg():
    return parse_config(
        {
            "owner": {"mode": "demo"},
            "llm": {"daily_budget_usd": 2.2, "agent_daily_usd": {"researcher": 0.5}},
            "head_trader": {"enabled": True},
            "strategies": [{"id": "t1", "kind": "trend_atr", "enabled": True}],
        }
    )


def _put(conn, key, value):
    conn.execute(
        "INSERT OR REPLACE INTO company_settings(key, value_json, at_ms, by) VALUES (?,?,?,?)",
        (key, json.dumps(value), NOW, "test"),
    )


def test_the_researcher_plans_once_per_factory_night_and_code_keeps_the_plan_in_bounds():
    conn = connect(None)
    migrate(conn)
    cfg, fake, store = _cfg(), FakeProvider(), LLMStore(conn)
    assert direction.run_nightly(conn, cfg, fake, store, NOW) == "no factory night yet"
    _put(conn, "factory_last", {"night": "2026-11-05", "tested": 3000, "passed": 0})
    _put(
        conn,
        "factory_stats",
        {
            "long": [900, 90.0, 12],
            "london": [400, 240.0, 30],
            "asia": [350, -70.0, 1],
            "calm": [40, -20.0, 0],
        },
    )
    answer = {
        "prefer": ["london", "made up"],
        "avoid": ["asia", "calm"],
        "side": None,
        "reason": "London setups average t +0.60 over 400 tries; Asia averages -0.20 over 350.",
        "finding": "Nothing passes yet; London hours come closest.",
    }
    fake.script("standard", [answer])
    assert direction.run_nightly(conn, cfg, fake, store, NOW) == "directed; 2 left out"
    assert direction.run_nightly(conn, cfg, fake, store, NOW + 600_000) == "already directed"
    assert len(fake.requests) == 1
    told = str(fake.requests[0].messages[0]["content"])
    assert "- london: 400 setups, mean t +0.60, 30 reached t 2" in told
    assert "no plan yet" in told and "Not counted yet:" in told
    plan = company.setting(conn, "factory_plan")
    # 'made up' is no condition; 'calm' was tried 40 times, too few to leave out
    assert plan["prefer"] == ["london"] and plan["avoid"] == ["asia"] and plan["side"] is None
    note = conn.execute("SELECT agent, text FROM agent_activity ORDER BY rowid DESC").fetchone()
    assert note[0] == "researcher" and "prefer london; leave out asia" in note[1]
    assert "Researcher's plan for tonight: prefer london; leave out asia" in company.text(
        company.daily(conn, cfg, NOW)
    )
    # the next night is read again
    _put(conn, "factory_last", {"night": "2026-11-06", "tested": 3000, "passed": 0})
    fake.script("standard", [{**answer, "prefer": [], "avoid": []}])
    assert direction.run_nightly(conn, cfg, fake, store, NOW + 86_400_000) == "directed"
    assert company.setting(conn, "factory_plan")["prefer"] == []
    assert "search everywhere" in company.text(company.daily(conn, cfg, NOW + 86_400_000))
