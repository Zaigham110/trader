"""The volume filter of the rule language (D-095): a signal is kept only when the candle that just
closed was busier than the candles before it, judged from completed candles only."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from goldtrader.data.features import add_features
from goldtrader.data.synthetic import generate_bars
from goldtrader.research import rules

EXIT = {"stop_atr": 3, "target_atr": 6}
ENTRY = {"type": "breakout", "minutes": 15, "lookback": 20}


def _frame(days: int = 8, seed: int = 3):
    start = datetime(2026, 9, 1, tzinfo=UTC)
    df = add_features(generate_bars(start, days, seed=seed, seconds=60))
    df["ticks"] = np.random.default_rng(seed).integers(5, 200, len(df))  # uneven activity
    return df


def _rule(min_ratio: float) -> dict:
    f = {"type": "volume", "minutes": 15, "bars": 10, "min_ratio": min_ratio}
    return rules.validate({"entry": ENTRY, "filters": [f], "exit": EXIT})


def test_the_volume_filter_keeps_only_signals_on_busy_candles():
    df = _frame()
    plain = rules.validate({"entry": ENTRY, "filters": [], "exit": EXIT})
    base = rules.Composed(plain).signals(df).side
    spec = _rule(1.0)
    assert "at least 1 times as busy as the 10 before it" in rules.describe(spec)
    got = rules.Composed(spec).signals(rules.prepare(df, spec)).side
    kept = got != 0
    assert 0 < kept.sum() < (base != 0).sum()
    assert (got[kept] == base[kept]).all()
    # the same answer with or without the prepared column
    assert np.array_equal(got, rules.Composed(spec).signals(df).side)
    # every kept signal sits on a candle with more ticks than the ten before it on average
    f = spec["filters"][0]
    ratio = rules._column(df, f)
    assert (ratio[kept] >= 1.0).all()
    bucket = (df["time"] // 900) * 900
    total = df["ticks"].groupby(bucket).sum()
    i = int(np.flatnonzero(kept)[0])
    assert (int(df["time"].iloc[i]) + 60) % 900 == 0  # a breakout fires on the completing minute
    pos = total.index.get_loc(bucket.iloc[i])
    assert np.isclose(ratio[i], total.iloc[pos] / total.iloc[pos - 10 : pos].mean())
    # a stricter bar keeps fewer, an impossible one keeps none
    strict = _rule(1.5)
    assert (rules.Composed(strict).signals(df).side != 0).sum() <= kept.sum()
    assert (rules.Composed(_rule(3.0)).signals(df).side != 0).sum() < kept.sum()
    assert rules.grammar()["filters"]["volume"] == {
        "minutes": [5, 240],
        "bars": [5, 50],
        "min_ratio": [0.5, 3.0],
    }


def test_the_volume_column_never_uses_a_candle_that_is_still_forming():
    df = _frame(days=5)
    f = {"type": "volume", "minutes": 15, "bars": 10, "min_ratio": 1.0}
    full = rules._column(df, f)
    for cut in (7, 500, 1234):  # cut inside a candle and on other borders
        k = len(df) - cut
        assert np.allclose(rules._column(df.iloc[:k].copy(), f), full[:k]), cut
    # more ticks in the minutes after a bar change nothing at or before it
    later = df.copy()
    k = len(df) // 2
    later.loc[later.index[k + 1 :], "ticks"] = later["ticks"].iloc[k + 1 :] * 5
    assert np.allclose(rules._column(later, f)[: k + 1], full[: k + 1])
    assert not np.allclose(rules._column(later, f)[k + 1 :], full[k + 1 :])
