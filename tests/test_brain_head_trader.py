"""The Head trader (D-098): an agent that looks with tools and decides for itself."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from goldtrader.brain.head_trader import AGENT, BUNDLE, HeadDecision, HeadTrader
from goldtrader.config.loader import parse_config
from goldtrader.data.resample import frame_to_bars
from goldtrader.data.synthetic import generate_bars
from goldtrader.db import Repo, connect, migrate
from goldtrader.llm.fake import FakeProvider
from goldtrader.llm.provider import ToolCall
from goldtrader.llm.store import LLMStore
from tests.test_bots_helpers import NOW, features, state
from tests.test_brain_cycle import FakeGateway

WAIT = {
    "action": "wait",
    "side": None,
    "stop_price": None,
    "target_price": None,
    "new_stop_price": None,
    "confidence": 0.5,
    "thesis": "Nothing worth the spread: price sits in the middle of its range.",
    "invalidation": "A clean break of the range.",
    "next_check_minutes": 45,
}
LONG = {**WAIT, "action": "enter", "side": "long", "stop_price": 3998.2, "target_price": 4004.2}
POSITION = {
    "ticket": 77,
    "side": "long",
    "volume": 0.01,
    "price_open": 3990.0,
    "sl": 3988.0,
    "tp": 4010.0,
    "profit": 10.0,
}


def _cfg(**head):
    return parse_config(
        {
            "owner": {"mode": "demo"},
            "head_trader": {"enabled": True, **head},
            "strategies": [{"id": "t1", "kind": "trend_atr", "enabled": True}],
        }
    )


def _head(gateway=None, cfg=None, provider="fake"):
    conn = connect(None)
    migrate(conn)
    repo = Repo(conn)
    raw = generate_bars(datetime(2025, 10, 27, tzinfo=UTC), 8, seed=3, seconds=60)
    repo.upsert_bars("XAUUSDm", frame_to_bars(raw, 60), "synthetic")
    fake = FakeProvider() if provider == "fake" else None
    clock = {"t": NOW}
    gw = gateway or FakeGateway(state())
    head = HeadTrader(
        cfg or _cfg(),
        repo,
        gw,
        fake,
        LLMStore(conn),
        lambda: clock["t"],
        lambda _st: features(atr=2.0),
        news_fn=lambda: [{"created_ms": NOW, "summary": "Fed speaker", "magnitude": "low"}],
        event_fn=lambda: ("US CPI", 95.0),
    )
    return head, gw, fake, conn, clock


def _tool_results(fake) -> dict:
    out = {}
    for m in fake.requests[-1].messages:
        if isinstance(m["content"], list):
            for b in m["content"]:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    out[b["tool_use_id"]] = b
    return out


def test_it_looks_with_its_tools_then_enters_on_its_own_prices_and_keeps_its_own_memory():
    head, gw, fake, conn, clock = _head()
    fake.script(
        "standard",
        [
            [ToolCall("a", "get_market", {}), ToolCall("b", "get_account", {})],
            [
                ToolCall("c", "get_candles", {"minutes": 15, "count": 10}),
                ToolCall("d", "get_news", {}),
                ToolCall("e", "get_trades", {"count": 5}),
            ],
            [
                ToolCall(
                    "f", "set_alarm", {"kind": "price_above", "value": 4003.0, "reason": "trail"}
                ),
                ToolCall("g", "set_alarm", {"kind": "after_minutes", "value": 90, "reason": "CPI"}),
                ToolCall(
                    "h", "write_note", {"kind": "plan", "text": "Long the range low, out at 4004."}
                ),
            ],
            LONG,
        ],
    )
    assert head.step(state()) == "enter: executed"
    (intent,) = gw.intents
    assert intent.kind == "enter" and intent.bundle_id == BUNDLE and intent.side == "long"
    # the stop and target it named, measured from the price at send time (ask 4000.2)
    assert intent.stop_price == 3998.2 and intent.target_price == 4004.2
    row = conn.execute("SELECT bot, bundle_id, action, gate_status FROM proposals").fetchone()
    assert tuple(row) == (AGENT, BUNDLE, "enter", "sent")
    alarms = [tuple(r) for r in conn.execute("SELECT kind, value FROM agent_alarms ORDER BY id")]
    assert alarms == [("price_above", 4003.0), ("time", NOW + 90 * 60_000)]
    assert conn.execute("SELECT kind FROM agent_notes").fetchone()[0] == "plan"
    # every step is said aloud for the Trading floor page (D-099)
    said = [tuple(r) for r in conn.execute("SELECT kind, text FROM agent_activity ORDER BY id")]
    assert [k for k, _ in said] == (
        ["wake"] + ["look"] * 5 + ["alarm", "alarm", "note", "decision", "order", "sleep"]
    )
    assert said[0][1] == "Woken: start of your shift"
    assert said[3][1] == "Studying the last 10 15-minute candles"
    assert said[6][1] == "Set an alarm if price goes above 4,003.00: trail"
    assert said[9][1].startswith("Decided to enter long: Nothing worth the spread")
    assert (
        said[10][1] == "Order result: enter: executed" and said[11][1] == "Next look in 45 minutes"
    )
    wake_at = conn.execute("SELECT value FROM agent_activity WHERE kind='sleep'").fetchone()[0]
    assert wake_at == NOW + 45 * 60_000
    # the tools answered with real content
    results = _tool_results(fake)
    assert len(results) == 8 and not any(b["is_error"] for b in results.values())
    assert '"by_timeframe_minutes"' in results["a"]["content"] and '"15"' in results["a"]["content"]
    assert '"stop_distance_usd": [0.6, 3.0]' in results["b"]["content"]
    assert "US CPI" in results["d"]["content"] and '"candles"' in results["c"]["content"]
    # it is told why it was woken, and next time what it did
    assert "start of your shift" in fake.requests[0].messages[0]["content"]
    assert head.next_check_ms == NOW + 45 * 60_000
    clock["t"] += 46 * 60_000
    fake.script("standard", [WAIT])
    assert head.step(state()) == "wait"
    told = fake.requests[-1].messages[0]["content"]
    assert "enter long -> sent (executed)" in told and "[plan] Long the range low" in told
    assert "price_above 4003.00: trail" in told and "the time you asked for has come" in told


def test_it_is_woken_by_its_alarms_a_closed_trade_or_its_own_clock_and_not_more_often():
    head, _gw, fake, conn, clock = _head()
    fake.script("standard", [WAIT])
    assert head.step(state()) == "wait" and fake.pending("standard") == 0
    clock["t"] += 10 * 60_000
    assert head.step(state()) is None  # it asked for 45 minutes
    head.set_alarm({"kind": "price_below", "value": 3995.0, "reason": "range low"})
    assert head.step(state()) is None  # bid 4000: not there yet
    fake.script("standard", [WAIT])
    assert head.step(state(bid=3994.9, ask=3995.1)) == "wait"
    told = fake.requests[-1].messages[0]["content"]
    assert "your alarm fired (price_below 3995.00): range low" in told
    assert conn.execute("SELECT status FROM agent_alarms").fetchone()[0] == "fired"
    # a trade closes one minute later: inside the minimum gap it waits, then it is told
    clock["t"] += 60_000
    conn.execute(
        "INSERT INTO trades(trade_id, position_id, bundle_id, side, volume, entry_ms, exit_ms, "
        "entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, commission, swap, "
        "net_pnl, r_multiple, exit_reason) VALUES "
        "('t1', 5, ?, 'long', 0.01, ?, ?, 4000, 4002, 2.0, 0, 0, 0, 0, 2.0, 1.0, 'target')",
        (BUNDLE, NOW, clock["t"]),
    )
    assert head.step(state()) is None
    clock["t"] += 61_000
    fake.script("standard", [WAIT])
    assert head.step(state()) == "wait"
    told = fake.requests[-1].messages[0]["content"]
    assert "a position was closed since you last looked" in told
    assert '"closed_trades": 1, "won": 1' in told
    # paused or killed: not woken at all; and a daily cap on runs
    clock["t"] += 50 * 60_000
    assert head.step(state(paused=True)) is None and head.step(None) is None
    head2, *_ = _head(cfg=_cfg(max_runs_per_day=1))
    head2.c.execute(
        "INSERT INTO agent_runs(run_id, agent, started_ms, status) VALUES ('r', ?, ?, 'ok')",
        (AGENT, NOW),
    )
    assert head2.step(state()) is None


def test_every_order_still_passes_the_gates_and_it_manages_the_open_position_itself():
    # a stop on the wrong side of the price is refused before anything is sent
    head, gw, fake, conn, clock = _head()
    fake.script("standard", [{**LONG, "stop_price": 4001.0, "target_price": 4004.0}])
    assert head.step(state()).startswith("refused: stop_or_target_on_the_wrong_side")
    assert not gw.intents
    # a stop wider than the owner's limit (1.5 x ATR = 3 USD) is refused by the gate
    clock["t"] += 46 * 60_000
    fake.script("standard", [{**LONG, "stop_price": 3990.2, "target_price": 4020.2}])
    assert head.step(state()).startswith("refused: stop_atr_5.00_outside")
    # one position at a time
    held = state(open_positions=1, positions=[POSITION])
    head, gw, fake, conn, clock = _head(gateway=FakeGateway(held))
    fake.script("standard", [LONG])
    assert head.step(held) == "refused: max_positions" and not gw.intents
    # it moves the stop of the open position, then closes it
    clock["t"] += 46 * 60_000
    fake.script("standard", [{**WAIT, "action": "move_stop", "new_stop_price": 3995.0}])
    assert head.step(held) == "move_stop: executed"
    last = gw.intents[-1]
    assert (last.kind, last.position_id, last.new_stop_price) == ("move_stop", 77, 3995.0)
    clock["t"] += 46 * 60_000
    fake.script("standard", [{**WAIT, "action": "exit"}])
    assert head.step(held) == "exit: executed" and gw.intents[-1].position_id == 77
    # an answer that is not a full decision is sent back for repair, not acted on
    clock["t"] += 46 * 60_000
    fake.script("standard", [{**LONG, "stop_price": None}, WAIT])
    assert head.step(held) == "wait" and len(gw.intents) == 2


def test_it_is_off_without_a_provider_or_on_an_account_that_is_not_demo():
    assert not _head(provider=None)[0].enabled
    other = parse_config({"owner": {"mode": "shadow"}, "head_trader": {"enabled": True}})
    head, _gw, fake, *_ = _head(cfg=other)
    assert not head.enabled and head.step(state()) is None and not fake.requests
    assert not parse_config({}).head_trader.enabled  # off unless the owner turns it on


def test_what_the_review_found_alarms_are_not_lost_and_a_restart_keeps_the_schedule():
    """D-100: an independent review of the first version found these."""
    head, _gw, fake, conn, clock = _head()
    # an alarm that would fire at once, or a copy of one it has, is refused
    head._state = state()  # bid 4000.0
    assert head.set_alarm({"kind": "price_below", "value": 4001.0, "reason": "x"})["status"] == (
        "refused"
    )
    assert head.set_alarm({"kind": "price_above", "value": 3999.0, "reason": "x"})["status"] == (
        "refused"
    )
    assert (
        head.set_alarm({"kind": "price_above", "value": 4005.0, "reason": "top"})["status"] == "set"
    )
    again = head.set_alarm({"kind": "price_above", "value": 4005.0, "reason": "top again"})
    assert again["status"] == "refused" and "already have" in again["error"]
    # the run that an alarm woke fails: the alarm's reason is told at the next run, soon
    from goldtrader.llm.provider import ProviderError

    fake.script("standard", [ProviderError("boom")])
    assert head.step(state(bid=4005.5, ask=4005.7)) == "run error"
    assert head.next_check_ms == NOW + 120_000  # the minimum gap, not half an hour
    clock["t"] += 121_000
    fake.script("standard", [WAIT])
    assert head.step(state()) == "wait"
    assert "your alarm fired (price_above 4005.00): top" in fake.requests[-1].messages[0]["content"]
    # the daily cap is reached while a reason waits: it is kept for the next run
    conn.execute(
        "INSERT INTO agent_alarms(agent, created_ms, kind, value, reason) VALUES (?,?,?,?,?)",
        (AGENT, clock["t"], "price_below", 3990.0, "floor"),
    )
    head.hc = head.hc.model_copy(update={"max_runs_per_day": 0})  # the cap is reached
    clock["t"] += 46 * 60_000
    assert head.step(state(bid=3989.0, ask=3989.2)) is None
    assert head._pending == ["your alarm fired (price_below 3990.00): floor"]
    # a failed write of the floor log never costs a decision
    head.hc = head.hc.model_copy(update={"max_runs_per_day": 60})
    conn.execute("DROP TABLE agent_activity")
    clock["t"] += 31 * 60_000
    fake.script("standard", [WAIT])
    assert head.step(state()) == "wait"
    # after a restart it keeps its schedule instead of running at once
    conn.execute(
        "CREATE TABLE agent_activity (id INTEGER PRIMARY KEY, at_ms INTEGER, agent TEXT, "
        "run_id TEXT, kind TEXT, text TEXT, value REAL)"
    )
    wake = clock["t"] + 90 * 60_000
    conn.execute(
        "INSERT INTO agent_activity(at_ms, agent, kind, text, value) VALUES (?,?,?,?,?)",
        (clock["t"], AGENT, "sleep", "Next look in 90 minutes", wake),
    )
    again_head = HeadTrader(
        _cfg(), Repo(conn), FakeGateway(state()), fake, LLMStore(conn), lambda: clock["t"],
        lambda _st: features(atr=2.0),
    )  # fmt: skip
    assert again_head.next_check_ms == wake and again_head.last_run_ms > 0
    n = len(fake.requests)
    assert again_head.step(state()) is None and len(fake.requests) == n


def test_it_can_ask_the_researcher_and_is_shown_the_answers_and_the_tested_skills():
    """Step 2 of D-098: ideas are tested on history by the Researcher, in its own process."""
    import json

    head, _gw, fake, conn, clock = _head()
    ask = "Does buying a pullback to the 1-hour average in an uptrend work?"
    fake.script("standard", [ToolCall("a", "ask_researcher", {"question": ask}), WAIT])
    assert head.step(state()) == "wait"
    row = conn.execute("SELECT asked_by, question, status, created_ms FROM research_requests")
    assert tuple(row.fetchone()) == (AGENT, ask, "queued", NOW)
    assert '"status": "asked"' in _tool_results(fake)["a"]["content"]
    said = [r[0] for r in conn.execute("SELECT text FROM agent_activity WHERE kind='note'")]
    assert said == [f"Asked the Researcher: {ask}"]
    told = fake.requests[0].messages[0]["content"]
    assert "Researcher's answers:\n- none yet" in told and "Tested skills:\n- none yet" in told
    assert (
        "ask_researcher" in head.spec.system_prompt.text and head.spec.system_prompt.version == 14
    )
    # two waiting is the most; three in a day is the most
    assert head.ask_researcher({"question": "Does a London breakout work?"})["status"] == "asked"
    third = head.ask_researcher({"question": "Does fading a spike work?"})
    assert third["status"] == "refused" and "2 questions are still waiting" in third["error"]
    conn.execute("UPDATE research_requests SET status='done', answer='No: it lost in period B.'")
    assert head.ask_researcher({"question": "Does fading a spike work?"})["status"] == "asked"
    fourth = head.ask_researcher({"question": "Does a pin bar at the low work?"})
    assert fourth["status"] == "refused" and "3 questions were asked" in fourth["error"]
    assert head._describe("ask_researcher", {"question": "x"}, fourth)[1].startswith(
        "Wanted to ask the Researcher but was refused: 3 questions"
    )
    clock["t"] += 25 * 3_600_000  # a day later it may ask again
    conn.execute("UPDATE research_requests SET status='done'")
    assert head.ask_researcher({"question": "Does a pin bar at the low work?"})["status"] == "asked"
    # the answers and the tested skills are in front of it at the next wake
    evidence = {
        "discovery": {"n": 1077, "mean_r": 0.12, "net_usd": 812.4},
        "unseen": {"n": 640, "mean_r": 0.05, "net_usd": 310.0, "holds": True},
    }
    for name in ("Pullback with the 1-hour trend", "An old one"):
        conn.execute(
            "INSERT INTO skills(created_ms, request_id, name, text, spec_json, evidence_json) "
            "VALUES (?, 1, ?, 'Buy the pullback; stop 4 x ATR.', '{}', ?)",
            (NOW, name, json.dumps(evidence)),
        )
    assert head.retire_skill({"id": 2}) == {"status": "retired"}
    assert head.retire_skill({"id": 2}) == {"status": "not_found"}
    fake.script("standard", [WAIT])
    assert head.step(state()) == "wait"
    told = fake.requests[-1].messages[0]["content"]
    assert "- #2 [done] you asked: Does a London breakout work? -> No: it lost in period B." in told
    assert "- #1 [done]" not in told  # the last three only
    assert "- #4 [queued] you asked: Does a pin bar at the low work? -> no answer yet" in told
    assert (
        "- #1 Pullback with the 1-hour trend: Buy the pullback; stop 4 x ATR. (discovery years: "
        "1077 trades, mean +0.12 R, net +812 USD; unseen years: 640 trades, mean +0.05 R, "
        "net +310 USD)"
    ) in told
    assert "An old one" not in told
    # an older database without the Researcher's tables: the Head trader still runs
    conn.execute("DROP TABLE research_requests")
    conn.execute("DROP TABLE skills")
    clock["t"] += 46 * 60_000
    fake.script("standard", [ToolCall("a", "ask_researcher", {"question": ask}), WAIT])
    assert head.step(state()) == "wait"
    assert "not set up on this database" in _tool_results(fake)["a"]["content"]
    assert head.retire_skill({"id": 1}) == {"status": "not_found"}
    assert "Tested skills:\n- none yet" in fake.requests[-1].messages[0]["content"]


def test_it_can_call_a_floor_meeting_and_is_shown_what_the_last_one_decided():
    """Step 3 of D-098: the floor meeting, the Coach's score and its own guidance."""
    head, _gw, fake, conn, clock = _head()
    fake.script(
        "standard", [ToolCall("a", "call_meeting", {"reason": "Two stops in an hour"}), WAIT]
    )
    assert head.step(state()) == "wait"
    asked = conn.execute("SELECT asked_by, reason, status FROM meeting_requests").fetchone()
    assert tuple(asked) == (AGENT, "Two stops in an hour", "queued")
    assert '"status": "asked"' in _tool_results(fake)["a"]["content"]
    said = [r[0] for r in conn.execute("SELECT text FROM agent_activity WHERE kind='note'")]
    assert said == ["Called a floor meeting: Two stops in an hour"]
    assert "From the last floor meeting:\n- none yet" in fake.requests[0].messages[0]["content"]
    assert "call_meeting" in head.spec.system_prompt.text
    # at most one in 12 hours
    again = head.call_meeting({"reason": "Still going badly"})
    assert again["status"] == "refused" and "at most one in 12 hours" in again["error"]
    assert head._describe("call_meeting", {"reason": "x"}, again)[1].startswith(
        "Wanted a floor meeting but was refused"
    )
    clock["t"] += 13 * 3_600_000
    assert head.call_meeting({"reason": "Still going badly"})["status"] == "asked"
    # what the last meeting decided is in front of it at each wake
    conn.execute(
        "INSERT INTO meetings(started_ms, finished_ms, kind, status, summary) VALUES "
        "(?, ?, 'daily', 'done', 'Too few trades to judge; stay with the London session.')",
        (NOW, NOW),
    )
    conn.execute(
        "INSERT INTO meetings(started_ms, kind, status) VALUES (?, 'called', 'failed')", (NOW,)
    )
    conn.execute(
        "INSERT INTO agent_guidance(created_ms, meeting_id, agent, text) VALUES "
        "(?, 1, ?, 'No entries in the hour before news.')",
        (NOW, AGENT),
    )
    conn.execute(
        "INSERT INTO agent_scores(meeting_id, at_ms, agent, score, why) VALUES "
        "(1, ?, ?, 3, 'Two trades, one won: too few to judge.')",
        (NOW, AGENT),
    )
    fake.script("standard", [WAIT])
    assert head.step(state()) == "wait"
    told = fake.requests[-1].messages[0]["content"]
    assert (
        "From the last floor meeting:\n"
        "- 2025-11-04 23:46 UTC (daily): Too few trades to judge; stay with the London session.\n"
        "- What you set yourself to do: No entries in the hour before news.\n"
        "- The Coach scored you 3 of 5: Two trades, one won: too few to judge.\n"
    ) in told
    # an older database without the meeting tables: the Head trader still runs
    for table in ("meetings", "agent_guidance", "agent_scores", "meeting_requests"):
        conn.execute(f"DROP TABLE {table}")
    clock["t"] += 46 * 60_000
    fake.script("standard", [ToolCall("a", "call_meeting", {"reason": "Anything"}), WAIT])
    assert head.step(state()) == "wait"
    assert "not set up on this database" in _tool_results(fake)["a"]["content"]
    assert "From the last floor meeting:\n- none yet" in fake.requests[-1].messages[0]["content"]


