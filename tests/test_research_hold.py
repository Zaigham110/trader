"""The time exit and the daily trend of the rule language (D-096)."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from goldtrader.data.features import add_features
from goldtrader.data.synthetic import generate_bars
from goldtrader.research import rules, runner

ENTRY = {"type": "breakout", "minutes": 15, "lookback": 20}


def _frame(days: int, seed: int = 3):
    start = datetime(2026, 3, 2, tzinfo=UTC)
    return add_features(generate_bars(start, days, seed=seed, seconds=60))


def test_the_time_exit_is_part_of_the_rule_language():
    spec = rules.validate(
        {
            "entry": ENTRY,
            "filters": [],
            "exit": {"stop_atr": 3, "target_atr": 6, "max_hold_min": 120},
        }
    )
    assert spec["exit"]["max_hold_min"] == 120.0
    assert rules.describe(spec).endswith("closed after 120 minutes if still open.")
    assert rules.compile_rule(spec)[1] == {"max_hold_min": 120.0}
    assert rules.grammar()["exit"]["max_hold_min"] == [15.0, 2880.0]
    plain = rules.validate(
        {"entry": ENTRY, "filters": [], "exit": {"stop_atr": 3, "target_atr": 6}}
    )
    assert rules.key(plain) != rules.key(spec) and "max_hold_min" not in plain["exit"]
    for bad in (5, 5000, "120", True):
        with pytest.raises(rules.RuleError):
            rules.validate(
                {"entry": ENTRY, "filters": [],
                 "exit": {"stop_atr": 3, "target_atr": 6, "max_hold_min": bad}}
            )  # fmt: skip


def test_the_daily_trend_uses_only_completed_days():
    f = {"type": "htf_trend", "minutes": 1440, "fast": 3, "slow": 10, "mode": "with"}
    spec = rules.validate(
        {"entry": ENTRY, "filters": [f], "exit": {"stop_atr": 3, "target_atr": 6}}
    )
    assert "only with the daily trend (3/10)" in rules.describe(spec)
    df = _frame(40)
    full = rules._column(df, spec["filters"][0])
    day = (df["time"] // 86400).to_numpy()
    assert (full[day < day[0] + 20] == -1).all()  # too few days to call a trend
    assert set(np.unique(full[day > day[0] + 30])) <= {0, 1} and len(np.unique(full)) == 3
    for d in np.unique(day):  # one value for a whole day: today's bars never move it
        assert len(np.unique(full[day == d])) == 1
    for cut in (7, 700, 5000):
        k = len(df) - cut
        assert np.array_equal(rules._column(df.iloc[:k].copy(), spec["filters"][0]), full[:k])
    # with the daily trend, every kept signal points the way of that trend
    got = rules.Composed(spec).signals(rules.prepare(df, spec)).side
    base = rules.Composed({**spec, "filters": []}).signals(df).side
    kept = got != 0
    assert 0 < kept.sum() < (base != 0).sum()
    assert ((got[kept] > 0) == (full[kept] == 1)).all()


def test_such_rules_go_to_paper_only_where_the_paper_ledger_can_follow():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    f = {"type": "htf_trend", "minutes": 1440, "fast": 8, "slow": 21, "mode": "with"}
    spec = rules.validate(
        {"entry": ENTRY, "filters": [f], "exit": {"stop_atr": 3, "target_atr": 6}}
    )
    idea = {"id": 1, "key": rules.key(spec), "spec": spec, "what": "x"}
    assert runner.to_paper(conn, idea, 1) is None  # refused before the database is touched
