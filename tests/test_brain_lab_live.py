"""A lab rule trading the demo account next to the main strategy (D-097)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import numpy as np

from goldtrader.brain.lab_live import LabLive, bundle_of, why_not
from goldtrader.config.loader import parse_config
from goldtrader.data.features import add_features
from goldtrader.data.resample import frame_to_bars
from goldtrader.data.synthetic import generate_bars
from goldtrader.db import Repo, connect, migrate
from goldtrader.research import rules
from tests.test_bots_helpers import features, state
from tests.test_brain_cycle import FakeGateway

RULE = {
    "entry": {"type": "breakout", "minutes": 15, "lookback": 20},
    "filters": [],
    "exit": {"stop_atr": 3, "target_atr": 6},
}
TRAILED = {**RULE, "exit": {"stop_atr": 3, "target_atr": 9, "trail_atr": 3, "trail_after_r": 2}}


def _cfg(trail=None, ideas=(1,), **owner):
    return parse_config(
        {
            "owner": {
                "mode": "demo",
                "risk": {"stop_atr_max": 6.0, "trail_by_bundle": trail or {}},
                **owner,
            },
            "lab": {"live_ideas": list(ideas)},
            "strategies": [{"id": "t1", "kind": "trend_atr", "enabled": True}],
        }
    )


def _setup(cfg, rule=RULE, gateway=None):
    conn = connect(None)
    migrate(conn)
    repo = Repo(conn)
    spec = rules.validate(rule, 6.0)
    conn.execute(
        "INSERT INTO research_ideas(id, key, created_ms, source, spec_json, what, status, gate) "
        "VALUES (1, ?, 0, 'test', ?, ?, 'failed', 3)",
        (rules.key(spec), json.dumps(spec), rules.describe(spec)),
    )
    raw = generate_bars(datetime(2026, 9, 1, tzinfo=UTC), 8, seed=3, seconds=60)
    side = rules.Composed(spec).signals(add_features(raw)).side
    i = int(np.flatnonzero(side)[-1])  # the last bar on which the rule gives a signal
    repo.upsert_bars("XAUUSDm", frame_to_bars(raw.iloc[: i + 1], 60), "synthetic")
    t = int(raw["time"].iloc[i])
    gw = gateway or FakeGateway(state())
    live = LabLive(cfg, repo, gw, lambda: (t + 61) * 1000, lambda _st: features(atr=2.0))
    return live, gw, conn, t, int(side[i]), raw


def test_a_named_lab_rule_sends_its_own_entry_with_its_own_stop_and_target():
    live, gw, conn, t, side, raw = _setup(_cfg({"lab_1": [0, 0]}))
    assert [r.bundle_id for r in live.rules] == ["lab_1"] and not live.refused
    assert live.on_bar(t) == [("lab_1", "sent: executed")]
    (intent,) = gw.intents
    assert intent.kind == "enter" and intent.bundle_id == bundle_of(1) == "lab_1"
    assert intent.side == ("long" if side > 0 else "short")
    ref = 4000.2 if side > 0 else 4000.0
    assert intent.stop_price == round(ref - side * 3 * 2.0, 2)
    assert intent.target_price == round(ref + side * 6 * 2.0, 2)
    bot, bundle, status = tuple(
        conn.execute("SELECT bot, bundle_id, gate_status FROM proposals").fetchone()
    )
    assert (bot, bundle, status) == ("lab_rule", "lab_1", "sent")
    assert conn.execute("SELECT status FROM intents").fetchone()[0] == "executed"
    # a bar without a signal, and a bar that is not the newest one, send nothing
    assert live.on_bar(t - 60) == [] and len(gw.intents) == 1


def test_the_gates_and_the_one_position_limit_still_apply():
    live, gw, conn, t, *_ = _setup(
        _cfg({"lab_1": [0, 0]}), gateway=FakeGateway(state(open_positions=1))
    )
    assert live.on_bar(t) == [("lab_1", "gated: max_positions")] and not gw.intents
    row = conn.execute("SELECT gate_status, gate_reason FROM proposals").fetchone()
    assert tuple(row) == ("gated", "max_positions")
    live, gw, *_, t, _s, _r = _setup(
        _cfg({"lab_1": [0, 0]}), gateway=FakeGateway(state(paused=True))
    )
    assert live.on_bar(t) == [("lab_1", "blocked")] and not gw.intents


def test_a_rule_the_live_path_cannot_follow_is_refused_and_live_accounts_never_trade_one():
    risk = _cfg({"lab_1": [2, 1]}).owner.risk
    ok = rules.validate(TRAILED, 6.0)
    assert why_not(ok, "lab_1", risk) is None
    assert "trail_by_bundle.lab_1 = [2, 1]" in why_not(ok, "lab_1", _cfg().owner.risk)
    assert "[0, 0]" in why_not(rules.validate(RULE, 6.0), "lab_1", _cfg().owner.risk)
    timed = rules.validate({**RULE, "exit": {**RULE["exit"], "max_hold_min": 120}}, 6.0)
    assert "time exit" in why_not(timed, "lab_1", risk)
    # the gateway was not told about the trailing stop: nothing is traded
    live, gw, _c, t, *_ = _setup(_cfg(), rule=TRAILED)
    assert not live.rules and 1 in live.refused and live.on_bar(t) == [] and not gw.intents
    # a rule that is not in the notebook
    live, *_ = _setup(_cfg({"lab_7": [0, 0]}, ideas=(7,)))
    assert not live.rules and "no such rule" in live.refused[7]
    # not a demo account
    live, *_ = _setup(_cfg({"lab_1": [0, 0]}, mode="shadow"))
    assert not live.rules and "demo accounts only" in live.refused[1]
