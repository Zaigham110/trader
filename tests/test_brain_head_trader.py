"""The Head trader (D-098): an agent that looks with tools and decides for itself."""

from __future__ import annotations

from datetime import UTC, datetime

from goldtrader.brain.head_trader import AGENT, BUNDLE, HeadTrader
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
