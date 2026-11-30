"""The Researcher (step 2 of D-098): tests the Head trader's ideas on history, in its own process.

No real lab and no real history here: the lab is a stand-in that returns fixed numbers, so these
tests are about what the Researcher does with them."""

from __future__ import annotations

import json

import pandas as pd

from goldtrader.brain import researcher as rs
from goldtrader.brain.researcher import Researcher, queue_step
from goldtrader.config.loader import parse_config
from goldtrader.db import Repo, connect, migrate
from goldtrader.llm.fake import FakeProvider
from goldtrader.llm.provider import ProviderError, ToolCall, Usage
from goldtrader.llm.store import LLMStore
from goldtrader.research import lab as lab_mod
from goldtrader.research import rules
from tests.test_bots_helpers import NOW

QUESTION = "Does buying a pullback to the 1-hour average in an uptrend work?"


def _rule(stop: float = 4.0) -> dict:
    return {
        "entry": {"type": "pullback", "minutes": 15, "trend_minutes": 60},
        "filters": [{"type": "hours", "from": 7, "to": 17}],
        "exit": {"stop_atr": stop, "target_atr": stop * 2},
    }


GOOD, BAD = json.dumps(_rule(4.0)), json.dumps(_rule(3.0))
PERIOD = {"n": 300, "mean_r": 0.12, "net": 210.0, "win": 0.41}


class FakeLab:
    """A rule with a stop of 4 x ATR is positive in all three periods; any other is not."""

    stop_max = 5.5
    cuts = [0, 100 * 86400, 200 * 86400, 820 * 86400]

    def __init__(self, conn=None, unseen_mean_r=0.05, unseen_n=640, unseen=None, hook=None):
        self.conn, self.unseen_mean_r, self.unseen_n = conn, unseen_mean_r, unseen_n
        self.unseen, self.hook = unseen, hook  # unseen: (rs, days) to return as they are
        self.evaluated: list[dict] = []
        self.unseen_runs: list[tuple[int, int]] = []
        self.status_during: list[str] = []

    def evaluate(self, spec, stop_after=5):
        assert stop_after == 2
        self.evaluated.append(spec)
        if self.hook:
            self.hook()
        if self.conn is not None:
            self.status_during += [
                r[0] for r in self.conn.execute("SELECT status FROM research_requests")
            ]
        out = {"window": [0, 820 * 86400], "n": 900, "entry": {"p_adjusted": 0.03}}
        if spec["exit"]["stop_atr"] == 4.0:
            return {
                **out,
                "gate": 2,
                "failed_at": None,
                "status": "pending",
                "periods": [PERIOD] * 3,
                "mean_r": 0.12,
                "net": 630.0,
            }
        return {
            **out,
            "gate": 1,
            "failed_at": "periods",
            "status": "failed",
            "why": "not positive in period B",
            "periods": [PERIOD, {**PERIOD, "mean_r": -0.2, "net": -300.0}, PERIOD],
            "mean_r": 0.01,
            "net": 120.0,
        }

    def _run(self, df, strategy, opts):
        self.unseen_runs.append((len(df), int(df["time"].max())))
        if self.hook:
            self.hook()
        if self.unseen is not None:
            rs_, days = self.unseen
            mean = sum(rs_) / len(rs_)
            return {
                "n": len(rs_),
                "mean_r": round(mean, 4),
                "net": round(sum(rs_) * 10, 2),
                "win": 0.5,
                "rs": list(rs_),
                "days": list(days),
            }
        n, r = self.unseen_n, self.unseen_mean_r
        day0 = 18_700  # March 2021
        return {
            "n": n,
            "mean_r": r,
            "net": round(n * r * 10, 2),
            "win": 0.4,
            "rs": [r] * n,
            "days": [day0 + i for i in range(n)],
        }


def _unseen_frame() -> pd.DataFrame:
    """600 bars of 2021 and 50 bars from after the cut, which must never be used."""
    old = [1_609_459_200 + 60 * i for i in range(600)]
    new = [rs.UNSEEN_BEFORE_S + 60 * i for i in range(50)]
    return pd.DataFrame({"time": old + new})


def _desk(unseen=True, lab=None, ask=True):
    conn = connect(None)
    migrate(conn)
    cfg = parse_config({"owner": {"mode": "demo"}, "head_trader": {"enabled": True}})
    fake = FakeProvider()
    lab = lab or FakeLab(conn)
    lab.conn = conn
    clock = {"t": NOW}
    r = Researcher(
        cfg,
        conn,
        fake,
        LLMStore(conn),
        lambda: clock["t"],
        lab,
        _unseen_frame() if unseen else None,
    )
    rid = None
    if ask:
        rid = conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
            (NOW, "head_trader", QUESTION),
        ).lastrowid
    return r, fake, conn, lab, rid


def _answer(**skill) -> dict:
    return {
        "answer": "Tested on 820 days: 900 trades, +0.12 R each, positive in all three periods.",
        "skill_name": None,
        "skill_text": None,
        "skill_rule_json": None,
        **skill,
    }


SKILL = {
    "skill_name": "Pullback with the 1-hour trend",
    "skill_text": "In London and New York hours, buy a 15-minute pullback in a 1-hour uptrend. "
    "Stop 4 x ATR, target 8 x ATR. Cancelled when the 1-hour trend turns.",
    "skill_rule_json": GOOD,
}


def _request(conn, rid) -> dict:
    return dict(conn.execute("SELECT * FROM research_requests WHERE id=?", (rid,)).fetchone())


