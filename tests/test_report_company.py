"""The company's daily statement (2026-12-02 restructure) on a hand-built journal."""

from __future__ import annotations

import json
from types import SimpleNamespace

from goldtrader.dashboard import data
from goldtrader.db import connect, migrate
from goldtrader.llm.budget import day_start_ms
from goldtrader.llm.provider import Usage
from goldtrader.llm.store import LLMStore
from goldtrader.report import company

NOW = 1_793_887_200_000  # Thu 2026-11-05 14:00 UTC
HOUR = 3_600_000


def _cfg():
    return SimpleNamespace(
        llm=SimpleNamespace(
            daily_budget_usd=2.2,
            monthly_budget_usd=60.0,
            agent_daily_usd={"head_trader": 1.0, "meeting": 0.2, "researcher": 0.5},
        )
    )


def _trade(conn, tid, proposal, bot, thesis, exit_ms, net, r):
    if proposal is not None:
        conn.execute(
            "INSERT INTO proposals(proposal_id, created_ms, bot, action, thesis, raw_json, "
            "gate_status) VALUES (?, ?, ?, 'enter', ?, '{}', 'executed')",
            (proposal, exit_ms - HOUR, bot, thesis),
        )
    conn.execute(
        "INSERT INTO trades(trade_id, position_id, bundle_id, proposal_id, side, volume, "
        "entry_ms, exit_ms, entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, "
        "commission, swap, net_pnl, r_multiple, exit_reason, risk_pct_of_equity) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (tid, tid, "b", proposal, "long", 0.01, exit_ms - HOUR, exit_ms, 4000.0, 4001.0)
        + (net, 0.2, 0.0, 0.0, 0.0, net, r, "tp" if net > 0 else "sl", 0.2),
    )


def _spend(store, agent, usd, at_ms):
    store.record_call(
        agent=agent,
        run_id="r",
        model_id="m",
        prompt_hash="h",
        schema_version=1,
        usage=Usage(),
        cost_usd=usd,
        latency_ms=5,
        status="ok",
        created_ms=at_ms,
    )


def _db():
    conn = connect(None)
    migrate(conn)
    day0 = day_start_ms(NOW)
    _trade(conn, "T1", "p1", "head_trader", "[setup #3 london long] breakout", NOW - HOUR, 8.0, 1.5)
    _trade(
        conn,
        "T2",
        "p2",
        "head_trader",
        "A range fade I have not tested",
        NOW - 2 * HOUR,
        -6.0,
        -1.0,
    )
    _trade(conn, "T3", "p3", "head_trader", "Another untested idea", NOW - 3 * HOUR, 2.0, 0.4)
    _trade(conn, "T4", None, None, None, NOW - 4 * HOUR, -3.0, None)  # placed by hand
    _trade(conn, "T0", "p0", "head_trader", "yesterday", day0 - HOUR, -9.0, -1.0)
    store = LLMStore(conn)
    for agent, usd, at in (
        ("head_trader", 0.61, NOW - HOUR),
        ("coach", 0.02, NOW - HOUR),
        ("head_trader_chair", 0.03, NOW - HOUR),
        ("researcher", 0.10, NOW - HOUR),
        ("strategy", 0.04, NOW - HOUR),  # an agent with no role in the table
        ("head_trader", 5.0, day0 - HOUR),  # yesterday, same month
    ):
        _spend(store, agent, usd, at)
    conn.execute(
        "INSERT INTO setups(created_ms, agent, name, spec_json, spec_key, result_json, tested_ms, "
        "passes, status) VALUES (?, 'factory', 'london long', '{}', 'k1', ?, ?, 1, 'active'), "
        "(?, 'head_trader', 'fade', '{}', 'k2', ?, ?, 0, 'active')",
        (
            NOW,
            json.dumps({"n": 140, "mean_r": 0.07, "won_pct": 44}),
            NOW - HOUR,
            NOW,
            json.dumps({"n": 500, "mean_r": -0.05, "won_pct": 38, "why_not": "mean under 0.05"}),
            day0 - HOUR,
        ),
    )
    conn.execute(
        "INSERT INTO alerts(created_ms, severity, kind, message) VALUES (?, 'critical', "
        "'broker_link_lost', 'link down')",
        (NOW - HOUR,),
    )
    conn.execute(
        "INSERT INTO owner_asks(created_ms, by, text) VALUES (?, 'ceo_session', 'Download 2006 "
        "to 2020 gold prices?'), (?, 'ceo_session', 'old')",
        (NOW, NOW),
    )
    conn.execute("UPDATE owner_asks SET closed_ms=? WHERE text='old'", (NOW,))
    conn.execute(
        "INSERT INTO ceo_decisions(at_ms, by, decision, reason) VALUES (?, 'ceo_session', "
        "'Head trader to 40 looks a day', 'to fit its line')",
        (NOW - HOUR,),
    )
    return conn


