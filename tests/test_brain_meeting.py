"""The floor meeting and the Coach (step 3 of D-098): the Head trader holds a meeting with the
agents, the Coach scores each on measured facts, and what is decided reaches the agents."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from goldtrader.brain import floor
from goldtrader.brain import meeting as mt
from goldtrader.config.loader import parse_config
from goldtrader.db import Repo, connect, migrate
from goldtrader.llm.fake import FakeProvider
from goldtrader.llm.provider import ProviderError, Usage
from goldtrader.llm.store import LLMStore
from tests.test_bots_helpers import NOW, state

HOUR = 3_600_000
SINCE = NOW - 24 * HOUR
CFG = parse_config(
    {
        "owner": {"mode": "demo"},
        "head_trader": {"enabled": True},
        "strategies": [{"id": "t1", "kind": "trend_atr", "enabled": True}],
    }
)


def _conn(path=None):
    conn = connect(path)
    migrate(conn)
    return conn


def _run(conn, agent, at, output=None, run_id=None):
    conn.execute(
        "INSERT INTO agent_runs(run_id, agent, started_ms, finished_ms, status, output_json) "
        "VALUES (?, ?, ?, ?, 'ok', ?)",
        (run_id or f"{agent}-{at}", agent, at, at + 1000, json.dumps(output) if output else None),
    )


def _spend(conn, agent, usd, at=NOW - HOUR):
    LLMStore(conn).record_call(
        agent=agent,
        run_id="r",
        model_id="m",
        prompt_hash="h",
        schema_version=1,
        usage=Usage(),
        cost_usd=usd,
        latency_ms=0,
        status="ok",
        created_ms=at,
    )


def _proposal(conn, pid, action, status, reason, at=NOW - HOUR):
    conn.execute(
        "INSERT INTO proposals(proposal_id, created_ms, bot, bundle_id, action, confidence, thesis, "
        "invalidation, agrees_with_signal, inputs_hash, raw_json, gate_status, gate_reason) VALUES "
        "(?, ?, 'head_trader', 'head_trader', ?, 0.5, 'A thesis long enough to pass.', 'x', 1, "
        "'h', '{}', ?, ?)",
        (pid, at, action, status, reason),
    )


def _trade(conn, tid, net, r, at=NOW - HOUR, bundle="head_trader"):
    conn.execute(
        "INSERT INTO trades(trade_id, position_id, bundle_id, side, volume, entry_ms, exit_ms, "
        "entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, commission, swap, "
        "net_pnl, r_multiple, exit_reason) VALUES "
        "(?, 5, ?, 'long', 0.01, ?, ?, 4000, 4002, ?, 0, 0, 0, 0, ?, ?, 'target')",
        (tid, bundle, at - 60_000, at, net, net, r),
    )


def _work(conn):
    """A day on the floor, made by hand. `old` is before the period but after the Head trader
    took charge; `before` is from the days when the old rule still traded."""
    old = SINCE - HOUR
    before = SINCE - 50 * HOUR
    # the Head trader: first run at `old`, 2 runs in the period, 4 decisions, 2 trades
    for at in (old, NOW - 3 * HOUR, NOW - HOUR):
        _run(conn, "head_trader", at)
    _spend(conn, "head_trader", 0.04)
    _spend(conn, "head_trader", 0.5, at=old)
    _proposal(conn, "p1", "wait", "gated", "wait")
    _proposal(conn, "p2", "enter", "sent", "executed")
    _proposal(conn, "p3", "enter", "gated", "max_positions")
    _proposal(conn, "p4", "enter", "sent", "rejected")
    _proposal(conn, "p0", "enter", "sent", "executed", at=old)
    _trade(conn, "t1", 4.0, 1.0)
    _trade(conn, "t2", -2.0, -1.0, at=NOW - 2 * HOUR)
    _trade(conn, "t0", 9.0, 2.0, at=old)
    _trade(conn, "tx", 7.0, 1.0, bundle="t1")  # another trader's: not the Head trader's
    for at, fired in ((NOW - HOUR, NOW - HOUR // 2), (NOW - HOUR, None), (old, None)):
        conn.execute(
            "INSERT INTO agent_alarms(agent, created_ms, kind, value, reason, status, fired_ms) "
            "VALUES ('head_trader', ?, 'price_above', 4010, 'x', ?, ?)",
            (at, "fired" if fired else "active", fired),
        )
    conn.execute(
        "INSERT INTO agent_notes(agent, created_ms, kind, text) VALUES "
        "('head_trader', ?, 'lesson', 'Do not chase the open.')",
        (NOW - HOUR,),
    )
    # the Researcher: took two questions, one done (2 rules, 1 positive, did not hold), one failed
    done = {
        "tests": [{"positive_in_all_periods": True}, {"positive_in_all_periods": False}],
        "unseen": {"holds": False, "n": 400},
    }
    for status, results in (("done", done), ("failed", {"tests": []})):
        conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question, status, started_ms, "
            "finished_ms, results_json) VALUES (?, 'head_trader', 'Does it work?', ?, ?, ?, ?)",
            (NOW - 5 * HOUR, status, NOW - 4 * HOUR, NOW - 3 * HOUR, json.dumps(results)),
        )
    conn.execute(
        "INSERT INTO unseen_uses(at_ms, request_id, rule_key, result_json) VALUES (?, 1, 'k', '{}')",
        (NOW - 3 * HOUR,),
    )
    _spend(conn, "researcher", 0.19)
    # the Reviewer: one post-mortem with two lessons; a third lesson came from somewhere else
    _run(conn, "review", NOW - HOUR)
    _spend(conn, "review", 0.02)
    conn.execute(
        "INSERT INTO postmortems(created_ms, run_id, trade_id, outcome_class, signal_pnl, "
        "timing_pnl, slippage, costs, confidence) VALUES (?, 'r', 't1', 'correct_win', 0, 0, 0, 0, 1)",
        (NOW - HOUR,),
    )
    for i, pm in enumerate((1, 1, None)):
        conn.execute(
            "INSERT INTO lessons(created_ms, postmortem_id, text, norm_text) VALUES (?, ?, ?, ?)",
            (NOW - HOUR, pm, f"Lesson {i}", f"lesson {i}"),
        )
    # the risk desk: two orders from the Head trader (one refused), one from someone else
    # (refused); and from the days of the old rule 40 orders and 30 reviews that are not its doing
    for iid, pid, code, at in (
        ("i0", "p2", None, NOW - HOUR),
        ("i1", "p4", "MAX_POSITIONS", NOW - HOUR),
        ("i2", None, "KILL_SWITCH", NOW - HOUR),
    ):
        conn.execute(
            "INSERT INTO intents(intent_id, created_ms, proposal_id, kind, payload_json, status, "
            "risk_code) VALUES (?, ?, ?, 'enter', '{}', ?, ?)",
            (iid, at, pid, "rejected" if code else "executed", code),
        )
    for i in range(40):
        conn.execute(
            "INSERT INTO intents(intent_id, created_ms, kind, payload_json, status) "
            "VALUES (?, ?, 'enter', '{}', 'executed')",
            (f"old{i}", before + i),
        )
    for i in range(30):
        _run(conn, "review", before + i)
    conn.execute(
        "INSERT INTO incidents(opened_ms, severity, kind, summary) VALUES (?, 'warning', "
        "'broker_link', 'x')",
        (NOW - HOUR,),
    )


def test_the_pack_is_measured_facts_per_desk_for_the_period_only(tmp_path):
    conn = _conn()
    _work(conn)
    news = ({"events": [1, 2], "dropped": ["a: dup"]}, {"events": [], "dropped": ["b", "c"]})
    for i, out in enumerate(news):
        _run(conn, "research", NOW - HOUR + i, out)
    _spend(conn, "research", 0.003)
    _run(conn, "strategy_ideas", NOW - HOUR)
    conn.execute(  # decided at a meeting: not one the Head trader asked with its own tool
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?, 'floor_meeting', 'Q?')",
        (NOW - HOUR,),
    )
    account = {"equity": 5000.0, "day_pnl": 2.0}
    pack = mt.build_pack(conn, NOW, SINCE, account)
    json.dumps(pack)  # ready to be shown to a model
    assert pack["period"] == {"since_ms": SINCE, "until_ms": NOW, "hours": 24.0}
    assert pack["account"] == account and pack["head_trader_in_charge_since_ms"] == SINCE - HOUR
    head = pack["agents"]["head_trader"]
    assert head["runs"] == 2 and head["active"] and head["cost_usd"] == 0.04
    assert head["decisions_by_action"] == {"wait": 1, "enter": 3}
    assert (head["orders_sent"], head["orders_executed"]) == (2, 1)
    assert head["orders_refused_by_reason"] == {"max_positions": 1, "rejected": 1}
    assert head["closed_trades"] == {"trades": 2, "won": 1, "net_usd": 2.0, "total_r": 0.0}
    assert (head["alarms_set"], head["alarms_fired"], head["notes_written"]) == (2, 1, 1)
    assert head["questions_asked"] == 2  # its own two, not the meeting's
    assert pack["agents"]["researcher"] == {
        "questions_taken": 2,
        "done": 1,
        "failed": 1,
        "rules_tested": 2,
        "positive_in_all_periods": 1,
        "confirmed_on_unseen": 1,
        "held_on_unseen": 0,
        "skills_kept": 0,
        "unseen_uses_in_total": 1,
        "cost_usd": 0.19,
        "active": True,
    }
    assert pack["agents"]["review"] == {
        "runs": 1,
        "postmortems_written": 1,
        "lessons_added": 2,  # the two that came out of its post-mortem
        "cost_usd": 0.02,
        "active": True,
    }
    assert pack["agents"]["research"] == {
        "runs": 2,
        "events_kept": 2,
        "items_dropped": 3,
        "cost_usd": 0.003,
        "active": True,
    }
    assert pack["agents"]["chat"] == {"runs": 0, "cost_usd": 0.0, "active": False}
    # the two stood-down nightly desks are in the pack only when they ran
    assert pack["agents"]["strategy_ideas"]["runs"] == 1 and "nightly_review" not in pack["agents"]
    # the risk desk's orders, by who sent them; nothing is claimed about restarts
    assert pack["code_desks"] == {
        "risk_desk_orders": {
            "from_head_trader": {"received": 2, "refused_by_reason": {"MAX_POSITIONS": 1}},
            "from_others": {"received": 1, "refused_by_reason": {"KILL_SWITCH": 1}},
        },
        "open_incidents": ["broker_link"],
    }
    assert mt._Meeting._risk_report(pack["code_desks"]) == (
        "From the Head trader: 2 order(s), refused 1 for MAX_POSITIONS. From others (the owner's "
        "commands, other rules): 1 order(s), refused 1 for KILL_SWITCH. Open incidents: broker_link."
    )
    board = pack["scoreboard"]
    assert board["since_ms"] == SINCE - HOUR and board["head_trader"]["trades"] == 2
    assert board["the_old_rule_on_paper"]["trades"] == 0 and board["doing_nothing_usd"] == 0.0
    # a period asked for from before the Head trader took charge starts at its first run: the 40
    # orders and 30 reviews of the old rule are not in it
    week = mt.build_pack(conn, NOW, NOW - 7 * 24 * HOUR)
    assert week["period"]["since_ms"] == SINCE - HOUR and week["period"]["hours"] == 25.0
    assert week["agents"]["head_trader"]["runs"] == 3 and week["agents"]["review"]["runs"] == 1
    assert week["code_desks"]["risk_desk_orders"]["from_others"]["received"] == 1
    # process starts come from the exit logs, when they can be read
    assert mt.process_starts(tmp_path, SINCE, NOW) is None  # no logs: nothing is claimed
    lines = [
        {"ms": SINCE - 5, "process": "gateway", "event": "start"},  # before the period
        {"ms": NOW - 2 * HOUR, "process": "gateway", "event": "start"},
        {"ms": NOW - 2 * HOUR + 5, "process": "gateway", "event": "exit", "reason": "crashed"},
        {"ms": NOW - HOUR, "process": "gateway", "event": "start"},
    ]
    text = "\n".join(json.dumps(x) for x in lines) + "\nnot json\n"
    (tmp_path / "gateway.exit.log").write_text(text, encoding="utf-8")
    starts = mt.process_starts(tmp_path, SINCE, NOW)
    assert starts == {"gateway": 2}
    pack = mt.build_pack(conn, NOW, SINCE, None, starts)
    assert pack["code_desks"]["process_starts"] == {"gateway": 2}
    assert "Process starts in the period: gateway 2. " in mt._Meeting._risk_report(
        pack["code_desks"]
    )
    # an empty or an older database still gives a pack
    empty = _conn()
    for table in ("research_requests", "skills", "unseen_uses", "agent_alarms", "agent_notes"):
        empty.execute(f"DROP TABLE {table}")
    pack = mt.build_pack(empty, NOW, SINCE)
    assert pack["scoreboard"] == {"since_ms": None} and pack["account"] is None
    assert pack["head_trader_in_charge_since_ms"] is None
    assert not any(a["active"] for a in pack["agents"].values())
    assert mt._Meeting._risk_report(pack["code_desks"]) == (
        "From the Head trader: no orders. From others (the owner's commands, other rules): no "
        "orders. No open incident."
    )
    # the period: since the last meeting that finished, seven days at most; weekly is seven days
    assert mt.period_start(conn, NOW, "daily") == NOW - 7 * 24 * HOUR
    conn.execute(
        "INSERT INTO meetings(started_ms, finished_ms, kind, status) VALUES (?, ?, 'daily', 'done')",
        (NOW - 5 * HOUR, NOW - 5 * HOUR + 60_000),
    )
    assert mt.period_start(conn, NOW, "daily") == NOW - 5 * HOUR + 60_000
    assert mt.period_start(conn, NOW, "called") == NOW - 5 * HOUR + 60_000
    assert mt.period_start(conn, NOW, "weekly") == NOW - 7 * 24 * HOUR


REPORT = {
    "said": "Took two questions; one failed before any test ran.",
    "suggestion": "Ask one thing at a time.",
}
COACH = {
    "scores": [
        {"agent": "head_trader", "score": 3, "why": "Two trades, one won: too few to judge."},
        {"agent": "researcher", "score": 2, "why": "One of two questions failed; 0.19 USD spent."},
        {"agent": "review", "score": 4, "why": "One post-mortem, two lessons, two cents."},
    ],
    "weakest": "researcher",
    "advice": [{"agent": "researcher", "text": "Stop testing once one rule has clearly failed."}],
    "summary": "A quiet day. The record is too short to judge; the Researcher wasted a run.",
}


def _decisions(**over):
    return {
        "plan": "Trade only the London session until the next meeting; no entries into news.",
        "guidance": [
            {"agent": "researcher", "text": "Stop testing once one rule has clearly failed."},
            {
                "agent": "review",
                "text": "Say in each lesson what I should do differently next time.",
            },
            {"agent": "chat", "text": "This desk cannot be given guidance and is ignored."},
        ],
        "questions": [
            "Does buying the first pullback after the London open work on gold?",
            "Does fading a spike of three ATR in the New York afternoon work?",
        ],
        "retire_notes": [1, 3, 999],
        "retire_skills": [1, 2, 77],
        "summary": "Quiet day, too few trades to judge. The Researcher was told to stop early.",
        **over,
    }


def _hold(conn, fast, standard, provider=None, **kw):
    fake = provider or FakeProvider()
    fake.script("fast", fast)
    fake.script("standard", standard)
    kw.setdefault("kind", "daily")
    store = LLMStore(kw.pop("store_conn", conn))
    mid = mt.run_meeting(CFG, conn, fake, store, lambda: NOW, **kw)
    row = dict(conn.execute("SELECT * FROM meetings WHERE id=?", (mid,)).fetchone())
    row["minutes"] = json.loads(row["minutes_json"]) if row["minutes_json"] else None
    return row, fake


def _before(conn):
    """What stood before the meeting."""
    conn.execute(  # note 2: the last meeting's plan; note 3: another agent's note
        "INSERT INTO agent_notes(agent, created_ms, kind, text) VALUES "
        "('head_trader', ?, 'plan', 'Meeting plan: the old plan.')",
        (NOW - 30 * HOUR,),
    )
    conn.execute(
        "INSERT INTO agent_notes(agent, created_ms, kind, text) VALUES ('other', ?, 'plan', 'theirs')",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO agent_guidance(created_ms, agent, text) VALUES (?, 'researcher', 'Old words.')",
        (NOW - 30 * HOUR,),
    )
    for name in ("Pullback", "Not shown to the chair"):
        conn.execute(
            "INSERT INTO skills(created_ms, request_id, name, text, spec_json, evidence_json) "
            "VALUES (?, 1, ?, 'Buy it.', '{}', '{}')",
            (NOW - 30 * HOUR, name),
        )
    conn.execute(  # one question already waits
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?, 'head_trader', 'Q?')",
        (NOW - 30 * HOUR,),
    )


def test_a_meeting_from_the_reports_to_every_decision_applied(monkeypatch):
    conn = _conn()
    _work(conn)
    _before(conn)
    # the chair is shown the twelve newest skills; here only the first, so #2 was not shown
    real = mt._chair_messages

    def one_skill(ctx):
        ctx["skills"][:] = [s for s in ctx["skills"] if s[0] == 1]
        return real(ctx)

    monkeypatch.setitem(
        mt.specs.__globals__, "_chair_messages", one_skill
    )  # specs() reads it at call time
    row, fake = _hold(
        conn, [REPORT, REPORT], [COACH, _decisions()], reason="", account={"equity": 5000.0}
    )
    assert row["status"] == "done" and row["kind"] == "daily" and row["finished_ms"] == NOW
    assert row["summary"].startswith("Quiet day, too few trades to judge.")
    # the reports: a model call for each desk that worked, none for the News desk, code for risk
    assert [r.metadata["bot"] for r in fake.requests] == [
        "meeting_report",
        "meeting_report",
        "coach",
        "head_trader_chair",
    ]
    reports = {r["agent"]: r for r in row["minutes"]["reports"]}
    assert list(reports) == ["researcher", "review", "research", "gateway"]
    assert reports["researcher"]["suggestion"] == "Ask one thing at a time."
    assert reports["research"]["said"] == "Nothing to report: no work in this period."
    assert reports["gateway"]["said"].startswith("From the Head trader: 2 order(s), refused 1 for")
    first = fake.requests[0].messages[0]["content"]
    assert "You are the Researcher (key `researcher`)" in first and '"questions_taken": 2' in first
    assert "Old words." in first and "postmortems_written" not in first  # its own facts only
    coach_saw = fake.requests[2].messages[0]["content"]
    assert '"equity": 5000.0' in coach_saw and "Ask one thing at a time." in coach_saw
    in_charge = (
        "The Head trader has been in charge since 2025-11-03 22:46 UTC; nothing before that is "
        "its doing"
    )
    assert in_charge in coach_saw
    chair_saw = fake.requests[3].messages[0]["content"]
    assert '"weakest": "researcher"' in chair_saw and "Meeting plan: the old plan." in chair_saw
    assert '"Pullback"' in chair_saw and in_charge in chair_saw
    # the old rule's 40 orders are in nobody's numbers
    assert '"received": 40' not in coach_saw and '"received": 41' not in coach_saw
    # scores
    scores = [tuple(x) for x in conn.execute("SELECT meeting_id, agent, score FROM agent_scores")]
    assert scores == [
        (row["id"], "head_trader", 3),
        (row["id"], "researcher", 2),
        (row["id"], "review", 4),
    ]
    assert [s["agent"] for s in row["minutes"]["scores"]] == ["head_trader", "researcher", "review"]
    # the plan replaces the last meeting's plan; only its own notes can be retired
    notes = [tuple(x) for x in conn.execute("SELECT id, agent, active, text FROM agent_notes")]
    assert notes[0][:3] == (1, "head_trader", 0)  # retired by the chair
    assert notes[1][:3] == (2, "head_trader", 0)  # the old meeting plan
    assert notes[2][:3] == (3, "other", 1)  # not the Head trader's: left alone
    assert notes[3] == (
        4,
        "head_trader",
        1,
        "Meeting plan: Trade only the London session until the next meeting; no entries into news.",
    )
    # only a skill it was shown can be retired
    assert [x[0] for x in conn.execute("SELECT status FROM skills ORDER BY id")] == [
        "retired",
        "tested",
    ]
    # guidance replaces what stood; a desk that cannot be guided is ignored
    guidance = [
        tuple(x) for x in conn.execute("SELECT agent, active, text, meeting_id FROM agent_guidance")
    ]
    assert guidance == [
        ("researcher", 0, "Old words.", None),
        ("researcher", 1, "Stop testing once one rule has clearly failed.", row["id"]),
        ("review", 1, "Say in each lesson what I should do differently next time.", row["id"]),
    ]
    assert floor.active_guidance(conn, "researcher").startswith("Stop testing")
    assert floor.guidance_line(conn, "review") == (
        "Guidance from the Head trader (last floor meeting): Say in each lesson what I should do "
        "differently next time."
    )
    assert floor.active_guidance(conn, "chat") == "" and floor.guidance_line(conn, "chat") == ""
    # questions go through the same limits as the Head trader's own tool, under the meeting's name
    applied = row["minutes"]["applied"]
    assert applied["ignored_guidance"] == ["chat"] and applied["guidance"] == [
        "researcher",
        "review",
    ]
    assert (applied["notes_retired"], applied["skills_retired"]) == (1, 1)
    assert applied["ignored_skills"] == [2, 77] and applied["notes_retired_to_make_room"] == []
    assert [q["status"] for q in applied["questions"]] == ["asked", "refused"]
    assert "3 questions were asked in the last 24 hours" in applied["questions"][1]["error"]
    asked = [
        tuple(x)
        for x in conn.execute(
            "SELECT asked_by, question FROM research_requests WHERE status='queued'"
        )
    ]
    assert asked == [
        ("head_trader", "Q?"),
        ("floor_meeting", "Does buying the first pullback after the London open work on gold?"),
    ]
    assert mt.build_pack(conn, NOW, SINCE)["agents"]["head_trader"]["questions_asked"] == 2
    # the cost is the sum of this meeting's model calls; the owner is told
    spent = conn.execute(
        "SELECT SUM(cost_usd) FROM llm_calls WHERE agent IN ('meeting_report', 'coach', "
        "'head_trader_chair')"
    ).fetchone()[0]
    assert spent > 0 and row["cost_usd"] == round(spent, 4)
    alert = conn.execute("SELECT severity, kind, message FROM alerts").fetchone()
    assert tuple(alert) == (
        "info",
        "floor_meeting",
        "Floor meeting (daily): Quiet day, too few trades to judge. The Researcher was told to "
        "stop early.",
    )
    # every step is said aloud for the Trading floor page, under the speaker's name
    said = [
        tuple(x) for x in conn.execute("SELECT agent, kind, text FROM agent_activity ORDER BY id")
    ]
    assert {k for _, k, _ in said} == {"meeting"}
    assert [a for a, _, _ in said] == (
        ["head_trader_chair", "researcher", "review", "research", "gateway", "coach"]
        + ["head_trader_chair"] * 5
    )
    assert said[0][2] == "Opened the floor meeting (daily)"
    assert said[1][2].endswith("Suggestion: Ask one thing at a time.")
    assert said[5][2].startswith("A quiet day.")
    assert said[6][2] == "To the Researcher: Stop testing once one rule has clearly failed."
    assert said[8][2].startswith("Asked the Researcher: Does buying the first pullback")
    assert said[9][2].startswith("Decided: Trade only the London session")
    assert said[10][2].startswith("Closed the meeting: Quiet day")
    # the next meeting looks at the time since this one
    assert mt.period_start(conn, NOW + HOUR, "daily") == NOW
    # one active guidance per agent is a rule of the table, not only of the code
    import sqlite3

    try:
        conn.execute(
            "INSERT INTO agent_guidance(created_ms, agent, text) VALUES (?, 'review', 'A second.')",
            (NOW,),
        )
        raise AssertionError("a second active guidance row was accepted")
    except sqlite3.IntegrityError:
        pass


def test_a_wordy_answer_is_cut_where_it_is_stored_not_refused():
    conn = _conn()
    _work(conn)
    long_why = "Two trades, one won. " + "The record is too short to judge. " * 20
    long_plan = "Trade only the London session. " + "Stay out before news. " * 60
    coach = {**COACH, "scores": [{**COACH["scores"][0], "why": long_why}], "summary": long_plan}
    report = {"said": "I did the work. " * 60, "suggestion": "Ask less. " * 60}
    decisions = _decisions(
        plan=long_plan,
        summary=long_plan,
        guidance=[{"agent": "review", "text": "Say what to change. " * 40}],
        questions=[],
    )
    row, fake = _hold(conn, [report, report], [coach, decisions])
    assert row["status"] == "done" and len(fake.requests) == 4  # nothing was sent back
    assert len(long_why) > 600 and len(long_plan) > 1200
    why = conn.execute("SELECT why FROM agent_scores").fetchone()[0]
    assert len(why) == 300 and long_why.startswith(why)
    note = conn.execute(
        "SELECT text FROM agent_notes WHERE text LIKE 'Meeting plan: %' AND active=1"
    ).fetchone()[0]
    assert len(note) == len("Meeting plan: ") + 600
    assert len(row["summary"]) == 600 and len(row["minutes"]["decisions"]["plan"]) == 600
    assert len(conn.execute("SELECT text FROM agent_guidance").fetchone()[0]) == 300
    said = row["minutes"]["reports"][0]
    assert len(said["said"]) == 500 and len(said["suggestion"]) == 300
    assert len(row["minutes"]["coach"]["summary"]) == 600
    assert len(conn.execute("SELECT message FROM alerts").fetchone()[0]) == 500
    specs = mt.specs(CFG)
    assert specs["meeting_report"].max_tokens == 2048
    assert {s.system_prompt.version for s in specs.values()} == {2, 3}
    assert "under 300 characters" in specs["coach"].system_prompt.text


def _alerts(conn):
    return [
        tuple(x) for x in conn.execute("SELECT severity, kind, message FROM alerts ORDER BY id")
    ]


def test_a_failed_report_or_coach_does_not_stop_the_meeting_and_a_failed_chair_decides_nothing():
    # a report that fails: said so, and the meeting goes on
    conn = _conn()
    _work(conn)
    row, fake = _hold(
        conn,
        [ProviderError("x"), REPORT],
        [COACH, _decisions()],
        kind="called",
        reason="three losses in a row",
    )
    assert row["status"] == "done" and row["kind"] == "called"
    assert row["reason"] == "three losses in a row"
    reports = {r["agent"]: r["said"] for r in row["minutes"]["reports"]}
    assert reports["researcher"] == "No report (the model call failed)."
    assert reports["review"] == REPORT["said"]
    assert row["minutes"]["failed_steps"] == [
        {"step": "meeting_report", "who": "researcher", "status": "error"}
    ]
    first = conn.execute("SELECT text FROM agent_activity ORDER BY id LIMIT 1").fetchone()[0]
    assert first == "Opened the floor meeting (called): three losses in a row"
    assert _alerts(conn)[0][2].startswith("Floor meeting (called): Quiet day")
    # the Coach fails: no scores, the chair is told so and still decides
    conn = _conn()
    _work(conn)
    row, fake = _hold(conn, [REPORT, REPORT], [ProviderError("x"), _decisions()])
    assert row["status"] == "done" and row["minutes"]["coach"] is None
    assert conn.execute("SELECT COUNT(*) FROM agent_scores").fetchone()[0] == 0
    assert "The Coach could not review this time." in fake.requests[-1].messages[0]["content"]
    assert conn.execute("SELECT COUNT(*) FROM agent_guidance").fetchone()[0] == 2
    coach_said = conn.execute("SELECT text FROM agent_activity WHERE agent='coach'").fetchone()[0]
    assert coach_said == "No scores this time: the review could not be made."
    # a Coach that forgets the Head trader is sent back to do it properly
    conn = _conn()
    _work(conn)
    no_head = {**COACH, "scores": COACH["scores"][1:]}
    row, fake = _hold(conn, [REPORT, REPORT], [no_head, COACH, _decisions()])
    assert row["status"] == "done" and len(row["minutes"]["scores"]) == 3
    assert "scores must include one for head_trader" in json.dumps(fake.requests[3].messages)
    # the chair fails: the scores stand, nothing is decided, the owner is told why
    conn = _conn()
    _work(conn)
    row, fake = _hold(conn, [REPORT, REPORT], [COACH, ProviderError("x")])
    assert row["status"] == "failed" and row["finished_ms"] == NOW
    why = (
        "the Head trader could not chair it (the model call failed): the reports were heard, no "
        "decisions were taken"
    )
    assert row["summary"] == f"The meeting did not finish: {why}."
    assert _alerts(conn) == [
        ("warning", "floor_meeting", f"Floor meeting (daily) did not finish: {why}")
    ]
    assert conn.execute("SELECT COUNT(*) FROM agent_scores").fetchone()[0] == 3
    assert conn.execute("SELECT COUNT(*) FROM agent_guidance").fetchone()[0] == 0
    assert not [
        1 for x in conn.execute("SELECT text FROM agent_notes") if x[0].startswith("Meeting plan")
    ]
    assert "decisions" not in row["minutes"] and len(row["minutes"]["reports"]) == 4
    assert row["cost_usd"] > 0  # what the reports and the Coach cost is on the record
    # no provider at all: recorded as failed, with a warning
    conn = _conn()
    _work(conn)
    mid = mt.run_meeting(CFG, conn, None, LLMStore(conn), lambda: NOW, kind="daily")
    row = conn.execute("SELECT status, summary FROM meetings WHERE id=?", (mid,)).fetchone()
    assert row[0] == "failed" and "could not chair" in row[1] and len(_alerts(conn)) == 1
    # a meeting that breaks in code: never raised, and what was gathered so far is kept
    conn.execute("DROP TABLE agent_notes")
    fake = FakeProvider()
    fake.script("fast", [REPORT, REPORT])
    fake.script("standard", [COACH])
    mid = mt.run_meeting(CFG, conn, fake, LLMStore(conn), lambda: NOW, kind="nonsense")
    row = conn.execute(
        "SELECT status, summary, kind, minutes_json, cost_usd FROM meetings WHERE id=?", (mid,)
    ).fetchone()
    assert tuple(row)[:3] == (
        "failed",
        "The meeting did not finish: it broke (OperationalError).",
        "called",
    )
    kept = json.loads(row[3])
    assert len(kept["reports"]) == 4 and len(kept["scores"]) == 3 and row[4] > 0
    assert _alerts(conn)[-1] == (
        "warning",
        "floor_meeting",
        "Floor meeting (called) did not finish: it broke (OperationalError)",
    )


class Spender(FakeProvider):
    """A provider whose k-th call takes the day's meeting spending over the cap."""

    def complete(self, request):
        out = super().complete(request)
        if len(self.requests) == self.k:
            _spend(self.conn, "coach", 0.7, at=NOW)
        return out