def _results(fake) -> dict:
    out = {}
    for m in fake.requests[-1].messages:
        if isinstance(m["content"], list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    out[b["tool_use_id"]] = json.loads(b["content"])
    return out


def test_a_question_is_taken_tested_and_answered():
    r, fake, conn, lab, rid = _desk()
    fake.script(
        "standard",
        [
            ToolCall("a", "get_rule_language", {}),
            ToolCall("b", "test_rule", {"rule_json": BAD}),
            _answer(answer="No. 900 trades, but it lost in period B: it does not work."),
        ],
    )
    assert r.next_request() == rid
    assert r.run_request(rid) == "done"
    assert lab.status_during == ["running"]  # marked while the backtest ran
    row = _request(conn, rid)
    assert row["status"] == "done" and row["answer"].startswith("No. 900 trades")
    assert row["started_ms"] == NOW and row["finished_ms"] == NOW and row["run_id"]
    kept = json.loads(row["results_json"])
    assert len(kept["tests"]) == 1 and not kept["tests"][0]["positive_in_all_periods"]
    assert kept["unseen"] is None and kept["run"]["status"] == "ok"
    assert r.next_request() is None and r.run_request(rid) == "not queued"
    # what the model was given and what came back
    assert QUESTION in fake.requests[0].messages[0]["content"]
    assert "are available for one confirmation" in fake.requests[0].messages[0]["content"]
    res = _results(fake)
    assert (
        res["a"]["stop_atr_at_most"] == 5.5 and "pullback" in res["a"]["blocks_and_ranges"]["entry"]
    )
    assert res["a"]["example_in_words"].startswith("Enter after a pullback")
    t = res["b"]
    assert (t["n"], t["mean_r"], t["net_usd"], t["entry_p"]) == (900, 0.01, 120.0, 0.03)
    assert t["periods"][1] == [300, -0.2, -300.0] and t["why"] == "not positive in period B"
    assert t["days"] == 820 and t["tests_left"] == 3 and t["what"].startswith("Enter after")
    # the rule is in the lab notebook like any other, with the question as the reason
    idea = conn.execute(
        "SELECT source, rationale, status, failed_at, tested_ms FROM research_ideas"
    ).fetchone()
    assert tuple(idea) == ("researcher", QUESTION, "failed", "periods", NOW)
    # the floor log: one line when it starts, one when it answers, under its own name
    said = [tuple(x) for x in conn.execute("SELECT agent, text FROM agent_activity ORDER BY id")]
    assert {a for a, _ in said} == {"researcher"}
    assert said[0][1] == f"Researcher took the question: {QUESTION}"
    assert said[-1][1].startswith("Researcher answered: No. 900 trades")
    assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0] == 0


def test_a_rule_that_holds_on_the_unseen_years_becomes_a_skill_with_its_evidence():
    r, fake, conn, lab, rid = _desk()
    fake.script(
        "standard",
        [
            ToolCall("a", "test_rule", {"rule_json": GOOD}),
            ToolCall("b", "confirm_on_unseen", {"rule_json": GOOD}),
            _answer(**SKILL),
        ],
    )
    assert r.run_request(rid) == "done: skill #1 saved"
    # only bars before 2024 were used, although the frame held newer ones
    assert lab.unseen_runs == [(600, 1_609_459_200 + 60 * 599)]
    u = _results(fake)["b"]
    assert (u["n"], u["mean_r"], u["net_usd"], u["win_rate"], u["holds"]) == (
        640,
        0.05,
        320.0,
        0.4,
        True,
    )
    assert [y[0] for y in u["by_year"]] == [2021, 2022] and sum(y[1] for y in u["by_year"]) == 640
    assert u["by_day_lower_r"] == 0.05
    skill = dict(conn.execute("SELECT * FROM skills").fetchone())
    assert skill["name"] == SKILL["skill_name"] and skill["status"] == "tested"
    # the text starts with what was tested, in code's words; the model's own words are notes
    what = rules.describe(rules.validate(_rule(4.0), 5.5))
    assert skill["request_id"] == rid
    assert skill["text"] == f"{what} Notes: {SKILL['skill_text']}"
    assert json.loads(skill["spec_json"]) == rules.validate(_rule(4.0), 5.5)
    ev = json.loads(skill["evidence_json"])
    assert ev["discovery"]["positive_in_all_periods"] and ev["discovery"]["n"] == 900
    assert ev["unseen"]["holds"] and ev["unseen"]["n"] == 640
    assert ev["unseen_uses_before"] == 0 and u["unseen_uses_before"] == 0
    # a rule that passed the three periods stays open for the lab's costly gates
    idea = conn.execute("SELECT status, gate, tested_ms, results_json FROM research_ideas")
    status, gate, tested_ms, kept = idea.fetchone()
    assert (status, gate, tested_ms) == ("proposed", 2, None) and "periods" in kept
    # every use of the unseen years is counted
    use = conn.execute("SELECT request_id, rule_key FROM unseen_uses").fetchall()
    assert [tuple(x) for x in use] == [(rid, rules.key(rules.validate(_rule(4.0), 5.5)))]
    row = _request(conn, rid)
    assert "not accepted" not in row["answer"] and json.loads(row["results_json"])["skill_id"] == 1
    last = conn.execute("SELECT text FROM agent_activity ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert "Kept as tested skill #1" in last


def test_a_skill_the_numbers_do_not_support_is_not_saved_and_the_answer_says_so():
    # the model offers a skill for a rule that was not positive in all periods
    r, fake, conn, _lab, rid = _desk()
    fake.script(
        "standard",
        [
            ToolCall("a", "test_rule", {"rule_json": BAD}),
            _answer(**{**SKILL, "skill_rule_json": BAD}),
        ],
    )
    assert r.run_request(rid) == "done"
    assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0
    answer = _request(conn, rid)["answer"]
    assert answer.endswith(
        "The skill it offered was not accepted: its rule was not positive in all three periods."
    )
    # positive in all periods, but it lost on the unseen years
    r, fake, conn, _lab, rid = _desk(lab=FakeLab(unseen_mean_r=-0.03))
    fake.script(
        "standard",
        [
            ToolCall("a", "test_rule", {"rule_json": GOOD}),
            ToolCall("b", "confirm_on_unseen", {"rule_json": GOOD}),
            _answer(**SKILL),
        ],
    )
    assert r.run_request(rid) == "done"
    u = _results(fake)["b"]
    assert not u["holds"] and u["why"] == "it lost on the years it had never seen"
    assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0
    assert "did not hold on the unseen years" in _request(conn, rid)["answer"]
    assert conn.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0] == 1  # still a use
    # too few trades on the unseen years is not a confirmation either
    r, fake, conn, _lab, rid = _desk(lab=FakeLab(unseen_n=60))
    r._reset(rid, QUESTION)
    r.test_rule({"rule_json": GOOD})
    u = r.confirm_on_unseen({"rule_json": GOOD})
    assert not u["holds"] and u["why"] == "only 60 trades on the unseen years; needs 100"
    # a skill for a rule that was never tested, with no rule, or with a broken one
    for offered, why in (
        ({**SKILL, "skill_rule_json": json.dumps(_rule(2.0))}, "not one that was tested"),
        ({**SKILL, "skill_rule_json": None}, "came without its rule"),
        ({**SKILL, "skill_rule_json": "{not json"}, "its rule is not valid"),
        ({**SKILL}, "was not confirmed on the unseen years"),
    ):
        r, fake, conn, _lab, rid = _desk()
        fake.script(
            "standard", [ToolCall("a", "test_rule", {"rule_json": GOOD}), _answer(**offered)]
        )
        assert r.run_request(rid) == "done"
        assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0
        assert why in _request(conn, rid)["answer"]


