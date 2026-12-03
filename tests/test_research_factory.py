"""The setup factory (2026-12-02): it finds an edge that is there, passes nothing on noise, counts
every try and rations the unseen years."""

from __future__ import annotations

import json
import random

import numpy as np
import pandas as pd
import pytest

from goldtrader.brain import setups as tester
from goldtrader.brain.setups import SetupSpec
from goldtrader.db import connect, migrate
from goldtrader.research import factory

START = 1_736_121_600  # Mon 2025-01-06 00:00 UTC
NOW = 1_796_000_000_000


def _frame(days: int, seed: int, drift: float) -> pd.DataFrame:
    """1-minute candles of a random walk; with `drift`, price also climbs between 07 and 12 UTC."""
    rng = np.random.default_rng(seed)
    n = days * 1440
    t = START + np.arange(n) * 60
    step = rng.normal(0.0, 0.25, n)
    hour = (t % 86400) // 3600
    step = step + np.where((hour >= 7) & (hour < 12), drift, 0.0)
    close = 3000.0 + np.cumsum(step)
    open_ = np.concatenate([[3000.0], close[:-1]])
    wick = np.abs(rng.normal(0.0, 0.1, n))
    high, low = np.maximum(open_, close) + wick, np.minimum(open_, close) - wick
    half = 0.08
    out = {"time": t, "ticks": rng.integers(20, 80, n)}
    for k, v in (("open", open_), ("high", high), ("low", low), ("close", close)):
        out[f"bid_{k}"], out[f"ask_{k}"] = v - half, v + half
    return pd.DataFrame(out)


def _db():
    conn = connect(None)
    migrate(conn)
    return conn