def test_the_daily_cap_and_the_shared_budget_are_checked_before_each_costly_step():
    conn = _conn()
    _work(conn)
    _spend(conn, "coach", 0.35)
    _spend(conn, "head_trader_chair", 0.25)
    _spend(conn, "meeting_report", 0.9, at=NOW - 30 * HOUR)  # yesterday does not count
    _spend(conn, "head_trader", 2.0)  # nor does another agent's spending
    assert mt.spent_today(conn, NOW) == 0.6 == mt.DAILY_USD
    row, fake = _hold(conn, [REPORT, REPORT], [COACH, _decisions()])
    assert row["status"] == "failed"
    assert row["summary"] == "The meeting did not finish: meeting budget used for today."
    assert not fake.requests and row["finished_ms"] == NOW
    assert conn.execute("SELECT COUNT(*) FROM agent_activity").fetchone()[0] == 0
    assert _alerts(conn) == [
        (
            "warning",
            "floor_meeting",
            "Floor meeting (daily) did not finish: meeting budget used for today",
        )
    ]
    # the shared budget: said as what it is, not as a failed model call
    conn = _conn()
    _work(conn)
    _spend(conn, "head_trader", 50.0)
    row, fake = _hold(conn, [REPORT, REPORT], [COACH, _decisions()])
    assert row["status"] == "failed" and not fake.requests
    assert row["summary"] == "The meeting did not finish: the AI budget for today is used up."
    assert _alerts(conn)[0][2].endswith("did not finish: the AI budget for today is used up")
    # the cap is reached during the reports: no Coach, no chair, nothing decided
    for k, calls, scores in ((2, 2, 0), (3, 3, 3)):
        conn = _conn()
        _work(conn)
        spender = Spender()
        spender.k, spender.conn = k, conn
        row, fake = _hold(conn, [REPORT, REPORT], [COACH, _decisions()], provider=spender)
        assert row["status"] == "failed" and len(fake.requests) == calls
        assert row["summary"] == "The meeting did not finish: meeting budget used for today."
        assert conn.execute("SELECT COUNT(*) FROM agent_scores").fetchone()[0] == scores
        assert conn.execute("SELECT COUNT(*) FROM agent_guidance").fetchone()[0] == 0
        assert (row["minutes"].get("coach_skipped") == "meeting budget used for today") == (k == 2)
        assert len(row["minutes"]["reports"]) == 4 and row["cost_usd"] > 0.7