def test_the_fifth_test_and_a_second_confirmation_are_refused():
    r, _fake, conn, lab, rid = _desk()
    r._reset(rid, QUESTION)
    for stop in (2.0, 2.5, 3.0, 4.0):
        assert r.test_rule({"rule_json": json.dumps(_rule(stop))})["status"] == "tested"
    fifth = r.test_rule({"rule_json": json.dumps(_rule(5.0))})
    assert fifth["status"] == "refused" and "all 4 tests" in fifth["error"]
    assert len(lab.evaluated) == 4
    assert conn.execute("SELECT COUNT(*) FROM research_ideas").fetchone()[0] == 4
    # a rule already tested for this question is answered again without a new run
    again = r.test_rule({"rule_json": GOOD})
    assert again["positive_in_all_periods"] and "already tested" in again["note"]
    assert len(lab.evaluated) == 4
    assert r.confirm_on_unseen({"rule_json": GOOD})["holds"]
    second = r.confirm_on_unseen({"rule_json": GOOD})
    assert second["status"] == "refused" and "already used once" in second["error"]
    assert len(lab.unseen_runs) == 1
    assert conn.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0] == 1
    # a new question starts with a clean count
    r._reset(rid, QUESTION)
    assert r.test_rule({"rule_json": json.dumps(_rule(5.0))})["status"] == "tested"


def test_confirmation_is_only_for_a_rule_tested_here_and_positive_in_all_periods():
    r, _fake, conn, lab, rid = _desk()
    r._reset(rid, QUESTION)
    not_tested = r.confirm_on_unseen({"rule_json": GOOD})
    assert not_tested["status"] == "refused" and "not tested" in not_tested["error"]
    r.test_rule({"rule_json": BAD})
    not_positive = r.confirm_on_unseen({"rule_json": BAD})
    assert not_positive["status"] == "refused" and "not positive" in not_positive["error"]
    assert r.confirm_on_unseen({"rule_json": "[1, 2"})["status"] == "invalid"
    assert not lab.unseen_runs
    assert conn.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0] == 0
    # a refusal spends nothing: the one confirmation is still there
    r.test_rule({"rule_json": GOOD})
    assert r.confirm_on_unseen({"rule_json": GOOD})["holds"]


def test_a_rule_that_is_not_valid_comes_back_with_the_reason_and_is_not_counted():
    r, _fake, conn, lab, rid = _desk()
    r._reset(rid, QUESTION)
    broken = r.test_rule({"rule_json": "{not json"})
    assert broken["status"] == "invalid" and "not valid JSON" in broken["error"]
    wide = r.test_rule({"rule_json": json.dumps(_rule(9.0))})
    assert wide["status"] == "invalid" and "above the owner's limit of 5.5" in wide["error"]
    unknown = r.test_rule({"rule_json": json.dumps({**_rule(), "entry": {"type": "magic"}})})
    assert unknown["status"] == "invalid" and "entry.type must be one of" in unknown["error"]
    assert not lab.evaluated
    assert conn.execute("SELECT COUNT(*) FROM research_ideas").fetchone()[0] == 0
    for stop in (2.0, 2.5, 3.0, 4.0):  # all four tests are still there
        assert r.test_rule({"rule_json": json.dumps(_rule(stop))})["status"] == "tested"
    # a test that crashes is reported, recorded as an error and does not end the run
    r._reset(rid, QUESTION)
    lab.evaluate = lambda spec, stop_after=5: 1 / 0
    crashed = r.test_rule({"rule_json": json.dumps(_rule(5.0))})
    assert crashed["status"] == "error" and "ZeroDivisionError" in crashed["why"]
    assert not crashed["positive_in_all_periods"]
    status = conn.execute("SELECT status FROM research_ideas ORDER BY id DESC LIMIT 1").fetchone()
    assert status[0] == "error"


def test_a_rule_the_lab_tested_before_is_answered_from_the_notebook():
    r, _fake, conn, lab, rid = _desk()
    canon = rules.validate(_rule(4.0), 5.5)
    idea, _ = lab_mod.propose(conn, canon, source="agent", now_ms=NOW - 1000, stop_atr_max=5.5)
    lab_mod.record(conn, idea, FakeLab().evaluate(canon, stop_after=2), NOW - 500)
    untested, _ = lab_mod.propose(
        conn, _rule(3.0), source="optimiser", now_ms=NOW - 1000, stop_atr_max=5.5
    )
    r._reset(rid, QUESTION)
    old = r.test_rule({"rule_json": GOOD})
    assert old["positive_in_all_periods"] and "tested before" in old["note"]
    assert not lab.evaluated and old["tests_left"] == 3
    # one that was written down but never tested is run now, on its old row
    r.test_rule({"rule_json": BAD})
    assert len(lab.evaluated) == 1
    row = conn.execute(
        "SELECT status, tested_ms FROM research_ideas WHERE id=?", (untested,)
    ).fetchone()
    assert tuple(row) == ("failed", NOW)
    assert conn.execute("SELECT COUNT(*) FROM research_ideas").fetchone()[0] == 2