def test_the_new_conditions_select_the_right_candles():
    df = _frame(6, 1, 0.0)
    a = tester.arrays(df)
    base = {"name": "abc", "side": "long", "stop_atr": 2.0, "target_r": 1.0}
    monday = tester.mask(SetupSpec(**base, weekdays=(0,)), a)
    days = ((a["time"] // 86400) + 3) % 7
    assert monday.any() and set(days[monday]) == {0}
    above = tester.mask(SetupSpec(**base, prev_day="above_high"), a)
    assert above.any() and (a["close"][above] > a["prev_high"][above]).all()
    lower = tester.mask(SetupSpec(**base, prev_day="inside_lower"), a)
    assert not (above & lower).any()
    tight = tester.mask(SetupSpec(**base, spread_atr_max=0.01), a)
    assert not tight.any()  # the spread is never that small against the ATR
    assert tester.mask(SetupSpec(**base, move_1440="up"), a)[:1440].sum() == 0  # needs a day


def test_a_planted_edge_is_found_confirmed_on_unseen_data_and_stored():
    conn = _db()
    conn.execute(
        "INSERT INTO company_settings(key, value_json, at_ms, by) VALUES ('factory_focus', ?, ?, 'x')",
        (json.dumps({"side": "long", "hour_from": 7, "hour_to": 12}), NOW),
    )
    said: list[str] = []
    out = factory.run(
        conn,
        _frame(50, 2, 0.06),
        lambda: _frame(40, 3, 0.06),
        tries=12,
        seed=5,
        now_ms=NOW,
        say=said.append,
    )
    assert out["tested"] >= 6 and out["tried_all"] == out["tested"]
    assert out["screened"] >= 1
    assert 1 <= out["unseen_checked"] <= factory.UNSEEN_PER_NIGHT  # the unseen years are rationed
    assert out["passed"] >= 1 and any("PASSES" in s for s in said)
    row = conn.execute(
        "SELECT agent, spec_json, result_json FROM setups WHERE passes=1 ORDER BY id LIMIT 1"
    ).fetchone()
    spec, res = SetupSpec(**json.loads(row[1])), json.loads(row[2])
    assert row[0] == "factory" and spec.side == "long" and (spec.hour_from, spec.hour_to) == (7, 12)
    assert res["unseen"]["ok"] and res["stress_mean_r"] > 0 and res["years"]["2025"]["mean_r"] > 0
    assert "trades" in tester.numbers(res)  # the Head trader can print it
    # the same night again tries nothing twice, and a pass that stops clearing the tests is dropped
    again = factory.run(conn, _frame(50, 9, 0.0), None, tries=12, seed=5, now_ms=NOW + 1)
    assert again["dropped"] >= 1
    assert conn.execute("SELECT COUNT(*) FROM setups WHERE passes=1").fetchone()[0] == 0
    assert again["tried_all"] >= out["tried_all"]


def test_noise_passes_nothing_and_near_misses_are_kept_for_the_page():
    conn = _db()
    out = factory.run(
        conn, _frame(40, 4, 0.0), lambda: _frame(30, 5, 0.0), tries=25, seed=1, now_ms=NOW
    )
    assert out["tested"] >= 15 and out["passed"] == 0
    assert conn.execute("SELECT COUNT(*) FROM setups WHERE passes=1").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM factory_tried").fetchone()[0] == out["tested"]
    assert out["best"] is not None and out["best"]["why_not"]
    assert (
        json.loads(
            conn.execute(
                "SELECT value_json FROM company_settings WHERE key='factory_last'"
            ).fetchone()[0]
        )["tested"]
        == out["tested"]
    )


def test_generated_setups_are_valid_and_a_mutation_is_a_neighbour():
    rng = random.Random(3)
    made = [factory.make(rng) for _ in range(200)]
    assert len({tester.spec_key(s) for s in made}) > 150
    assert all(3 <= len(s.name) <= 60 for s in made)
    parent = made[0]
    kids = [factory.mutate(parent, rng) for _ in range(20)]
    assert all(k.side == parent.side for k in kids)
    assert any(tester.spec_key(k) != tester.spec_key(parent) for k in kids)
    wide = factory.stressed(tester.arrays(_frame(2, 1, 0.0)))
    plain = tester.arrays(_frame(2, 1, 0.0))
    assert np.allclose(
        wide["ask_close"] - wide["bid_close"],
        (plain["ask_close"] - plain["bid_close"]) * factory.STRESS,
    )


def test_histdata_rows_are_utc_bars_with_an_assumed_spread_and_bad_lines_are_skipped():
    import io

    from goldtrader.research import histdata

    text = io.StringIO(
        "20090315 170000;929.6;930.0;929.0;929.5;0\n"
        "garbage\n"
        "20090315 170100;929.5;929.0;930.0;929.5;0\n"  # high under low: not a candle
    )
    got = list(histdata.rows(text, "XAUUSDm"))
    assert len(got) == 1
    sym, secs, t, bo, bh, bl, bc, ao, ah, al, ac, ticks, src = got[0]
    assert (sym, secs, ticks, src) == ("XAUUSDm", 60, 0, "histdata_bid")
    assert t == 1237154400  # 2009-03-15 22:00 UTC = 17:00 fixed EST
    assert (bo, bh, bl, bc) == (929.6, 930.0, 929.0, 929.5)
    assert ac - bc == pytest.approx(929.5 * histdata.SPREAD_FRAC) and ah - bh == ac - bc


def test_a_setup_that_loses_on_the_old_years_does_not_pass():
    conn = _db()
    conn.execute(
        "INSERT INTO company_settings(key, value_json, at_ms, by) VALUES ('factory_focus', ?, ?, 'x')",
        (json.dumps({"side": "long", "hour_from": 7, "hour_to": 12}), NOW),
    )
    said: list[str] = []
    out = factory.run(
        conn,
        _frame(50, 2, 0.06),
        lambda: _frame(40, 3, 0.06),
        tries=12,
        seed=5,
        now_ms=NOW,
        say=said.append,
        old_loader=lambda: _frame(40, 7, -0.06),  # the edge is the other way round there
    )
    assert out["unseen_checked"] >= 1 and out["old_checked"] >= 1 and out["passed"] == 0
    assert conn.execute("SELECT COUNT(*) FROM setups WHERE passes=1").fetchone()[0] == 0
    assert any("failed on 2009 to 2020" in s for s in said)


def test_a_plan_steers_half_of_the_search_and_every_condition_is_counted():
    rng = random.Random(3)
    plan = factory.clean_plan(
        {"prefer": ["london", "nonsense"], "avoid": ["asia", "calm"], "side": "short", "x": 1}
    )
    assert plan == {"prefer": ["london"], "avoid": ["asia", "calm"], "side": "short"}
    assert factory.clean_plan({"prefer": ["nonsense"]}) is None and factory.clean_plan(7) is None
    for _ in range(200):
        spec = factory.make(rng, plan=plan)
        tags = factory.tags_of(spec)
        assert spec.side == "short" and "london" in tags
        assert "asia" not in tags and "calm" not in tags
    # a setup's conditions are read from its fields, not from its name
    spec = SetupSpec(name="xxx", side="long", stop_atr=2, target_r=1, move_60="up", vol_max=0.8)
    assert factory.tags_of(spec) == ["60m up", "calm"]

    conn = _db()
    conn.execute(
        "INSERT INTO company_settings(key, value_json, at_ms, by) VALUES (?,?,?,?)",
        ("factory_plan", json.dumps({**plan, "reason": "r"}), 1, "researcher"),
    )
    out = factory.run(conn, _frame(40, 5, 0.0), None, tries=60, seed=1, now_ms=1_800_000_000_000)
    assert out["plan"]["prefer"] == ["london"] and out["plan"]["side"] == "short"
    assert out["plan"]["plan"]["setups"] + out["plan"]["free"]["setups"] > 0
    stats = json.loads(
        conn.execute(
            "SELECT value_json FROM company_settings WHERE key='factory_stats'"
        ).fetchone()[0]
    )
    counted = out["plan"]["plan"]["setups"] + out["plan"]["free"]["setups"]
    assert stats["long"][0] + stats["short"][0] == counted
    # a second night adds to the same table
    factory.run(conn, _frame(40, 5, 0.0), None, tries=60, seed=2, now_ms=1_800_086_400_000)
    again = json.loads(
        conn.execute(
            "SELECT value_json FROM company_settings WHERE key='factory_stats'"
        ).fetchone()[0]
    )
    assert again["long"][0] + again["short"][0] >= counted


def test_the_head_traders_own_pass_is_run_again_by_the_factory_each_night():
    conn = _db()
    spec = SetupSpec(name="mine", side="long", stop_atr=2, target_r=1, move_60="up")
    conn.execute(
        "INSERT INTO setups(created_ms, agent, name, spec_json, spec_key, result_json, tested_ms, "
        "passes, status) VALUES (?,?,?,?,?,?,?,1,'active')",
        (NOW, "head_trader", spec.name, spec.model_dump_json(), "k1", "{}", NOW),
    )
    said: list[str] = []
    out = factory.run(conn, _frame(40, 9, 0.0), None, tries=5, seed=1, now_ms=NOW, say=said.append)
    row = conn.execute("SELECT passes, tested_ms, result_json FROM setups WHERE spec_key='k1'")
    passes, tested, body = row.fetchone()
    assert passes == 0 and tested == NOW and "why_not" in json.loads(body)
    assert out["dropped"] == 1 and any("'mine' no longer passes" in s for s in said)