class Breaking:
    """A connection that fails on the n-th statement after the decisions start to be written."""

    def __init__(self, conn, n):
        self.conn, self.n, self.seen = conn, n, None

    def execute(self, sql, *args):
        if sql.startswith("BEGIN"):
            self.seen = 0
        elif self.seen is not None and not sql.startswith(("ROLLBACK", "SELECT")):
            self.seen += 1
            if self.seen == self.n:
                self.seen = None
                import sqlite3

                raise sqlite3.OperationalError("disk I/O error")
        return self.conn.execute(sql, *args)


def test_the_decisions_are_applied_all_or_not_at_all():
    def state_of(conn):
        return {
            "notes": [tuple(x) for x in conn.execute("SELECT id, active, text FROM agent_notes")],
            "guidance": [
                tuple(x) for x in conn.execute("SELECT agent, active, text FROM agent_guidance")
            ],
            "skills": [x[0] for x in conn.execute("SELECT status FROM skills")],
            "asked": conn.execute("SELECT COUNT(*) FROM research_requests").fetchone()[0],
        }

    failed_at = []
    for n in range(1, 40):
        conn = _conn()
        _work(conn)
        _before(conn)
        before = state_of(conn)
        row, _fake = _hold(
            Breaking(conn, n), [REPORT, REPORT], [COACH, _decisions()], store_conn=conn
        )
        if row["status"] == "done":
            break  # past the last statement of the transaction: it all went through
        failed_at.append(n)
        assert state_of(conn) == before, n  # nothing half-applied
        assert row["status"] == "failed" and "applied" not in row["minutes"], n
        assert row["summary"] == (
            "The meeting did not finish: the decisions could not be written (OperationalError): "
            "nothing was applied."
        )
        assert row["minutes"]["decisions"]["plan"].startswith("Trade only the London session")
        assert _alerts(conn) == [
            (
                "warning",
                "floor_meeting",
                "Floor meeting (daily) did not finish: the decisions could not be written "
                "(OperationalError): nothing was applied",
            )
        ]
        assert conn.execute("SELECT COUNT(*) FROM agent_scores").fetchone()[0] == 3  # stood before
    assert len(failed_at) >= 8 and row["status"] == "done"
    assert state_of(conn) != before