def test_the_meeting_plan_is_always_the_first_of_its_notes():
    head, _gw, _fake, conn, _clock = _head()
    conn.execute(
        "INSERT INTO agent_notes(agent, created_ms, kind, text) VALUES (?, ?, 'plan', ?)",
        (AGENT, NOW, "Meeting plan: London session only."),
    )
    for i in range(29):  # the notebook fills up with newer notes
        assert head.write_note({"kind": "lesson", "text": f"Lesson number {i}"})["status"] == "kept"
    assert head.write_note({"kind": "plan", "text": "One too many"})["status"] == "refused"
    lines = head._note_lines().splitlines()
    assert len(lines) == 30 and lines[0] == "- #1 [plan] Meeting plan: London session only."
    assert lines[1] == "- #30 [lesson] Lesson number 28"


def test_it_does_not_sleep_for_hours_in_an_open_market_and_is_told_the_spread_is_normal():
    """Found 2026-11-30: it called the usual 20-pip spread wide and slept 2 to 4 hours a time."""
    head, _gw, fake, conn, _clock = _head()
    fake.script("standard", [{**WAIT, "next_check_minutes": 240}])
    assert head.step(state()) is not None
    assert head.next_check_ms == NOW + 45 * 60_000  # the cap, not the 4 hours it asked for
    said = conn.execute("SELECT text FROM agent_activity WHERE kind='sleep'").fetchone()[0]
    assert said == "Next look in 45 minutes"
    told = fake.requests[0].messages[0]["content"]
    assert "USD on your lot" in told and "it will not get lower by waiting" in told

    # holding a position it may sleep as long as it says: its alarms and the stop watch it
    head, _gw, fake, _conn, _clock = _head()
    fake.script("standard", [{**WAIT, "next_check_minutes": 240}])
    head.step(state(positions=[POSITION]))
    assert head.next_check_ms == NOW + 240 * 60_000

    # and the owner can change the cap
    head, _gw, fake, _conn, _clock = _head(cfg=_cfg(max_sleep_open_minutes=20))
    fake.script("standard", [{**WAIT, "next_check_minutes": 240}])
    head.step(state())
    assert head.next_check_ms == NOW + 20 * 60_000


