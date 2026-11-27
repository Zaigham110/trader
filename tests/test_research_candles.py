"""Candle patterns in the research lab (D-092): the shapes are found where they are drawn, nothing
looks ahead, and the rule language accepts only the named patterns."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np
import pytest

from goldtrader.data.features import add_features
from goldtrader.data.synthetic import generate_bars
from goldtrader.research import candles, rules

EXIT = {"stop_atr": 3, "target_atr": 6}


def _frame(days: int = 16, seed: int = 3):
    start = datetime(2026, 9, 1, tzinfo=UTC)
    return add_features(generate_bars(start, days, seed=seed, seconds=60))


def _with_tail(tail: list[tuple[float, float, float, float]]):
    """25 plain candles (open 100, close 100.4, range 1) and then `tail`, as o/h/l/c arrays."""
    base = [(100.0, 100.7, 99.7, 100.4)] * 25
    a = np.array(base + tail, dtype=float)
    return a[:, 0], a[:, 1], a[:, 2], a[:, 3]


@pytest.mark.parametrize(
    ("pattern", "tail", "want"),
    [
        # a down candle, then an up candle whose body covers it
        ("engulfing", [(100.4, 100.5, 99.8, 99.9), (99.8, 101.0, 99.7, 100.9)], 1),
        ("engulfing", [(100.0, 100.6, 99.9, 100.5), (100.6, 100.7, 99.4, 99.5)], -1),
        # a long lower wick: opened and closed near the top after a deep dip
        ("pin_bar", [(100.0, 100.1, 98.9, 100.05)], 1),
        ("pin_bar", [(100.0, 101.1, 99.9, 99.95)], -1),
        # mother candle, a candle inside it, then a close above the mother's high
        ("inside_break", [(100, 101, 99, 100.5), (100.4, 100.8, 99.5, 100.2), (100.2, 101.6, 100.1, 101.5)], 1),
        ("inside_break", [(100, 101, 99, 100.5), (100.4, 100.8, 99.5, 100.2), (100.2, 100.3, 98.4, 98.5)], -1),
        # three strong candles down, each closing lower
        ("three_bars", [(100, 100.1, 99.1, 99.2), (99.2, 99.3, 98.3, 98.4), (98.4, 98.5, 97.5, 97.6)], -1),
        # strong down, small, strong up closing above the first one's middle
        ("star", [(101, 101.1, 99.4, 99.5), (99.5, 99.7, 99.3, 99.45), (99.5, 100.9, 99.4, 100.8)], 1),
    ],
)  # fmt: skip
def test_each_pattern_is_found_where_it_is_drawn(pattern, tail, want):
    o, h, lo, c = _with_tail(tail)
    side = candles.pattern_side(o, h, lo, c, pattern)
    assert side[-1] == want
    assert (side[:25] == 0).all()  # the plain candles before it give nothing


def test_swing_keeps_a_reversal_only_at_the_extreme():
    pin = (100.0, 100.1, 98.9, 100.05)
    o, h, lo, c = _with_tail([pin])
    assert candles.pattern_side(o, h, lo, c, "pin_bar", swing=10)[-1] == 1  # the lowest low of 10
    # the same pin, but a lower low three candles earlier: no longer at the extreme
    o, h, lo, c = _with_tail([(100.0, 100.3, 98.0, 100.2), (100, 100.7, 99.7, 100.4), pin])
    assert candles.pattern_side(o, h, lo, c, "pin_bar", swing=10)[-1] == 0
    assert candles.pattern_side(o, h, lo, c, "pin_bar", swing=0)[-1] == 1


def test_candles_are_built_from_completed_groups_only():
    df = _frame(days=2)
    df = df.iloc[: len(df) - 7]  # the last 15-minute group is left unfinished
    last, k = candles.candles(df, 15)
    t = df["time"].to_numpy()
    # the group still forming at the end gives no candle (one cut short by a market break does)
    assert t[-1] // 900 not in set(t[last] // 900) and last[-1] < len(df) - 1
    i = len(last) - 1
    rows = df[(df["time"] // 900) == (t[last[i]] // 900)]
    mid = lambda col: (rows[f"bid_{col}"] + rows[f"ask_{col}"]) / 2  # noqa: E731
    assert k["o"][i] == pytest.approx(mid("open").iloc[0])
    assert k["h"][i] == pytest.approx(mid("high").max())
    assert k["l"][i] == pytest.approx(mid("low").min())
    assert k["c"][i] == pytest.approx(mid("close").iloc[-1])
    assert len(k["h"]) == len(last) == len(k["o"])


@pytest.mark.parametrize("pattern", candles.PATTERNS)
def test_candle_signals_never_look_ahead(pattern):
    df = _frame()
    spec = rules.validate(
        {"entry": {"type": "candle", "pattern": pattern, "minutes": 5, "swing": 5}, "filters": [],
         "exit": EXIT}
    )  # fmt: skip
    got = rules.Composed(spec).signals(df).side
    assert (got != 0).sum() > 5, pattern
    assert set(np.unique(got)) <= {-1, 0, 1}
    for cut in (2000, 2003, 4111):  # also cuts in the middle of a candle
        k = len(df) - cut
        early = rules.Composed(spec).signals(df.iloc[:k].copy()).side
        assert (early == got[:k]).all(), (pattern, cut)


def test_the_rule_language_takes_only_named_patterns():
    ok = rules.validate(
        {"entry": {"type": "candle", "pattern": "pin_bar", "minutes": 60, "swing": 20},
         "filters": [], "exit": EXIT}
    )  # fmt: skip
    assert ok["entry"] == {"type": "candle", "pattern": "pin_bar", "minutes": 60, "swing": 20}
    words = rules.describe(ok)
    assert "pin bar" in words and "60-minute candles" in words and "last 20 candles" in words
    assert rules.grammar()["entry"]["candle"]["pattern"] == list(candles.PATTERNS)
    for bad in ({"type": "candle", "minutes": 15}, {"type": "candle", "pattern": "doji_magic"}):
        with pytest.raises(rules.RuleError, match="pattern"):
            rules.validate({"entry": bad, "filters": [], "exit": EXIT})
    with pytest.raises(rules.RuleError, match="does not take|settings"):  # not on other entries
        rules.validate(
            {"entry": {"type": "breakout", "pattern": "pin_bar"}, "filters": [], "exit": EXIT}
        )


def test_the_research_agent_can_propose_a_candle_rule():
    from goldtrader.bots import lab_agent

    doc = {
        "entry": {"type": "candle", "settings": [{"name": "minutes", "value": 60}],
                  "pattern": "engulfing"},
        "filters": [],
        "exit": {"stop_atr": 3, "target_atr": 6, "settings": [], "use_target": True,
                 "on_opposite": "hold"},
        "rationale": "An engulfing hour after a slide shows sellers were absorbed.",
        "expectation": "Positive in all three periods; a loss in trends disproves it.",
    }  # fmt: skip
    rule = rules.validate(lab_agent.to_rule(lab_agent.LabIdea.model_validate(doc)), 6.0)
    assert rule["entry"] == {"type": "candle", "pattern": "engulfing", "minutes": 60}
    doc["entry"]["pattern"] = "hammer_of_gold"
    with pytest.raises(Exception):  # noqa: B017 - the output format refuses an unknown pattern
        lab_agent.LabIdea.model_validate(doc)