def test_without_the_older_history_nothing_is_confirmed_and_no_skill_is_kept():
    r, fake, conn, lab, rid = _desk(unseen=False)
    fake.script(
        "standard",
        [
            ToolCall("a", "test_rule", {"rule_json": GOOD}),
            ToolCall("b", "confirm_on_unseen", {"rule_json": GOOD}),
            _answer(**SKILL),
        ],
    )
    assert r.run_request(rid) == "done"
    assert "NOT available on this machine" in fake.requests[0].messages[0]["content"]
    refused = _results(fake)["b"]
    assert refused["status"] == "refused" and "not available on this machine" in refused["error"]
    assert not lab.unseen_runs
    assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0] == 0
    assert "was not confirmed on the unseen years" in _request(conn, rid)["answer"]
    # a frame with nothing before 2024 in it is no unseen history either
    late = pd.DataFrame({"time": [rs.UNSEEN_BEFORE_S + 60 * i for i in range(900)]})
    cfg = parse_config({})
    assert Researcher(cfg, conn, None, LLMStore(conn), lambda: NOW, lab, late).unseen is None
    assert rs.load_unseen("no/such/file.sqlite", cfg) is None


def test_a_run_that_fails_marks_the_request_failed():
    r, fake, conn, _lab, rid = _desk()
    fake.script("standard", [ProviderError("x")])
    assert r.run_request(rid) == "failed: error" and r.last_status == "error"
    row = _request(conn, rid)
    assert row["status"] == "failed" and row["finished_ms"] == NOW
    assert (
        row["answer"] == "The Researcher did not write its answer (error) and had tested nothing."
    )
    kept = json.loads(row["results_json"])
    assert kept["tests"] == [] and "provider error" in kept["failure"]
    assert r.next_request() is None  # a failed request is not tried again
    last = conn.execute("SELECT text FROM agent_activity ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert last.startswith("The Researcher did not write its answer (error)")
    # no circuit breaker: three failures in a row do not lock the next question out
    for _ in range(3):
        rid = conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
            (NOW, "head_trader", QUESTION),
        ).lastrowid
        fake.script("standard", [ProviderError("x")])
        assert r.run_request(rid) == "failed: error"
    rid = conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (NOW, "head_trader", QUESTION),
    ).lastrowid
    fake.script("standard", [_answer()])
    assert r.run_request(rid) == "done"
    assert not hasattr(r, "breaker")
    # the floor log can be missing: the run still finishes
    r, fake, conn, _lab, rid = _desk()
    conn.execute("DROP TABLE agent_activity")
    fake.script("standard", [_answer()])
    assert r.run_request(rid) == "done"
    assert r.run_request(999) == "not found"


def test_the_queue_starts_a_run_when_something_waits_and_unjams_a_stuck_one():
    conn = connect(None)
    migrate(conn)

    def ask(status="queued", started=None):
        return conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question, status, started_ms) "
            "VALUES (?,?,?,?,?)",
            (NOW, "head_trader", QUESTION, status, started),
        ).lastrowid

    assert not queue_step(conn, NOW)  # nothing asked
    first = ask()
    assert queue_step(conn, NOW)
    conn.execute(
        "UPDATE research_requests SET status='running', started_ms=? WHERE id=?", (NOW, first)
    )
    ask()
    assert not queue_step(conn, NOW + 60 * 60_000)  # one is being worked on: wait
    assert queue_step(conn, NOW + 121 * 60_000)  # over two hours: it is given up
    row = _request(conn, first)
    assert row["status"] == "failed" and row["answer"] == "The Researcher did not finish in time."
    assert row["finished_ms"] == NOW + 121 * 60_000
    # nothing could start the one that waits: after three hours it is failed too, not retried
    assert not queue_step(conn, NOW + 181 * 60_000)
    statuses = [tuple(x) for x in conn.execute("SELECT status, answer FROM research_requests")]
    assert statuses[1] == ("failed", "The Researcher could not start.")
    conn.execute("DROP TABLE research_requests")
    assert not queue_step(conn, NOW)  # an older database


def test_the_brain_starts_the_researcher_in_its_own_process_once(tmp_path):
    from goldtrader.brain.service import BrainService

    cfg = parse_config(
        {
            "owner": {"mode": "demo"},
            "head_trader": {"enabled": True, "own_research_per_day": 0},
            "strategies": [{"id": "t1", "kind": "trend_atr", "enabled": True}],
        }
    )
    conn = connect(tmp_path / "d.sqlite")
    migrate(conn)
    started: list[list[str]] = []
    now = {"ms": NOW}
    brain = BrainService(
        cfg, Repo(conn), gateway=None, provider=FakeProvider(), clock_ms=lambda: now["ms"],
        config_path="config/demo.yaml", spawn=started.append,
    )  # fmt: skip
    assert "researcher" in [j.name for j in brain.scheduler.jobs]
    # without a real model nothing is started: the question is failed with the reason
    conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (NOW, "head_trader", QUESTION),
    )
    brain._researcher_job()
    assert not started
    row = conn.execute("SELECT status, answer, finished_ms FROM research_requests").fetchone()
    assert tuple(row) == ("failed", "The Researcher needs a model provider.", NOW)
    conn.execute("DELETE FROM research_requests")
    brain.provider_name = "anthropic"  # what the service sets for the real provider
    brain._researcher_job()
    assert not started  # nothing was asked
    conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (NOW, "head_trader", QUESTION),
    )
    brain._researcher_job()
    now["ms"] += 60_000
    brain._researcher_job()  # the process is still loading the history: not a second one
    assert len(started) == 1
    cmd = started[0]
    assert "researcher-run" in cmd and cmd[cmd.index("--provider") + 1] == "anthropic"
    # found 2026-11-30: the brain was restarted while a test ran, its request stayed 'running'
    # with no process and blocked all research. A new brain puts it back in the queue.
    conn.execute("UPDATE research_requests SET status='running', started_ms=?", (now["ms"],))
    again: list[list[str]] = []
    fresh = BrainService(
        cfg, Repo(conn), gateway=None, provider=FakeProvider(), clock_ms=lambda: now["ms"],
        config_path="config/demo.yaml", spawn=again.append,
    )  # fmt: skip
    fresh.provider_name = "anthropic"
    fresh._researcher_job()
    assert len(again) == 1
    assert cmd[cmd.index("--db") + 1].endswith("d.sqlite")
    assert cmd[cmd.index("--config") + 1] == "config/demo.yaml"
    # it was taken: nothing more to start while it runs
    conn.execute("UPDATE research_requests SET status='running', started_ms=?", (now["ms"],))
    now["ms"] += 30 * 60_000
    brain._researcher_job()
    assert len(started) == 1
    # it never finished: after two hours it is marked failed and the next question gets its turn
    conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (now["ms"], "head_trader", "Does fading the London open work on gold?"),
    )
    now["ms"] += 121 * 60_000
    brain._researcher_job()
    assert len(started) == 2
    statuses = [r[0] for r in conn.execute("SELECT status FROM research_requests ORDER BY id")]
    assert statuses == ["failed", "queued"]
    # without the Head trader there is no Researcher job
    off = BrainService(
        cfg, Repo(conn), gateway=None, provider=None, clock_ms=lambda: now["ms"],
        config_path="config/demo.yaml", spawn=started.append,
    )  # fmt: skip
    assert "researcher" not in [j.name for j in off.scheduler.jobs]