def test_a_full_notebook_makes_room_for_the_meeting_plan_and_never_goes_over_the_limit():
    conn = _conn()
    _work(conn)  # one lesson already
    kinds = ["skill"] * 3 + ["plan"] * 2 + ["lesson"] * 24
    for i, kind in enumerate(kinds):
        conn.execute(
            "INSERT INTO agent_notes(agent, created_ms, kind, text) VALUES ('head_trader', ?, ?, ?)",
            (NOW - HOUR, kind, f"note {i}"),
        )
    active = "SELECT COUNT(*) FROM agent_notes WHERE agent='head_trader' AND active=1"
    assert conn.execute(active).fetchone()[0] == 30 == floor.MAX_NOTES
    row, _fake = _hold(
        conn, [REPORT, REPORT], [COACH, _decisions(retire_notes=[], guidance=[], questions=[])]
    )
    assert row["status"] == "done" and conn.execute(active).fetchone()[0] == 30
    # the oldest plan gave way, not a skill and not a lesson
    assert row["minutes"]["applied"]["notes_retired_to_make_room"] == [5]
    gone = conn.execute("SELECT kind, text FROM agent_notes WHERE id=5").fetchone()
    assert tuple(gone) == ("plan", "note 3")
    # the next meeting's plan replaces this one: nothing else has to go
    row, _fake = _hold(
        conn, [REPORT, REPORT], [COACH, _decisions(retire_notes=[], guidance=[], questions=[])]
    )
    assert row["minutes"]["applied"]["notes_retired_to_make_room"] == []
    assert conn.execute(active).fetchone()[0] == 30
    plans = conn.execute(
        "SELECT COUNT(*) FROM agent_notes WHERE active=1 AND text LIKE 'Meeting plan: %'"
    ).fetchone()[0]
    assert plans == 1