def test_a_long_sleep_chosen_earlier_ends_at_the_cap_once_the_market_is_open():
    head, _gw, fake, _conn, clock = _head()
    fake.script("standard", [{**WAIT, "next_check_minutes": 240}, WAIT])
    head.step(state(positions=[POSITION]))  # with a position: 4 hours, as it asked
    assert head.next_check_ms == NOW + 240 * 60_000
    clock["t"] = NOW + 44 * 60_000
    assert head.step(state()) is None  # the position is gone, but 45 minutes are not over
    clock["t"] = NOW + 46 * 60_000
    assert head.step(state()) == "wait"


def test_it_reads_buying_against_selling_and_is_told_how_active_it_has_been():
    head, _gw, fake, conn, _clock = _head()
    fake.script("standard", [ToolCall("a", "get_pressure", {}), WAIT])
    assert head.step(state()) == "wait"
    out = json.loads(_tool_results(fake)["a"]["content"])
    assert set(out["by_minutes"]) == {"15", "60", "240"}
    w = out["by_minutes"]["60"]
    assert 0 <= w["buying_share"] <= 1 and 0 <= w["position_in_range"] <= 1
    assert (
        w["reading"] in ("buyers", "sellers", "balanced") and w["low"] <= out["price"] <= w["high"]
    )
    lv = out["levels"]
    assert lv["round_below"]["price"] <= out["price"] < lv["round_above"]["price"]
    assert lv["today_low"]["away_usd"] <= 0 <= lv["today_high"]["away_usd"]
    told = fake.requests[0].messages[0]["content"]
    assert "Your activity: 0 waits in a row, 0 entries today" in told
    assert "get_pressure" in head.spec.system_prompt.text and head.spec.system_prompt.version == 14
    said = [r[0] for r in conn.execute("SELECT text FROM agent_activity WHERE kind='look'")]
    assert said == ["Reading who is pushing: buyers or sellers"]
    fake.script("standard", [WAIT])
    head.next_check_ms = 0
    head.last_run_ms = 0
    head.step(state())
    assert "Your activity: 1 waits in a row" in fake.requests[-1].messages[0]["content"]