def test_the_command_takes_at_most_two_queued_questions_and_exits(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from goldtrader.cli import app
    from goldtrader.research import runner

    db = tmp_path / "d.sqlite"
    base = ["researcher-run", "--db", str(db), "--history", str(tmp_path / "h.sqlite")]
    base += ["--unseen", str(tmp_path / "none.sqlite")]
    out = CliRunner().invoke(app, [*base, "--provider", "openai"])
    assert out.exit_code == 2
    out = CliRunner().invoke(app, [*base, "--provider", "fake"])
    assert out.exit_code == 0 and "nothing is queued" in out.output  # no history was loaded
    conn = connect(db)
    for i in range(3):
        conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
            (NOW + i, "head_trader", f"{QUESTION} ({i})"),
        )
    monkeypatch.setattr(runner, "sync_bars", lambda hist, live: 7)
    monkeypatch.setattr(runner, "build_lab", lambda h, d, c: FakeLab())
    out = CliRunner().invoke(app, [*base, "--provider", "fake"])
    assert out.exit_code == 0, out.output
    assert "7 new bars" in out.output and "no older history" in out.output
    # the fake provider has nothing to say, so each run fails; what matters is the queue
    assert "request 1: failed: error" in out.output and "request 2: failed: error" in out.output
    statuses = [r[0] for r in conn.execute("SELECT status FROM research_requests ORDER BY id")]
    assert statuses == ["failed", "failed", "queued"]
    # the history cannot be built: nothing stays queued for the brain to start again and again
    monkeypatch.setattr(runner, "build_lab", lambda h, d, c: 1 / 0)
    out = CliRunner().invoke(app, [*base, "--provider", "fake"])
    assert out.exit_code == 0, out.output
    row = conn.execute("SELECT status, answer FROM research_requests WHERE id=3").fetchone()
    assert row[0] == "failed" and row[1].startswith("The Researcher could not start (ZeroDiv")
    conn.close()


def _queue(conn, **over):
    """`run_queue` with stand-ins for everything that takes long or reaches outside."""
    said: list[str] = []
    fake = FakeProvider()
    kw = {
        "build_lab": lambda: FakeLab(conn),
        "build_provider": lambda: fake,
        "build_unseen": lambda: None,
        "clock_ms": lambda: NOW,
        "log_line": said.append,
        **over,
    }
    cfg = parse_config({"owner": {"mode": "demo"}})
    return rs.run_queue(cfg, conn, LLMStore(conn), **kw), said, fake


def _ask(conn, n=1, at=NOW):
    for i in range(n):
        conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
            (at + i, "head_trader", f"{QUESTION} ({i})"),
        )


def _spend(conn, usd, agent="researcher", at=NOW):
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
        stop_reason="end_turn",
        payload_hash="p",
        created_ms=at,
    )


def test_nothing_stays_queued_when_the_process_cannot_start():
    for broken in ("build_lab", "build_provider"):
        conn = connect(None)
        migrate(conn)
        _ask(conn, 3)
        out, said, _fake = _queue(conn, **{broken: lambda: [][1]})
        assert out == ["failed: could not start"] * 3
        rows = [tuple(x) for x in conn.execute("SELECT status, answer FROM research_requests")]
        assert {s for s, _ in rows} == {"failed"}
        assert rows[0][1] == "The Researcher could not start (IndexError: list index out of range)."
        assert "3 request(s) failed" in said[-1]
    # the older history failing to load is not fatal: rules are tested, none is confirmed
    conn = connect(None)
    migrate(conn)
    _ask(conn)
    out, said, _fake = _queue(conn, build_unseen=lambda: 1 / 0)
    assert out == ["failed: error"]  # the stand-in provider had nothing scripted
    assert any("older history could not be read (ZeroDivisionError" in m for m in said)
    # nothing queued: nothing is built at all
    out, said, _fake = _queue(conn, build_lab=lambda: 1 / 0)
    assert out == [] and said == ["nothing is queued"]


def test_its_own_daily_cap_and_the_shared_budget_stop_it_before_the_lab_is_built():
    conn = connect(None)
    migrate(conn)
    _ask(conn, 2)
    _spend(conn, 0.6)
    _spend(conn, 0.4)
    _spend(conn, 0.9, at=NOW - 2 * 86_400_000)  # the day before yesterday does not count
    assert rs.spent_today(conn, NOW) == 1.0 == rs.DAILY_USD
    built = []
    out, said, _fake = _queue(conn, build_lab=lambda: built.append(1))
    assert out == ["failed: budget"] * 2 and not built
    rows = [tuple(x) for x in conn.execute("SELECT status, answer FROM research_requests")]
    assert rows == [("failed", "The Researcher has used its budget for today.")] * 2
    # the desk's shared budget, spent by others
    conn = connect(None)
    migrate(conn)
    _ask(conn)
    _spend(conn, 50.0, agent="head_trader")
    out, _said, _fake = _queue(conn, build_lab=lambda: built.append(1))
    assert out == ["failed: budget"] and not built
    assert "budget is used up" in conn.execute("SELECT answer FROM research_requests").fetchone()[0]
    # the cap is also checked at each request: the first run of a process may have used it up
    r, fake, conn, lab, rid = _desk()
    _spend(conn, 1.2)
    assert r.run_request(rid) == "failed: budget" and r.last_status == "budget"
    row = _request(conn, rid)
    assert (row["status"], row["answer"]) == (
        "failed",
        "The Researcher has used its budget for today.",
    )
    assert not fake.requests and not lab.evaluated


