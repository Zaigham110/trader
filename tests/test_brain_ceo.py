"""The CEO agent (2026-12-02): what it may change is applied, everything else is refused by code."""

from __future__ import annotations

import json

from goldtrader.brain import ceo
from goldtrader.config.loader import parse_config
from goldtrader.db import connect, migrate
from goldtrader.llm.budget import Budget
from goldtrader.llm.fake import FakeProvider
from goldtrader.llm.store import LLMStore
from goldtrader.report import company

NOW = 1_793_887_200_000  # Thu 2026-11-05 14:00 UTC
NOTE = "Two practice trades lost 4 USD today and research found nothing that passes yet."


def _cfg():
    return parse_config(
        {
            "owner": {"mode": "demo"},
            "llm": {
                "daily_budget_usd": 2.2,
                "agent_daily_usd": {
                    "head_trader": 1.0,
                    "researcher": 0.5,
                    "meeting": 0.2,
                    "ceo": 0.1,
                },
            },
            "head_trader": {"enabled": True, "practice_per_day": 3, "paper_book": True},
            "strategies": [{"id": "t1", "kind": "trend_atr", "enabled": True}],
        }
    )


def _db():
    conn = connect(None)
    migrate(conn)
    return conn


def _decision(**over):
    return {
        "note": NOTE,
        "budget": [],
        "practice_per_day": None,
        "factory_focus": None,
        "clear_factory_focus": False,
        "decisions": [],
        "asks": [],
        **over,
    }


def test_the_ceo_agent_runs_once_a_day_and_its_decision_is_applied():
    conn, cfg, fake = _db(), _cfg(), FakeProvider()
    store = LLMStore(conn)
    fake.script(
        "standard",
        [
            _decision(
                budget=[{"role": "head_trader", "usd": 0.8}, {"role": "researcher", "usd": 0.7}],
                practice_per_day=1,
                factory_focus={"side": "long", "hour_from": 7, "hour_to": 12},
                decisions=[
                    {
                        "decision": "Researcher gets 0.20 USD more a day",
                        "reason": "The factory came close in London hours and needs follow-up",
                    }
                ],
                asks=["Approve a download of 2009 to 2020 gold prices"],
            )
        ],
    )
    assert ceo.run_daily(conn, cfg, fake, store, NOW) == "decided"
    assert ceo.run_daily(conn, cfg, fake, store, NOW + 60_000) == "already ran today"
    assert len(fake.requests) == 1
    told = str(fake.requests[0].messages[0]["content"])
    assert "Daily report 2026-11-05" in told and "Total you may hand out: 1.80 USD a day" in told
    assert "Practice cap now: 3 a day (maximum 3)" in told
    lines = company.lines(conn, cfg)
    assert lines["head_trader"] == 0.8 and lines["researcher"] == 0.7 and lines["meeting"] == 0.2
    # the budget check follows the CEO's lines
    budget = Budget.of(cfg.llm)
    assert budget.line("head_trader", store) == 0.8 and budget.line("head_trader") == 1.0
    assert ceo.practice_cap(conn, cfg) == 1
    assert company.setting(conn, "factory_focus") == {"side": "long", "hour_from": 7, "hour_to": 12}
    assert company.daily(conn, cfg, NOW)["ceo_note"] == NOTE
    said = [r[0] for r in conn.execute("SELECT decision FROM ceo_decisions ORDER BY id")]
    assert "Researcher gets 0.20 USD more a day" in said and any(
        "Role lines set" in s for s in said
    )
    assert [r[0] for r in conn.execute("SELECT text FROM owner_asks")] == [
        "Approve a download of 2009 to 2020 gold prices"
    ]


def test_code_refuses_what_is_outside_the_ceo_agents_limits():
    conn, cfg = _db(), _cfg()
    conn.execute(
        "INSERT INTO owner_asks(created_ms, by, text) VALUES (?, 'x', 'Raise the monthly limit')",
        (NOW,),
    )
    # more money in total than the config lines add up to
    d = ceo.CeoDecision(**_decision(budget=[{"role": "researcher", "usd": 0.8}]))
    refused = ceo.apply(conn, cfg, d, NOW)
    assert len(refused) == 1 and "add up to 2.10, above 1.80" in refused[0]
    assert company.lines(conn, cfg)["researcher"] == 0.5
    # one line too far above its config value, a practice cap above the maximum, a bad focus
    d = ceo.CeoDecision(
        **_decision(
            budget=[{"role": "ceo", "usd": 0.5}, {"role": "head_trader", "usd": 0.5}],
            practice_per_day=5,
            factory_focus={"hour_from": 12, "hour_to": 7},
            asks=["raise the monthly limit"],
        )
    )
    refused = ceo.apply(conn, cfg, d, NOW)
    assert any("ceo 0.50 is above 0.40" in r for r in refused)
    assert any("practice cap 5 is above the maximum 3" in r for r in refused)
    assert any("factory focus refused" in r for r in refused)
    assert company.lines(conn, cfg)["head_trader"] == 1.0  # a refused budget changes nothing
    assert ceo.practice_cap(conn, cfg) == 3 and company.setting(conn, "factory_focus") is None
    assert conn.execute("SELECT COUNT(*) FROM owner_asks").fetchone()[0] == 1  # not asked twice
    assert conn.execute(
        "SELECT COUNT(*) FROM ceo_decisions WHERE decision LIKE 'A CEO agent decision was refused%'"
    ).fetchone()[0] == 1 + len(refused)  # the first refusal above is on record too
    # a role with no line in the config cannot be given one, and 0 stands a role down
    d = ceo.CeoDecision(**_decision(budget=[{"role": "chat", "usd": 0.1}]))
    assert "chat has no line" in ceo.apply(conn, cfg, d, NOW)[0]
    d = ceo.CeoDecision(**_decision(budget=[{"role": "meeting", "usd": 0.0}]))
    assert ceo.apply(conn, cfg, d, NOW) == []
    store = LLMStore(conn)
    assert "meeting budget 0.00" in Budget.of(cfg.llm).refusal(store, NOW, agent="coach")


def test_the_decision_has_no_field_that_reaches_orders_or_limits():
    fields = set(ceo.CeoDecision.model_fields)
    assert fields == {
        "note",
        "budget",
        "practice_per_day",
        "factory_focus",
        "clear_factory_focus",
        "decisions",
        "asks",
    }
    assert ceo.spec(_cfg(), _db()).tools == []
    assert json.loads(ceo.CeoDecision(**_decision()).model_dump_json())["budget"] == []