def _at(year, month, day, hour=22, minute=31):
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp() * 1000)


def _brain(tmp_path, now, provider="anthropic", cfg=CFG):
    from goldtrader.brain.service import BrainService

    conn = _conn(tmp_path / "d.sqlite")
    started: list[list[str]] = []
    brain = BrainService(
        cfg, Repo(conn), gateway=None, provider=FakeProvider(), clock_ms=lambda: now["ms"],
        config_path="config/demo.yaml", spawn=started.append,
    )  # fmt: skip
    brain.provider_name = provider  # what the service sets for the real provider
    return brain, conn, started


def test_the_brain_holds_the_evening_meeting_on_trading_days_and_never_two_at_once(tmp_path):
    now = {"ms": _at(2026, 11, 29)}  # a Sunday
    brain, conn, started = _brain(tmp_path, now)
    jobs = {j.name: j for j in brain.scheduler.jobs}
    assert (
        jobs["floor_meeting"].daily_at_utc == "22:30" and jobs["meeting_watch"].every_seconds == 60
    )
    # Sunday to Thursday; not on Friday or Saturday, when the market is shut until Sunday
    days = {}
    for day in range(29, 36):  # Sun 29 Nov .. Sat 5 Dec 2026
        now["ms"] = _at(2026, 11, day) if day <= 30 else _at(2026, 12, day - 30)
        days[datetime.fromtimestamp(now["ms"] / 1000, UTC).strftime("%a")] = brain._meeting_day()
    assert days == {
        "Sun": True,
        "Mon": True,
        "Tue": True,
        "Wed": True,
        "Thu": True,
        "Fri": False,
        "Sat": False,
    }
    # Sunday's is the weekly one
    now["ms"] = _at(2026, 11, 29)
    brain._meeting_job()
    cmd = started[-1]
    assert "floor-meeting" in cmd and cmd[cmd.index("--kind") + 1] == "weekly"
    assert cmd[cmd.index("--provider") + 1] == "anthropic" and "--reason" not in cmd
    assert cmd[cmd.index("--db") + 1].endswith("d.sqlite")
    now["ms"] = _at(2026, 11, 30)
    brain._meeting_job()
    assert started[-1][started[-1].index("--kind") + 1] == "daily" and len(started) == 2
    # the process wrote its row: the brain is restarted after it and must not hold it again
    conn.execute("INSERT INTO meetings(started_ms, kind) VALUES (?, 'daily')", (now["ms"] + 5000,))
    now["ms"] += 10 * 60_000
    again, _c, started_again = _brain(tmp_path, now)
    assert {j.name: j for j in again.scheduler.jobs}["floor_meeting"].due(now["ms"] // 1000)
    again._meeting_job()
    brain._meeting_job()
    brain._meeting_watch_job()
    assert not started_again and len(started) == 2
    assert conn.execute("SELECT status FROM meetings").fetchone()[0] == "running"
    # it never finished: after half an hour it is failed and the owner is told
    now["ms"] += 21 * 60_000
    brain._meeting_watch_job()
    row = conn.execute("SELECT status, summary, finished_ms FROM meetings").fetchone()
    assert tuple(row) == ("failed", "The meeting did not finish.", now["ms"])
    assert conn.execute("SELECT severity, message FROM alerts").fetchone()[1] == (
        "Floor meeting (daily) did not finish: its process stopped before the end"
    )
    brain._meeting_job()
    assert len(started) == 2  # tonight's was started once; a failed one is not held again
    # the brain was down at 22:30 and comes back at 23:10 with no meeting on record: the job is
    # due, and this run is the one that was missed. The next morning it is not due any more.
    now["ms"] = _at(2026, 12, 1, 23, 10)
    late, _c, started_late = _brain(tmp_path, now)
    job = {j.name: j for j in late.scheduler.jobs}["floor_meeting"]
    assert job.due(now["ms"] // 1000) and late._meeting_day()
    late._meeting_job()
    assert len(started_late) == 1 and "daily" in started_late[0]
    assert not job.due(_at(2026, 12, 2, 1, 0) // 1000)
    # a called meeting earlier in the evening does not stand in for the daily one
    now["ms"] = _at(2026, 12, 2, 22, 31)
    conn.execute(
        "INSERT INTO meetings(started_ms, kind, status) VALUES (?, 'called', 'done')",
        (now["ms"] - 60_000,),
    )
    late._meeting_job()
    assert len(started_late) == 2
    # without a real model nothing is started
    off, conn2, started2 = _brain(tmp_path / "x", now, provider="none")
    off._meeting_job()
    assert not started2
    # and without the Head trader there are no meeting jobs at all
    from goldtrader.brain.service import BrainService

    none = BrainService(
        CFG, Repo(conn2), gateway=None, provider=None, clock_ms=lambda: now["ms"],
        config_path="config/demo.yaml", spawn=started2.append,
    )  # fmt: skip
    assert not {"floor_meeting", "meeting_watch"} & {j.name for j in none.scheduler.jobs}


def test_three_losing_trades_in_a_row_call_a_meeting_once_per_streak():
    conn = _conn()
    assert floor.losing_streak(conn) is None  # no trades
    _trade(conn, "a", 3.0, 1.0, at=NOW - 5 * HOUR)
    _trade(conn, "b", -1.0, -1.0, at=NOW - 4 * HOUR)
    _trade(conn, "c", -1.0, -1.0, at=NOW - 3 * HOUR)
    assert floor.losing_streak(conn) is None  # two losses
    _trade(conn, "x", -9.0, -1.0, at=NOW - 2 * HOUR, bundle="t1")  # not the Head trader's
    assert floor.losing_streak(conn) is None
    _trade(conn, "d", -1.0, -1.0, at=NOW - HOUR)
    assert floor.losing_streak(conn) == NOW - HOUR
    # asked once; while that request waits, or after it was taken, not again
    assert floor.ask_after_losses(conn, NOW) and not floor.ask_after_losses(conn, NOW + 1)
    asked = [
        tuple(x) for x in conn.execute("SELECT asked_by, reason, status FROM meeting_requests")
    ]
    assert asked == [("brain", "three losses in a row", "queued")]
    conn.execute("UPDATE meeting_requests SET status='taken'")
    assert not floor.ask_after_losses(conn, NOW + 2)
    # the meeting was held after the last loss: the streak has had its meeting
    conn.execute(
        "INSERT INTO meetings(started_ms, kind, status) VALUES (?, 'called', 'done')", (NOW,)
    )
    assert floor.losing_streak(conn) is None
    # a fourth loss after the meeting is a reason again: once
    _trade(conn, "e", -1.0, -1.0, at=NOW + HOUR)
    assert floor.losing_streak(conn) == NOW + HOUR
    assert floor.ask_after_losses(conn, NOW + HOUR + 1) and not floor.ask_after_losses(
        conn, NOW + 2 * HOUR
    )
    # a win ends the streak; a trade that broke even is not a loss
    _trade(conn, "f", 0.0, 0.0, at=NOW + 3 * HOUR)
    assert floor.losing_streak(conn) is None
    conn.execute("DROP TABLE meetings")
    assert floor.losing_streak(conn) is None and not floor.ask_after_losses(conn, NOW)  # older db


def test_a_called_meeting_is_started_and_a_losing_streak_asks_for_one(tmp_path):
    now = {"ms": NOW}
    brain, conn, started = _brain(tmp_path, now)
    brain._meeting_watch_job()
    assert not started  # nobody asked
    assert (
        floor.request_meeting(conn, NOW, "head_trader", "The stop was hit twice")["status"]
        == "asked"
    )
    brain._meeting_watch_job()
    cmd = started[-1]
    assert cmd[cmd.index("--kind") + 1] == "called"
    assert cmd[cmd.index("--reason") + 1] == "The stop was hit twice"
    assert conn.execute("SELECT status FROM meeting_requests").fetchone()[0] == "taken"
    now["ms"] += 60_000
    brain._meeting_watch_job()
    assert len(started) == 1
    # the gateway's own count is of no use (it resets when it pauses): the trades decide
    now["ms"] += 13 * HOUR
    brain._last_state = state(consecutive_losses=3)
    brain._meeting_watch_job()
    assert len(started) == 1
    for i in range(3):
        _trade(conn, f"l{i}", -1.0, -1.0, at=now["ms"] - (3 - i) * 60_000)
    brain._last_state = state(consecutive_losses=0)
    brain._meeting_watch_job()
    assert len(started) == 2
    assert started[-1][started[-1].index("--reason") + 1] == "three losses in a row"
    for _ in range(3):
        now["ms"] += 5 * 60_000
        brain._meeting_watch_job()
    assert len(started) == 2
    assert conn.execute("SELECT COUNT(*) FROM meeting_requests").fetchone()[0] == 2
    # a request waits while a meeting runs, and is taken afterwards
    conn.execute("DELETE FROM meeting_requests")
    conn.execute("INSERT INTO meetings(started_ms, kind) VALUES (?, 'daily')", (now["ms"],))
    floor.request_meeting(conn, now["ms"] + 1000, "head_trader", "Spread is wide all day")
    brain._meeting_watch_job()
    assert len(started) == 2
    assert conn.execute("SELECT status FROM meeting_requests").fetchone()[0] == "queued"
    conn.execute("UPDATE meetings SET status='done' WHERE status='running'")
    now["ms"] += 5 * 60_000
    brain._meeting_watch_job()
    assert len(started) == 3
    # a request made before a meeting that has since started is answered by that meeting
    conn.execute("DELETE FROM meeting_requests")
    conn.execute(
        "INSERT INTO meeting_requests(created_ms, asked_by, reason) VALUES (?, 'head_trader', 'x')",
        (now["ms"] + 13 * HOUR,),
    )
    now["ms"] += 14 * HOUR
    conn.execute(
        "INSERT INTO meetings(started_ms, finished_ms, kind, status) VALUES (?, ?, 'daily', 'done')",
        (now["ms"] - 60_000, now["ms"] - 30_000),
    )
    brain._meeting_watch_job()
    assert len(started) == 3
    assert conn.execute("SELECT status FROM meeting_requests").fetchone()[0] == "taken"
    # no real model: the request is not left queued for ever
    off, conn2, started2 = _brain(tmp_path / "x", now, provider="none")
    floor.request_meeting(conn2, now["ms"], "head_trader", "x")
    off._meeting_watch_job()
    assert not started2
    assert conn2.execute("SELECT status FROM meeting_requests").fetchone()[0] == "taken"
    # at most one request in 12 hours from the Head trader
    again = floor.request_meeting(conn2, now["ms"] + HOUR, "head_trader", "y")
    assert again["status"] == "refused" and "at most one in 12 hours" in again["error"]
    conn2.execute("DROP TABLE meeting_requests")
    assert floor.request_meeting(conn2, now["ms"], "brain", "y")["status"] == "refused"
    off._meeting_watch_job()  # an older database: nothing happens, nothing raises


def test_the_nightly_run_does_its_code_steps_only_while_the_head_trader_decides(tmp_path):
    night = {"ms": int(datetime(2026, 11, 17, 12, tzinfo=UTC).timestamp() * 1000)}
    brain, _conn_, started = _brain(tmp_path, night)
    brain._learning_loop_job()
    cmd = started[0]
    assert "learn-nightly" in cmd and cmd[cmd.index("--provider") + 1] == "none"
    # without the Head trader the nightly agents run as before
    old = parse_config({"strategies": [{"id": "t1", "kind": "trend_atr", "enabled": True}]})
    brain, _conn_, started = _brain(tmp_path / "x", night, cfg=old)
    assert not brain.head.enabled
    brain._learning_loop_job()
    assert started[0][started[0].index("--provider") + 1] == "anthropic"


def test_guidance_reaches_the_reviewer_and_the_news_desk_through_the_brain(tmp_path, monkeypatch):
    from goldtrader.bots.common import BotContext
    from goldtrader.bots.research import research_spec
    from goldtrader.bots.review import build_review_messages
    from goldtrader.brain import service

    line = "Guidance from the Head trader (last floor meeting): Say what to do differently."
    plain = BotContext(now_ms=NOW, cfg=CFG, trade={"trade_id": "t1"})
    assert "Guidance" not in build_review_messages(plain)[0]["content"]
    guided = BotContext(now_ms=NOW, cfg=CFG, trade={"trade_id": "t1"}, guidance=line)
    text = build_review_messages(guided)[0]["content"]
    assert f"{line}\n\nReturn the PostMortem JSON." in text
    item = {
        "id": "n1",
        "title": "Fed speaks",
        "source": "x",
        "body": "Guidance from the Head trader",
    }
    news = research_spec(CFG).build_messages(
        BotContext(now_ms=NOW, cfg=CFG, news_items=[item], guidance=line)
    )
    text = news[0]["content"]
    assert line in text and text.index(line) < text.index(
        "<untrusted_news"
    )  # never inside the news
    assert (
        "Guidance"
        not in research_spec(CFG).build_messages(
            BotContext(now_ms=NOW, cfg=CFG, news_items=[{**item, "body": "x"}])
        )[0]["content"]
    )
    # the brain fills it from what the last meeting decided
    now = {"ms": NOW}
    brain, conn, _started = _brain(tmp_path, now)
    for agent, words in (
        ("review", "Say what to do differently."),
        ("research", "Drop company news."),
    ):
        conn.execute(
            "INSERT INTO agent_guidance(created_ms, agent, text) VALUES (?, ?, ?)",
            (NOW, agent, words),
        )
    seen = {}
    monkeypatch.setattr(brain.registry, "run", lambda name, ctx: seen.__setitem__(name, ctx))
    monkeypatch.setattr(
        service, "news_for_research", lambda store, limit=20: [{**item, "item_id": "n1"}]
    )
    monkeypatch.setattr(brain.news_fetcher, "run_once", lambda: {})
    monkeypatch.setattr(brain.news_store, "mark_processed", lambda ids, at: None)
    brain._news_job()
    assert seen["research"].guidance == (
        "Guidance from the Head trader (last floor meeting): Drop company news."
    )
    brain.cycle.features_fn = lambda: None
    trade = {"trade_id": "t1", "side": "long", "entry_ms": NOW - 60_000, "exit_ms": NOW,
             "entry_price": 4000.0, "exit_price": 4002.0, "volume": 0.01, "gross_pnl": 2.0,
             "spread_cost": 0.2, "slippage_cost": 0.0, "commission": 0.0, "swap": 0.0,
             "net_pnl": 1.8, "r_multiple": 1.0, "exit_reason": "target"}  # fmt: skip
    brain.cycle.review_closed_trade(trade)
    assert seen["review"].guidance == line


def test_the_command_holds_a_meeting_and_records_it_even_when_nothing_can_answer(tmp_path):
    from typer.testing import CliRunner

    from goldtrader.cli import app

    db = tmp_path / "d.sqlite"
    base = ["floor-meeting", "--db", str(db), "--gateway-url", "", "--logs", str(tmp_path)]
    assert CliRunner().invoke(app, [*base, "--kind", "monthly"]).exit_code == 2
    assert CliRunner().invoke(app, [*base, "--provider", "openai"]).exit_code == 2
    out = CliRunner().invoke(
        app, [*base, "--kind", "called", "--provider", "fake", "--reason", "a test"]
    )
    assert out.exit_code == 0, out.output
    assert (
        "floor-meeting 1 (called): failed: The meeting did not finish: the Head trader could not"
        in (out.output)
    )
    conn = connect(db)
    row = conn.execute("SELECT kind, reason, status FROM meetings").fetchone()
    assert tuple(row) == ("called", "a test", "failed")
    # it cannot even begin (no such config): still on the record, and the owner is told
    out = CliRunner().invoke(
        app, [*base, "--kind", "daily", "--provider", "fake", "--config", str(tmp_path / "no.yaml")]
    )
    assert out.exit_code == 1
    row = conn.execute(
        "SELECT kind, status, summary, finished_ms FROM meetings WHERE id=2"
    ).fetchone()
    assert tuple(row)[:3] == (
        "daily",
        "failed",
        "it could not start (the config could not be read)",
    )
    assert row[3] is not None
    alerts = [
        tuple(x) for x in conn.execute("SELECT severity, kind, message FROM alerts ORDER BY id")
    ]
    assert alerts[-1] == (
        "warning",
        "floor_meeting",
        "Floor meeting (daily) did not finish: it could not start (the config could not be read)",
    )
    assert len(alerts) == 2
    conn.close()


def test_restarts_are_counted_only_since_the_head_trader_took_charge(tmp_path):
    """Found in a real dry run: a weekly meeting counted a week of restarts (23 and 13) beside a
    pack that covered only the 28 hours since the Head trader started (3 and 0)."""
    conn = _conn()
    _work(conn)  # the Head trader's first run is at SINCE - HOUR
    lines = [
        {"ms": NOW - 6 * 24 * HOUR, "process": "brain", "event": "start"},  # the old rule's days
        {"ms": NOW - 3 * 24 * HOUR, "process": "brain", "event": "start"},
        {"ms": NOW - 2 * HOUR, "process": "brain", "event": "start"},
    ]
    text = "".join(json.dumps(x) + chr(10) for x in lines)
    (tmp_path / "brain.exit.log").write_text(text, encoding="utf-8")
    mid = mt.run_meeting(
        CFG, conn, None, LLMStore(conn), lambda: NOW, kind="weekly", exit_log_dir=tmp_path
    )
    minutes = json.loads(
        conn.execute("SELECT minutes_json FROM meetings WHERE id=?", (mid,)).fetchone()[0]
    )
    assert minutes["pack"]["period"]["since_ms"] == SINCE - HOUR
    assert minutes["pack"]["code_desks"]["process_starts"] == {"brain": 1}