def test_a_rule_the_lab_rejected_at_a_later_gate_is_never_confirmed_or_kept():
    r, fake, conn, lab, rid = _desk()
    canon = rules.validate(_rule(4.0), 5.5)
    idea, _ = lab_mod.propose(conn, canon, source="agent", now_ms=NOW - 1000, stop_atr_max=5.5)
    passed = FakeLab().evaluate(canon, stop_after=2)
    rejected = {**passed, "gate": 2, "status": "failed", "failed_at": "robust"}
    lab_mod.record(conn, idea, {**rejected, "why": "loses with stop x1.2"}, NOW - 500)
    fake.script(
        "standard",
        [
            ToolCall("a", "test_rule", {"rule_json": GOOD}),
            ToolCall("b", "confirm_on_unseen", {"rule_json": GOOD}),
            _answer(**SKILL),
        ],
    )
    assert r.run_request(rid) == "done"
    res = _results(fake)
    t = res["a"]
    assert not t["positive_in_all_periods"] and t["rejected_by_lab"] and t["failed_at"] == "robust"
    assert t["why"] == (
        "this rule passed the three periods but the lab later rejected it: loses with stop x1.2"
    )
    assert res["b"]["status"] == "refused" and "lab already rejected" in res["b"]["error"]
    assert not lab.evaluated and not lab.unseen_runs
    assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0] == 0
    assert (
        "the lab had already rejected its rule at the robust gate" in _request(conn, rid)["answer"]
    )
    # the same for the luck and the blind gate
    for gate in ("luck", "blind"):
        assert not Researcher._summary(canon, {**rejected, "gate": 4, "failed_at": gate})[
            "positive_in_all_periods"
        ]
    # the notebook row keeps the lab's verdict
    row = conn.execute(
        "SELECT status, failed_at FROM research_ideas WHERE id=?", (idea,)
    ).fetchone()
    assert tuple(row) == ("failed", "robust")


def test_a_notebook_result_from_another_stretch_of_history_is_run_again():
    r, _fake, conn, lab, rid = _desk()
    canon = rules.validate(_rule(4.0), 5.5)
    idea, _ = lab_mod.propose(conn, canon, source="agent", now_ms=NOW - 1000, stop_atr_max=5.5)
    old = {**FakeLab().evaluate(canon, stop_after=2), "window": [500 * 86400, 820 * 86400]}
    lab_mod.record(conn, idea, {**old, "status": "failed", "failed_at": "luck", "why": "x"}, NOW)
    conn.execute("UPDATE research_ideas SET lesson='spoke of the old numbers' WHERE id=?", (idea,))
    r._reset(rid, QUESTION)
    again = r.test_rule({"rule_json": GOOD})
    assert len(lab.evaluated) == 1 and "note" not in again
    assert again["positive_in_all_periods"] and again["days"] == 820
    row = conn.execute(
        "SELECT status, gate, failed_at, tested_ms, lesson, results_json FROM research_ideas"
    ).fetchone()
    assert tuple(row)[:5] == ("proposed", 2, None, None, None)  # open again for the full gates
    assert json.loads(row[5])["window"] == [0, 820 * 86400]
    # and that open row is what a later question is answered from, without a new run
    r._reset(rid, QUESTION)
    served = r.test_rule({"rule_json": GOOD})
    assert len(lab.evaluated) == 1 and "tested before" in served["note"]
    assert served["positive_in_all_periods"]
    # a rule that is on paper is tested but its notebook row is left alone
    conn.execute(
        "UPDATE research_ideas SET paper_bundle='lab_x', results_json=? WHERE id=?",
        (json.dumps(old), idea),
    )
    r._reset(rid, QUESTION)
    r.test_rule({"rule_json": GOOD})
    assert len(lab.evaluated) == 2
    kept = conn.execute("SELECT results_json FROM research_ideas").fetchone()[0]
    assert json.loads(kept)["window"] == [500 * 86400, 820 * 86400]

    # a lab stand-in without cuts cannot compare windows: the record is used
    class NoCuts(FakeLab):
        cuts = None

    r, _fake, conn2, lab2, rid2 = _desk(lab=NoCuts())
    idea, _ = lab_mod.propose(conn2, canon, source="agent", now_ms=NOW, stop_atr_max=5.5)
    lab_mod.record(conn2, idea, old, NOW)
    r._reset(rid2, QUESTION)
    assert "tested before" in r.test_rule({"rule_json": GOOD})["note"] and not lab2.evaluated


def test_the_same_rule_is_not_kept_as_a_skill_twice():
    r, fake, conn, _lab, rid = _desk()
    turns = [
        ToolCall("a", "test_rule", {"rule_json": GOOD}),
        ToolCall("b", "confirm_on_unseen", {"rule_json": GOOD}),
        _answer(**SKILL),
    ]
    fake.script("standard", turns)
    assert r.run_request(rid) == "done: skill #1 saved"
    second = conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (NOW, "head_trader", QUESTION),
    ).lastrowid
    fake.script("standard", turns)
    assert r.run_request(second) == "done"
    assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 1
    row = _request(conn, second)
    assert row["answer"].endswith("This rule is already kept as tested skill #1.")
    assert json.loads(row["results_json"])["same_as_skill"] == 1
    # the second confirmation is told how often the unseen years were used before it
    assert _results(fake)["b"]["unseen_uses_before"] == 1
    # once the first is retired the rule can be kept again
    conn.execute("UPDATE skills SET status='retired'")
    third = conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (NOW, "head_trader", QUESTION),
    ).lastrowid
    fake.script("standard", turns)
    assert r.run_request(third) == "done: skill #2 saved"
    ev = json.loads(conn.execute("SELECT evidence_json FROM skills WHERE id=2").fetchone()[0])
    assert ev["unseen_uses_before"] == 2


def test_a_model_filter_is_refused_and_not_offered():
    r, _fake, conn, lab, rid = _desk()
    r._reset(rid, QUESTION)
    with_score = {**_rule(), "filters": [{"type": "model", "min_score": 0.5}]}
    out = r.test_rule({"rule_json": json.dumps(with_score)})
    assert out["status"] == "invalid" and "trained score cannot be used" in out["error"]
    assert r.confirm_on_unseen({"rule_json": json.dumps(with_score)})["status"] == "invalid"
    assert not lab.evaluated
    assert conn.execute("SELECT COUNT(*) FROM research_ideas").fetchone()[0] == 0
    language = r.get_rule_language({})["blocks_and_ranges"]
    assert "model" not in language["filters"] and "hours" in language["filters"]
    assert "model" in rules.grammar()["filters"]  # the lab's own language is untouched