def test_rechecks_do_not_pile_up_as_alarms_and_alarms_go_with_a_closed_position():
    """Found 2026-11-30: a 'recheck in 60 minutes' alarm at every look, and two alarms of a short
    closed days before still armed."""
    head, _gw, fake, conn, clock = _head()
    recheck = {"kind": "after_minutes", "value": 60, "reason": "recheck"}
    fake.script(
        "standard",
        [
            [ToolCall("a", "set_alarm", recheck), ToolCall("b", "set_alarm", recheck)],
            ToolCall("c", "set_alarm", {"kind": "price_above", "value": 4050.0, "reason": "break"}),
            WAIT,
        ],
    )
    head.step(state())
    res = _tool_results(fake)
    assert '"status": "set"' in res["a"]["content"]
    assert "you already have a time alarm" in res["b"]["content"]
    active = "SELECT COUNT(*) FROM agent_alarms WHERE status='active'"
    assert conn.execute(active).fetchone()[0] == 2

    conn.execute(
        "INSERT INTO trades(trade_id, position_id, bundle_id, side, volume, entry_ms, exit_ms, "
        "entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, commission, swap, "
        "net_pnl, r_multiple, exit_reason) VALUES "
        "('t9', 9, ?, 'long', 0.01, ?, ?, 4000, 4001, 1.0, 0, 0, 0, 0, 1.0, 0.5, 'target')",
        (BUNDLE, NOW, NOW),
    )
    clock["t"] = NOW + 10 * 60_000
    fake.script("standard", [WAIT])
    head.step(state())
    assert conn.execute(active).fetchone()[0] == 0
    woken = conn.execute(
        "SELECT text FROM agent_activity WHERE kind='wake' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert "a position was closed" in woken and "your 2 alarms were cleared with it" in woken


def test_reading_the_market_again_and_again_in_one_look_is_stopped():
    """Found 2026-11-30: twelve get_market calls in one run, then the turn limit and no decision."""
    head, _gw, fake, conn, _clock = _head()
    fake.script(
        "standard",
        [ToolCall(k, "get_market", {}) for k in ("b", "c")] + [WAIT],
    )
    assert head.step(state()) == "wait"
    res = _tool_results(fake)
    assert '"bid"' in res["b"]["content"]  # the wake message held the first reading
    assert (
        '"status": "closed"' in res["c"]["content"] and "decision JSON now" in res["c"]["content"]
    )
    fake.script("standard", [ToolCall("d", "get_market", {}), WAIT])  # a new look: open again
    head.next_check_ms = 0
    head.last_run_ms = 0
    head.step(state())
    assert '"bid"' in _tool_results(fake)["d"]["content"]


def test_every_look_starts_with_fresh_readings_the_pause_and_the_last_trade():
    """Found 2026-11-30: two looks decided without reading the market, an entry was sent into
    the pause after losses (refused: cooldown), and a closed trade was remembered at the wrong
    price."""
    head, gw, fake, conn, _clock = _head()
    conn.execute(
        "INSERT INTO trades(trade_id, position_id, bundle_id, side, volume, entry_ms, exit_ms, "
        "entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, commission, swap, "
        "net_pnl, r_multiple, exit_reason) VALUES "
        "('T9', 9, ?, 'short', 0.01, ?, ?, 3651.74, 3643.5, 8.24, 0.2, 0, 0, 0, 8.24, 2.25, "
        "'target')",
        (BUNDLE, NOW - 600_000, NOW - 60_000),
    )
    fake.script("standard", [WAIT])
    paused = state().model_copy(update={"cooldown_until_ms": NOW + 25 * 60_000})
    assert head.step(paused) == "wait"
    told = fake.requests[0].messages[0]["content"]
    assert "Fresh readings, taken now:" in told
    assert 'get_market: {"time"' in told and '"by_timeframe_minutes"' in told
    assert 'get_pressure: {"price"' in told and 'get_account: {"equity"' in told
    assert "ENTRIES ARE PAUSED until" in told and "(25 minutes left)" in told
    assert "Your last closed trade: short from 3651.74 to 3643.50, +8.24 USD (+2.25 R)" in told
    assert not gw.intents
    fake.script("standard", [WAIT])
    head.next_check_ms = 0
    head.last_run_ms = 0
    head.step(state())
    assert "ENTRIES ARE PAUSED" not in fake.requests[-1].messages[0]["content"]


def test_the_owners_hand_placed_trade_is_not_its_loss_and_refused_orders_are_not_entries():
    """Found 2026-11-30: the owner's own long was stopped; the Head trader took it for its second
    loss in a row, counted a refused order as an entry, and waited 16 looks with no alarm."""
    head, _gw, fake, conn, clock = _head()
    alarm = {"kind": "price_above", "value": 4050.0, "reason": "break"}
    fake.script("standard", [ToolCall("a", "set_alarm", alarm), WAIT])
    head.step(state())
    conn.execute(
        "INSERT INTO trades(trade_id, position_id, bundle_id, side, volume, entry_ms, exit_ms, "
        "entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, commission, swap, "
        "net_pnl, r_multiple, exit_reason) VALUES "
        "('t1', 1, NULL, 'long', 0.01, ?, ?, 4000, 3994, -6.2, 0, 0, 0, 0, -6.2, 0, 'stop')",
        (NOW, NOW),
    )  # placed by hand: no bundle
    conn.execute(
        "UPDATE proposals SET action='enter', side='long', gate_status='sent', "
        "gate_reason='rejected'"
    )  # its one decision so far becomes an order the gateway refused
    clock["t"] = NOW + 5 * 60_000
    head.next_check_ms = 0
    fake.script("standard", [WAIT])
    head.step(state())
    woken = conn.execute(
        "SELECT text FROM agent_activity WHERE kind='wake' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert "NOT yours" in woken and "alarms were cleared" not in woken
    active = "SELECT COUNT(*) FROM agent_alarms WHERE status='active'"
    assert conn.execute(active).fetchone()[0] == 1
    told = fake.requests[-1].messages[0]["content"]
    assert "0 entries today" in told and "1 more orders were refused" in told
    assert "Your own closed trades today" not in told and "not only yours" in told
    # a row of waits with no price alarm
    conn.execute("UPDATE agent_alarms SET status='cancelled'")
    for _ in range(3):
        head.next_check_ms = 0
        head.last_run_ms = 0
        fake.script("standard", [WAIT])
        head.step(state())
    # telling it was not enough, so the desk arms the last hour's range itself
    desk = conn.execute(
        "SELECT kind, value, reason FROM agent_alarms WHERE status='active' ORDER BY id"
    ).fetchall()
    assert desk and all("Set by the desk" in r[2] for r in desk)
    assert all(r[1] > 4000.2 + 1 if r[0] == "price_above" else r[1] < 4000.0 - 1 for r in desk)


def test_it_sees_its_own_record_the_review_lessons_and_is_asked_for_a_lesson():
    """Found 2026-12-01: the review desk had 75 lessons on file and the Head trader saw none,
    had no split of its own results, and wrote no lesson after any of its trades."""
    head, _gw, fake, conn, _clock = _head()
    hour = 3_600_000
    day = NOW - NOW % (24 * hour)
    trade = (
        "INSERT INTO trades(trade_id, position_id, bundle_id, side, volume, entry_ms, exit_ms, "
        "entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, commission, swap, "
        "net_pnl, r_multiple, exit_reason) VALUES (?, ?, ?, ?, 0.01, ?, ?, 4000, 3994, ?, 0, 0, "
        "0, 0, ?, ?, ?)"
    )
    early = day + 30 * 60_000  # today 00:30 UTC
    conn.execute(
        trade,
        ("t1", 1, "head_trader", "short", early, early + 9 * 60_000, -6.6, -6.6, -1.2, "stop"),
    )
    noon = day + 12 * hour + 5 * 60_000  # today 12:05 UTC
    conn.execute(
        trade, ("t2", 2, "head_trader", "short", noon, noon + 7 * 60_000, 8.2, 8.2, 2.2, "target")
    )
    conn.execute(
        trade, ("t3", 3, None, "long", noon, NOW - 60_000, -6.2, -6.2, 0, "stop")
    )  # by hand
    lesson = "INSERT INTO lessons(created_ms, trade_id, text, norm_text) VALUES (?,?,?,?)"
    conn.execute(lesson, (NOW, "t1", "Early-Asia short stopped in 9 minutes", "a"))
    conn.execute(lesson, (NOW, "t3", "The hand-placed long", "b"))
    fake.script("standard", [WAIT])
    head.step(state())
    told = fake.requests[-1].messages[0]["content"]
    assert "- short: 2 trades, 1 won, net +1.60 USD, +1.00 R" in told and "- long:" not in told
    assert "- Asia (00-07 UTC): 1 trades, 0 won" in told
    assert "- London/New York overlap (12-17 UTC): 1 trades, 1 won" in told
    assert "your 1 losing trades lasted 9 to 9 minutes" in told and "only 2 trades so far" in told
    assert "Early-Asia short stopped in 9 minutes" in told and "hand-placed long" not in told
    assert "You have NOT written a lesson for that trade (short, +8.20 USD" in told
    # once a lesson is written the reminder stops
    assert head.write_note({"kind": "lesson", "text": "Overlap shorts paid"})["status"] == "kept"
    head.next_check_ms = 0
    head.last_run_ms = 0
    fake.script("standard", [WAIT])
    head.step(state())
    assert "NOT written a lesson" not in fake.requests[-1].messages[0]["content"]


def test_a_new_lesson_replaces_the_oldest_when_the_notebook_is_full():
    from goldtrader.brain.head_trader import MAX_NOTES

    head, _gw, _fake, conn, _clock = _head()
    for i in range(MAX_NOTES - 1):
        assert head.write_note({"kind": "plan", "text": f"plan {i}"})["status"] == "kept"
    first = head.write_note({"kind": "lesson", "text": "old lesson"})["id"]
    assert head.write_note({"kind": "plan", "text": "one too many"})["status"] == "refused"
    out = head.write_note({"kind": "lesson", "text": "new lesson"})
    assert out["status"] == "kept" and out["retired_oldest_lesson"] == first
    active = "SELECT COUNT(*) FROM agent_notes WHERE active=1"
    assert conn.execute(active).fetchone()[0] == MAX_NOTES


def test_a_wait_carries_its_levels_and_each_wait_replaces_the_last():
    """Found 2026-12-01: 42 of 57 waits named a level and armed nothing, and one stale desk alarm
    far under the market blocked every new one for four hours."""
    head, _gw, fake, conn, _clock = _head()
    active = "SELECT kind, value, reason FROM agent_alarms WHERE status='active' ORDER BY id"
    fake.script("standard", [{**WAIT, "enter_above": 4010.0, "enter_below": 3990.0}])
    head.step(state())
    rows = conn.execute(active).fetchall()
    assert [(r[0], r[1]) for r in rows] == [("price_above", 4010.0), ("price_below", 3990.0)]
    assert all(r[2].startswith("Your own plan") and "middle of its range" in r[2] for r in rows)
    # the next wait names one new level: the old two are gone, a level at the market is skipped
    head.next_check_ms = 0
    head.last_run_ms = 0
    fake.script("standard", [{**WAIT, "enter_above": 4000.3, "enter_below": 3995.0}])
    head.step(state())
    assert [(r[0], r[1]) for r in conn.execute(active).fetchall()] == [("price_below", 3995.0)]
    # price gets there: it is woken with its own words
    head.last_run_ms = 0
    fake.script("standard", [WAIT])
    head.step(state(bid=3994.9, ask=3995.1))
    woken = conn.execute(
        "SELECT text FROM agent_activity WHERE kind='wake' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert "the level you named" in woken and "Enter as you planned" in woken


def test_a_far_alarm_of_its_own_does_not_stop_the_desk_alarms():
    head, _gw, fake, conn, _clock = _head()
    far = {"kind": "price_below", "value": 3900.0, "reason": "a level from this morning"}
    fake.script("standard", [ToolCall("a", "set_alarm", far), WAIT])
    head.step(state())
    for _ in range(3):
        head.next_check_ms = 0
        head.last_run_ms = 0
        fake.script("standard", [WAIT])
        head.step(state())
    desk = conn.execute(
        "SELECT COUNT(*) FROM agent_alarms WHERE status='active' AND reason LIKE 'Set by the desk%'"
    ).fetchone()[0]
    assert desk >= 1


def test_the_look_cap_is_said_once_and_the_looks_left_are_shown():
    """Found 2026-12-01: it used all its looks by 17:21 UTC and went quiet with no word."""
    head, _gw, fake, conn, _clock = _head()
    fake.script("standard", [WAIT])
    head.step(state())
    assert "Looks today: 1 used" in head._looks_line(head.clock_ms())
    head.hc = head.hc.model_copy(update={"max_runs_per_day": 1})
    for _ in range(2):
        head.next_check_ms = 0
        head.last_run_ms = 1
        assert head.step(state()) is None
    said = conn.execute(
        "SELECT COUNT(*) FROM agent_activity WHERE text LIKE 'It has used all 1 looks%'"
    ).fetchone()[0]
    assert said == 1


def test_a_setup_is_tested_on_the_stored_prices_and_an_entry_must_name_one_that_passes():
    """Found 2026-12-01: seven trades on its reading of the chart, two won, nothing ever tested."""
    from goldtrader.brain import setups as tester

    head, gw, fake, conn, _clock = _head(cfg=_cfg(require_tested_setup=True))
    spec = {"name": "every minute long", "side": "long", "stop_atr": 2.0, "target_r": 1.0}
    fake.script("standard", [ToolCall("a", "test_setup", spec), WAIT])
    head.step(state())
    out = json.loads(_tool_results(fake)["a"]["content"])
    assert out["status"] == "ok" and out["result"]["n"] > 30 and "earlier_half" in out["result"]
    sid = out["setup_id"]
    said = conn.execute(
        "SELECT text FROM agent_activity WHERE text LIKE 'Tested setup #%' ORDER BY id DESC"
    ).fetchone()[0]
    assert "every minute long" in said
    # without a setup, and on one that did not pass, the order is refused
    conn.execute("UPDATE setups SET passes=0")
    for decision, why in (
        (LONG, "no_tested_setup_named"),
        ({**LONG, "setup_id": sid}, "has_not_passed"),
    ):
        head.next_check_ms = 0
        head.last_run_ms = 0
        fake.script("standard", [decision])
        assert why in head.step(state())
    assert gw.intents == []
    # on one that passed and holds now the order goes, with the setup's own stop and target
    conn.execute("UPDATE setups SET passes=1")
    head.next_check_ms = 0
    head.last_run_ms = 0
    fake.script("standard", [{**LONG, "setup_id": sid}])
    assert head.step(state()).startswith("enter")
    assert (
        len(gw.intents) == 1
        and conn.execute("SELECT COUNT(*) FROM setup_entries").fetchone()[0] == 1
    )
    thesis = conn.execute(
        "SELECT thesis FROM proposals WHERE gate_status='sent' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()[0]
    assert thesis.startswith(f"[setup #{sid} every minute long]")
    # the wrong side is refused, and the wake message lists the setup with its numbers
    head.next_check_ms = 0
    head.last_run_ms = 0
    fake.script(
        "standard",
        [{**LONG, "side": "short", "stop_price": 4004.2, "target_price": 3998.2, "setup_id": sid}],
    )
    assert "is_a_long" in head.step(state())
    text = fake.requests[-1].messages[0]["content"]
    assert f"#{sid} PASSES, HOLDS NOW" in text and "an entry MUST name one" in text
    # a setup with no trades fails, and says why
    df = head._df()
    none = tester.SetupSpec(name="never", side="long", vol_min=19.0, stop_atr=2.0, target_r=1.0)
    res = tester.evaluate(none, df)
    assert res["n"] == 0 and not res["passes"] and "only 0 trades" in res["why_not"]


def test_it_is_woken_when_a_passing_setup_starts_to_hold():
    head, _gw, fake, conn, clock = _head(cfg=_cfg(require_tested_setup=True))
    spec = {"name": "every minute long", "side": "long", "stop_atr": 2.0, "target_r": 1.0}
    fake.script("standard", [ToolCall("a", "test_setup", spec), WAIT])
    head.step(state())
    conn.execute("UPDATE setups SET passes=1")
    clock["t"] += 10 * 60_000  # before its own next look
    fake.script("standard", [WAIT])
    head.step(state())
    woken = conn.execute(
        "SELECT text FROM agent_activity WHERE kind='wake' ORDER BY id DESC LIMIT 1"
    ).fetchone()[0]
    assert "your tested setup #" in woken and "holds now" in woken


def test_a_wait_with_no_passing_setup_and_no_test_is_sent_back_once():
    head, _gw, fake, conn, _clock = _head(cfg=_cfg(require_tested_setup=True))
    spec = {"name": "every minute long", "side": "long", "stop_atr": 2.0, "target_r": 1.0}
    fake.script("standard", [WAIT, ToolCall("a", "test_setup", spec), WAIT])
    assert head.step(state()) == "wait"
    assert conn.execute("SELECT COUNT(*) FROM setups").fetchone()[0] == 1
    asked = [m for m in fake.requests[-1].messages if "call test_setup now" in str(m["content"])]
    assert len(asked) == 1


def _books_cfg(**extra):
    return _cfg(
        **{"require_tested_setup": True, "practice_per_day": 2, "paper_book": True, **extra}
    )


def test_a_practice_entry_is_a_real_order_capped_per_day_and_stopped_after_losses():
    head, gw, fake, conn, _clock = _head(cfg=_books_cfg())
    fake.script("standard", [{**LONG, "book": "practice"}])
    head.run("test", state())
    fake.script("standard", [LONG])  # no book named and no setup: it is practice too
    head.run("test", state())
    assert len(gw.intents) == 2
    rows = conn.execute(
        "SELECT book, gate_reason FROM proposals WHERE action='enter' ORDER BY rowid"
    ).fetchall()
    assert [tuple(r) for r in rows] == [("practice", "executed"), ("practice", "executed")]
    fake.script("standard", [{**LONG, "book": "practice"}])
    head.run("test", state())
    assert len(gw.intents) == 2  # the third was not sent
    last = conn.execute(
        "SELECT gate_reason FROM proposals WHERE action='enter' ORDER BY rowid DESC LIMIT 1"
    ).fetchone()[0]
    assert last == "practice_cap_of_2_a_day_reached"
    text = head._book_lines(NOW)
    assert "practice: 2 taken today, 0 lost; closed for today" in text
    assert "proven: 0 setups pass: closed until one passes" in text

    # two practice losses close the practice book for the day, whatever the cap
    head2, gw2, fake2, conn2, _c = _head(cfg=_books_cfg(practice_per_day=5))
    for i in (1, 2):
        conn2.execute(
            "INSERT INTO proposals(proposal_id, created_ms, bot, action, raw_json, gate_status, "
            "gate_reason, book) VALUES (?, ?, 'head_trader', 'enter', '{}', 'sent', 'executed', "
            "'practice')",
            (f"p{i}", NOW - 1000),
        )
        conn2.execute(
            "INSERT INTO trades(trade_id, position_id, bundle_id, proposal_id, side, volume, "
            "entry_ms, exit_ms, entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, "
            "commission, swap, net_pnl, r_multiple, exit_reason, risk_pct_of_equity) VALUES "
            "(?, ?, 'head_trader', ?, 'long', 0.01, ?, ?, 4000, 3998, -2, 0.2, 0, 0, 0, -2, -1, "
            "'sl', 0.1)",
            (f"T{i}", i, f"p{i}", NOW - 900, NOW - 500),
        )
    fake2.script("standard", [{**LONG, "book": "practice"}])
    head2.run("test", state())
    assert gw2.intents == []
    assert (
        conn2.execute(
            "SELECT gate_reason FROM proposals WHERE action='enter' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()[0]
        == "practice_stopped_after_2_losses_today"
    )


def test_a_paper_entry_is_written_down_not_sent_and_closed_on_the_stored_candles():
    from goldtrader.brain import paper

    head, gw, fake, conn, clock = _head(cfg=_books_cfg())
    st = state()
    fake.script("standard", [{**LONG, "book": "paper"}])
    head.run("test", st)
    assert gw.intents == []
    row = conn.execute("SELECT side, entry, stop, target, closed_ms FROM paper_trades").fetchone()
    assert (row[0], row[2], row[3], row[4]) == ("long", 3998.2, 4004.2, None)
    assert row[1] == st.ask
    assert conn.execute("SELECT book, gate_reason FROM proposals WHERE action='enter'").fetchone()[
        :
    ] == ("paper", "paper")
    fake.script("standard", [{**LONG, "book": "paper"}])
    head.run("test", st)  # one open at a time
    assert conn.execute("SELECT COUNT(*) FROM paper_trades").fetchone()[0] == 1
    assert "paper: open now: #1 long" in head._book_lines(NOW)
    # "paper" wins: an entry called paper is not sent even when it names a setup
    assert head._book_of(HeadDecision(**{**LONG, "book": "paper", "setup_id": 5})) == "paper"
    # and after it the desk sleeps no longer than after a wait
    asked = HeadDecision(**{**LONG, "book": "paper", "next_check_minutes": 240})
    assert head._sleep_minutes(asked, st) == 45
    # a paper entry is not counted as an order that was refused
    assert "refused" not in head._activity_line(NOW)

    # the next candles: the first holds, the second trades through the stop
    t0 = NOW // 1000 // 60 * 60 + 60
    for i, (hi, lo) in enumerate(((4001.0, 3999.5), (4000.0, 3997.0))):
        conn.execute(
            "INSERT OR REPLACE INTO bars(symbol, seconds, time_s, bid_open, bid_high, bid_low, "
            "bid_close, ask_open, ask_high, ask_low, ask_close, ticks, source) VALUES "
            "('XAUUSDm', 60, ?, 4000, ?, ?, 4000, 4000.2, ?, ?, 4000.2, 50, 'synthetic')",
            (t0 + 60 * i, hi, lo, hi + 0.2, lo + 0.2),
        )
    assert paper.resolve(conn, "XAUUSDm", (t0 + 60) * 1000) == []  # the stop candle is not closed
    clock["t"] = (t0 + 180) * 1000
    head.step(None)  # the minute tick runs even with no gateway state
    done = conn.execute("SELECT r, exit_reason, exit_price FROM paper_trades").fetchone()
    assert tuple(done) == (-1.0, "stop", 3998.2)
    assert paper.record(conn, "head_trader") == {"trades": 1, "won": 0, "total_r": -1.0}
    said = [r[0] for r in conn.execute("SELECT text FROM agent_activity WHERE kind='note'")]
    assert any("Paper trade #1 (long) closed at its stop: -1.00 R" in s for s in said)


def test_with_books_on_the_wake_message_offers_them_and_a_proven_entry_still_needs_a_setup():
    head, gw, fake, conn, _clock = _head(cfg=_books_cfg())
    fake.script("standard", [WAIT])
    assert head.step(state()) == "wait"
    text = str(fake.requests[-1].messages[0]["content"])
    assert "The three books" in text and "practice: 0 taken today, 0 lost; 2 left today" in text
    assert "the proven book is closed" in text
    assert not [m for m in fake.requests[-1].messages if "call test_setup now" in str(m["content"])]
    fake.script("standard", [{**LONG, "book": "proven"}])
    head.run("test", state())
    assert gw.intents == []
    assert (
        conn.execute(
            "SELECT gate_reason FROM proposals WHERE action='enter' ORDER BY rowid DESC LIMIT 1"
        ).fetchone()[0]
        == "no_tested_setup_named"
    )


def test_a_practice_order_whose_answer_was_lost_counts_and_a_dead_paper_trade_is_closed_flat():
    from goldtrader.brain import paper

    head, _gw, _fake, conn, _clock = _head(cfg=_books_cfg())
    for pid, status, reason in (
        ("a", "sent", "failed"),
        ("b", "sent", "rejected"),
        ("c", "gated", "x"),
    ):
        conn.execute(
            "INSERT INTO proposals(proposal_id, created_ms, bot, action, raw_json, gate_status, "
            "gate_reason, book) VALUES (?, ?, 'head_trader', 'enter', '{}', ?, ?, 'practice')",
            (pid, NOW - 1000, status, reason),
        )
    assert head._practice_today(NOW) == (1, 0)  # the timeout counts; the rejection does not
    # a proven entry without a setup is refused even when untested entries are allowed
    loose, gw2, fake2, conn2, _c = _head(cfg=_cfg(practice_per_day=2))
    fake2.script("standard", [{**LONG, "book": "proven"}])
    loose.run("test", state())
    assert gw2.intents == []
    # no candle ever follows a paper entry: it is closed flat once its time is long past
    late = NOW + 30 * 86_400_000
    tid, why = paper.open_trade(conn, "head_trader", late, "long", 4000.0, 3998.0, 4004.0, "x" * 20)
    assert why is None and paper.resolve(conn, "XAUUSDm", late + 60_000) == []
    done = paper.resolve(conn, "XAUUSDm", late + (paper.MAX_HOLD_MIN + 61) * 60_000)
    assert [(d["id"], d["r"], d["reason"]) for d in done] == [(tid, 0.0, "no_prices")]


def test_the_strict_tool_set_stays_at_the_size_the_ai_service_accepts():
    """The service compiles every strict tool into one grammar and refuses a request when it is
    too large (2026-12-02: four new setup fields; 2026-12-03: two new tools). The fake provider
    cannot see that, so the size that works live is pinned here. A new tool goes in LOOSE_TOOLS,
    or something else comes out, and the next real look is watched."""
    from goldtrader.brain.head_trader import LOOSE_TOOLS
    from goldtrader.llm.anthropic_provider import tool_param

    head, *_ = _head()
    strict = [t.spec for t in head.spec.tools if t.spec.strict]
    loose = {t.spec.name for t in head.spec.tools if not t.spec.strict}
    assert loose == set(LOOSE_TOOLS) == {"hire_assistant", "ask_assistant"}
    assert len(strict) == 15
    assert sum(len(s.input_schema.get("properties", {})) for s in strict) == 36
    assert "strict" not in tool_param(next(t.spec for t in head.spec.tools if not t.spec.strict))
    assert tool_param(strict[0])["strict"] is True