def test_the_statement_splits_trades_by_book_and_cost_by_role():
    conn = _db()
    rep = company.daily(conn, _cfg(), NOW)
    assert rep["day"] == "2026-11-05" and rep["final"] is False
    b = rep["books"]
    assert b["proven"] == {"trades": 1, "won": 1, "net_usd": 8.0, "r": 1.5}
    assert b["practice"] == {"trades": 2, "won": 1, "net_usd": -4.0, "r": -0.6}
    assert b["other"]["trades"] == 1 and b["other"]["net_usd"] == -3.0
    assert b["paper"]["trades"] == 0
    assert rep["demo_net_usd"] == 4.0  # the head trader's two books; the hand trade is apart
    roles = {r["role"]: r for r in rep["costs"]["roles"]}
    assert roles["head_trader"]["spent_usd"] == 0.61 and roles["head_trader"]["line_usd"] == 1.0
    assert roles["meeting"]["spent_usd"] == 0.05  # coach and chair share one line
    assert roles["researcher"]["spent_usd"] == 0.1
    assert roles["other"]["spent_usd"] == 0.04
    assert rep["costs"]["day_usd"] == 0.8
    assert rep["costs"]["month_usd"] == 5.8
    res = rep["research"]
    assert (res["tested_day"], res["tested_all"], res["passing"]) == (1, 2, 1)
    assert res["best"] == {"name": "london long", "mean_r": 0.07, "trades": 140}
    assert [t["kind"] for t in rep["trouble"]] == ["broker_link_lost"]
    assert [a["text"] for a in rep["needs_owner"]] == ["Download 2006 to 2020 gold prices?"]
    assert rep["decisions"][0]["decision"] == "Head trader to 40 looks a day"


def test_the_message_is_short_and_says_which_money_is_which():
    conn = _db()
    msg = company.text(company.daily(conn, _cfg(), NOW))
    assert msg.startswith("Daily report 2026-11-05")
    assert "Trading (demo money)" in msg and "AI cost (real money): 0.80 of 2.20 USD" in msg
    assert "1 trades, 1 won, +8.00 USD (+1.50 R)" in msg
    assert "- Head trader: 0.61 of 1.00" in msg
    assert "Needs your yes\n- Download 2006 to 2020 gold prices?" in msg
    assert len(msg) < 3500  # one Telegram message


def test_a_ceo_setting_overrides_a_role_line_and_the_day_is_kept_and_closed():
    conn = _db()
    conn.execute(
        "INSERT INTO company_settings(key, value_json, at_ms, by) VALUES ('agent_daily_usd', ?, ?, "
        "'ceo')",
        (json.dumps({"head_trader": 0.8}), NOW),
    )
    assert company.lines(conn, _cfg()) == {"head_trader": 0.8, "meeting": 0.2, "researcher": 0.5}
    rep = company.daily(conn, _cfg(), NOW)
    company.store(conn, rep, NOW)
    day0 = day_start_ms(NOW)
    assert company.stored(conn, day0)["books"]["proven"]["trades"] == 1
    later = company.daily(conn, _cfg(), day0 + company.DAY_MS + HOUR, day0)
    assert later["final"] is True and later["costs"]["day_usd"] == 0.8
    page = data.company(conn)
    assert page["today"]["day"] == "2026-11-05"
    assert page["history"][0]["ai_usd"] == 0.8
    assert [s["name"] for s in page["setups"]] == ["london long", "fade"]
    assert page["setups"][1]["why_not"] == "mean under 0.05"
    assert len(page["asks"]) == 1 and len(page["decisions"]) == 1