def test_a_thread_left_over_from_an_abandoned_run_records_nothing():
    """After a timeout the runtime abandons the tool's thread, which goes on working. When it
    returns, the Researcher may be on another question: its result must go nowhere."""
    r, _fake, conn, lab, rid = _desk()
    r._reset(rid, QUESTION)
    lab.hook = lambda: r._reset(rid + 1, "the next question")  # the run moved on meanwhile
    late = r.test_rule({"rule_json": GOOD})
    assert late["status"] == "refused" and "closed" in late["error"]
    assert r._tests == {} and r._specs == {}
    row = conn.execute(
        "SELECT status, gate, tested_ms, results_json FROM research_ideas"
    ).fetchone()
    assert tuple(row) == ("proposed", 0, None, None)  # written down, never recorded as tested
    # the same for a confirmation that comes back late
    lab.hook = None
    r._reset(rid, QUESTION)
    r.test_rule({"rule_json": GOOD})
    lab.hook = lambda: r._reset(rid + 1, "the next question")
    late = r.confirm_on_unseen({"rule_json": GOOD})
    assert late["status"] == "refused" and "closed" in late["error"]
    assert r._confirmed == {} and not r._confirm_used and r._tests == {}
    assert conn.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0] == 0
    # a finished request is closed too
    r, fake, conn, lab, rid = _desk()
    fake.script("standard", [_answer()])
    assert r.run_request(rid) == "done" and r._request_id is None


def test_after_a_timeout_the_process_takes_no_second_question(monkeypatch):
    import dataclasses
    import time

    conn = connect(None)
    migrate(conn)
    _ask(conn, 2)

    class Slow(FakeLab):
        def evaluate(self, spec, stop_after=5):
            time.sleep(0.8)
            return super().evaluate(spec, stop_after=stop_after)

    fake = FakeProvider()
    fake.script("standard", [ToolCall("a", "test_rule", {"rule_json": GOOD})])
    real = rs.Researcher.__init__

    def quick(self, *a, **k):  # the same agent with a deadline short enough for a test
        real(self, *a, **k)
        self.spec = dataclasses.replace(self.spec, timeout_s=0.3)

    monkeypatch.setattr(rs.Researcher, "__init__", quick)
    out, said, _ = _queue(conn, build_lab=lambda: Slow(), build_provider=lambda: fake)
    assert out == ["failed: timeout"] and "stopping after a timeout" in said[-1]
    time.sleep(1.0)  # the abandoned test comes back: it must not touch anything
    rows = [tuple(x) for x in conn.execute("SELECT status, answer FROM research_requests")]
    assert [s for s, _ in rows] == ["failed", "queued"]
    assert rows[0][1] == (
        "The Researcher ran out of time before writing its answer and had tested nothing."
    )
    idea = conn.execute("SELECT status, tested_ms, results_json FROM research_ideas").fetchone()
    assert tuple(idea) == ("proposed", None, None)


def test_holds_needs_the_day_resampled_average_above_zero():
    # one great day carries 100 of the trades; a hundred other days each lose a little
    rs_ = [1.0] * 100 + [-0.5] * 100
    days = [18_700] * 100 + [18_701 + i for i in range(100)]
    r, _fake, conn, _lab, rid = _desk(lab=FakeLab(unseen=(rs_, days)))
    r._reset(rid, QUESTION)
    r.test_rule({"rule_json": GOOD})
    u = r.confirm_on_unseen({"rule_json": GOOD})
    assert u["n"] == 200 and u["mean_r"] == 0.25 and u["net_usd"] > 0
    assert u["by_day_lower_r"] <= 0 and not u["holds"]
    assert "resampling whole trading days" in u["why"]
    out = rs.ResearchAnswer(**_answer(**SKILL))
    assert r._decide_skill(out) == (None, "its rule did not hold on the unseen years")


def test_the_unseen_years_are_not_used_when_the_lab_itself_has_seen_them():
    conn = connect(None)
    migrate(conn)
    cfg = parse_config({})

    class Early(FakeLab):
        full = pd.DataFrame({"time": [rs.UNSEEN_BEFORE_S - 86400, rs.UNSEEN_BEFORE_S + 60]})

    class Late(FakeLab):
        full = pd.DataFrame({"time": [rs.UNSEEN_BEFORE_S + 60, rs.UNSEEN_BEFORE_S + 120]})

    frame = _unseen_frame()
    assert Researcher(cfg, conn, None, LLMStore(conn), lambda: NOW, Early(), frame).unseen is None
    assert (
        len(Researcher(cfg, conn, None, LLMStore(conn), lambda: NOW, Late(), frame).unseen) == 600
    )


def test_a_run_that_ends_without_an_answer_is_still_told_from_its_results():
    """From a real dry run: four tests and a confirmation, then no turns left for the answer."""
    import dataclasses

    r, fake, conn, lab, rid = _desk(lab=FakeLab(unseen_mean_r=-0.09, unseen_n=1891))
    r.spec = dataclasses.replace(r.spec, max_turns=3)
    fake.script(
        "standard",
        [
            [
                ToolCall("a", "test_rule", {"rule_json": GOOD}),
                ToolCall("b", "test_rule", {"rule_json": BAD}),
            ],
            ToolCall("c", "confirm_on_unseen", {"rule_json": GOOD}),
            ToolCall("d", "get_rule_language", {}),
        ],
    )
    outcome = r.run_request(rid)
    assert outcome == "done: no answer from the model (error); written from the results"
    row = _request(conn, rid)
    what = rules.describe(rules.validate(_rule(4.0), 5.5)).rstrip(".")
    assert row["status"] == "done" and row["answer"] == (
        "The Researcher ran out of turns before writing its answer. What it found: 2 rules "
        f"tested; 1 was positive in all three periods ({what}): +0.12 R on 900 trades; on the "
        "unseen years 2021 to 2023 it lost (-0.09 R on 1,891 trades), so it does not hold. "
        "No skill was kept: the run did not finish."
    )
    kept = json.loads(row["results_json"])
    assert kept["answered_by"] == "code" and "max_turns" in kept["failure"]
    assert len(kept["tests"]) == 2 and kept["unseen"]["n"] == 1891
    assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0
    # it held on the unseen years, but the run did not finish: still no skill
    r, fake, conn, lab, rid = _desk()
    fake.script(
        "standard",
        [
            ToolCall("a", "test_rule", {"rule_json": GOOD}),
            ToolCall("b", "confirm_on_unseen", {"rule_json": GOOD}),
            ProviderError("x"),
        ],
    )
    assert r.run_request(rid).startswith("done: no answer from the model (error)")
    answer = _request(conn, rid)["answer"]
    assert answer.startswith(
        "The Researcher did not write its answer (error). What it found: 1 rule"
    )
    assert "it held (+0.05 R on 640 trades). No skill was kept" in answer
    assert conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] == 0
    # nothing was positive: the best one is named with why it failed
    r, fake, conn, lab, rid = _desk()
    fake.script("standard", [ToolCall("a", "test_rule", {"rule_json": BAD}), ProviderError("x")])
    r.run_request(rid)
    answer = _request(conn, rid)["answer"]
    assert "none was positive in all three periods. The best was: Enter after" in answer
    assert answer.endswith("+0.01 R on 900 trades (not positive in period B).")
    assert r.spec.max_turns == 24 and r.spec.system_prompt.version == 3
    assert "several test_rule calls in one turn" in r.spec.system_prompt.text


def test_a_database_error_while_saving_never_leaves_the_request_running():
    r, fake, conn, _lab, rid = _desk()
    conn.execute("DROP TABLE skills")
    fake.script(
        "standard",
        [
            ToolCall("a", "test_rule", {"rule_json": GOOD}),
            ToolCall("b", "confirm_on_unseen", {"rule_json": GOOD}),
            _answer(**SKILL),
        ],
    )
    assert r.run_request(rid) == "failed: error"
    row = _request(conn, rid)
    assert (
        row["status"] == "failed" and "could not finish (error: OperationalError)" in row["answer"]
    )


def test_asking_for_the_rule_language_again_is_told_to_answer_now():
    """Found in two real runs: the model looped on this tool instead of writing its answer."""
    from goldtrader.brain import researcher as R

    r = object.__new__(R.Researcher)
    r.stop_max = 6.0
    first = r.get_rule_language({})
    assert "blocks_and_ranges" in first and "model" not in first["blocks_and_ranges"]["filters"]
    again = r.get_rule_language({})
    assert again["status"] == "closed" and "Reply now with the ResearchAnswer JSON" in again["note"]
    r._reset(None, "")  # a new question may read it once more
    assert "blocks_and_ranges" in r.get_rule_language({})


def test_guidance_from_the_floor_meeting_is_shown_to_the_researcher():
    r, fake, conn, _lab, rid = _desk()
    fake.script("standard", [_answer()])
    assert r.run_request(rid) == "done"
    assert "Guidance from the Head trader" not in fake.requests[0].messages[0]["content"]
    conn.execute(
        "INSERT INTO agent_guidance(created_ms, agent, text, active) VALUES (?, 'researcher', ?, ?)",
        (NOW, "An old instruction.", 0),
    )
    conn.execute(
        "INSERT INTO agent_guidance(created_ms, agent, text) VALUES (?, 'researcher', ?)",
        (NOW, "Stop testing once one rule has clearly failed."),
    )
    rid = conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (NOW, "head_trader", QUESTION),
    ).lastrowid
    fake.script("standard", [_answer()])
    assert r.run_request(rid) == "done"
    told = fake.requests[-1].messages[0]["content"]
    assert (
        "Guidance from the Head trader (last floor meeting): Stop testing once one rule has "
        "clearly failed.\n\n"
    ) in told and "An old instruction" not in told
    # an older database without the table: the question is still answered
    conn.execute("DROP TABLE agent_guidance")
    rid = conn.execute(
        "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
        (NOW, "head_trader", QUESTION),
    ).lastrowid
    fake.script("standard", [_answer()])
    assert r.run_request(rid) == "done"


def test_when_nobody_asks_it_tests_an_idea_of_its_own_within_its_daily_share():
    from goldtrader.brain.floor import queue_question
    from goldtrader.brain.researcher import OWN_QUESTION, own_idea_step

    r, fake, conn, _lab, _rid = _desk(ask=False)
    assert not own_idea_step(conn, NOW, 0)  # switched off
    assert own_idea_step(conn, NOW, 2)
    row = dict(conn.execute("SELECT * FROM research_requests").fetchone())
    assert (row["asked_by"], row["question"], row["status"]) == (
        "researcher",
        OWN_QUESTION,
        "queued",
    )
    assert not own_idea_step(conn, NOW + 60_000, 2)  # one is waiting

    fake.script(
        "standard",
        [
            ToolCall("a", "get_rule_language", {}),
            ToolCall("b", "test_rule", {"rule_json": BAD}),
            _answer(answer="No. 900 trades, but it lost in period B.", idea="Fade the Asian range"),
        ],
    )
    assert r.run_request(row["id"]) == "done"
    told = fake.requests[0].messages[0]["content"]
    assert "test ONE idea of your own" in told and "Already tested" in told
    assert _request(conn, row["id"])["question"] == "Own idea: Fade the Asian range"
    said = [x[0] for x in conn.execute("SELECT text FROM agent_activity ORDER BY id")]
    assert said[0] == "Nobody asked: the Researcher is testing an idea of its own"
    assert said[-1].startswith("Researcher tested its own idea (Fade the Asian range): No.")

    from goldtrader.llm.budget import day_start_ms

    day = day_start_ms(NOW) + 86_400_000  # the next UTC day
    assert own_idea_step(conn, day + 7 * 3_600_000, 2)
    conn.execute("UPDATE research_requests SET status='done'")
    assert not own_idea_step(conn, day + 12 * 3_600_000, 2)  # six hours apart
    assert own_idea_step(conn, day + 14 * 3_600_000, 2)
    conn.execute("UPDATE research_requests SET status='done'")
    assert not own_idea_step(conn, day + 21 * 3_600_000, 2)  # two a day
    # its own ideas do not use up the three questions others may ask in a day
    for _ in range(2):
        asked = queue_question(conn, day + 21 * 3_600_000, "head_trader", QUESTION)
        assert asked["status"] == "asked"
