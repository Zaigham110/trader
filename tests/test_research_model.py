"""The trained score of the research lab (D-093): the model can learn, its scores never use the
future, and a rule that asks for the score trades only where a score exists."""

from __future__ import annotations

from datetime import UTC, datetime

import numpy as np

from goldtrader.data.features import add_features
from goldtrader.data.synthetic import generate_bars
from goldtrader.research import model, rules
from goldtrader.research.boost import Booster

EXIT = {"stop_atr": 3, "target_atr": 6}


def _frame(days: int = 16, seed: int = 3):
    start = datetime(2026, 9, 1, tzinfo=UTC)
    return add_features(generate_bars(start, days, seed=seed, seconds=60))


def test_the_booster_learns_a_rule_that_no_straight_line_can():
    rng = np.random.default_rng(0)
    x = rng.normal(size=(6000, 4))
    y = np.where((x[:, 0] > 0) ^ (x[:, 1] > 0), 1.0, -1.0) + rng.normal(0, 0.3, 6000)
    m = Booster(n_trees=150, min_leaf=50, l2=5.0).fit(x[:4000], y[:4000])
    pred = m.predict(x[4000:])
    assert np.corrcoef(pred, y[4000:])[0, 1] > 0.8  # unseen rows
    assert abs(np.corrcoef(x[4000:, 0], y[4000:])[0, 1]) < 0.1  # a line sees nothing here
    again = Booster(n_trees=150, min_leaf=50, l2=5.0).fit(x[:4000], y[:4000]).predict(x[4000:])
    assert np.array_equal(pred, again)  # the same data gives the same model
    # pure noise must not be turned into confident predictions
    noise = Booster().fit(x[:4000], rng.normal(size=4000)).predict(x[4000:])
    assert noise.std() < 0.15


def test_features_and_outcome_keep_to_their_side_of_now():
    df = _frame(days=6)
    f = model.features(df)
    assert list(f.columns) == list(model.FEATURES)
    k = len(df) - 700
    early = model.features(df.iloc[:k].copy())
    a, b = f.iloc[:k].to_numpy(), early.to_numpy()
    assert np.array_equal(np.isnan(a), np.isnan(b)) and np.allclose(a, b, equal_nan=True)
    y = model.outcome(df, 60)
    assert np.isnan(y[-60:]).all()  # the last hour's outcome is not known yet
    i = 3000
    want = (df["mid_close"].iloc[i + 60] - df["mid_close"].iloc[i]) / df["atr"].iloc[i]
    if df["time"].iloc[i + 60] - df["time"].iloc[i] <= 5400:
        assert np.isclose(y[i], want)


def test_scores_come_only_from_models_fitted_to_earlier_bars():
    df = _frame(days=16)
    kw = {"block_days": 2, "min_train_days": 4, "n_trees": 15, "min_train_rows": 300}
    full = model.walk_forward_scores(df, **kw)
    t = df["time"].to_numpy()
    scored = np.isfinite(full)
    assert scored.sum() > 5000
    assert t[scored][0] - t[0] >= 4 * 86400  # nothing before the first model could exist
    # dropping the newest bars changes no older score: the future was never used
    for cut in (1500, 4321):
        k = len(df) - cut
        early = model.walk_forward_scores(df.iloc[:k].copy(), **kw)
        assert np.allclose(early, full[:k], equal_nan=True), cut
    # changing prices *after* a block began cannot change that block's model
    block = 2 * 86400
    border = (int(t[len(df) // 2]) // block) * block
    later = df.copy()
    hit = later["time"] >= border + 3600
    for col in ("bid_close", "ask_close", "mid_close"):
        later.loc[hit, col] = later.loc[hit, col] * 1.01
    changed = model.walk_forward_scores(later, **kw)
    same = (t >= border) & (t < border + 3600) | (t < border)
    assert np.allclose(changed[same], full[same], equal_nan=True)


def test_a_rule_with_the_model_filter_trades_only_where_a_score_agrees(monkeypatch):
    df = _frame(days=8)
    plain = rules.validate({"entry": {"type": "trend_flip"}, "filters": [], "exit": EXIT})
    base = rules.Composed(plain).signals(df).side
    fake = np.full(len(df), np.nan)
    half = len(df) // 2
    fake[half:] = np.where(np.arange(len(df) - half) % 2 == 0, 0.4, -0.4)
    monkeypatch.setattr(model, "scores", lambda _df: fake[: len(_df)])
    spec = rules.validate({**plain, "filters": [{"type": "model", "min_score": 0.25}]})
    assert "trained score" in rules.describe(spec) and "0.25 ATR" in rules.describe(spec)
    got = rules.Composed(spec).signals(rules.prepare(df, spec)).side
    assert (got[:half] == 0).all()  # no score yet, no trade
    kept = got != 0
    assert 0 < kept.sum() < (base != 0).sum()
    assert (got[kept] == base[kept]).all() and (np.sign(fake[kept]) == got[kept]).all()
    strict = rules.validate({**plain, "filters": [{"type": "model", "min_score": 0.5}]})
    assert (rules.Composed(strict).signals(rules.prepare(df, strict)).side == 0).all()
    assert rules.grammar()["filters"]["model"] == {"min_score": [0.0, 3.0]}


def test_a_rule_using_the_score_is_not_sent_to_paper():
    from goldtrader.db import connect, migrate
    from goldtrader.research import runner

    conn = connect(":memory:")
    migrate(conn)
    spec = rules.validate(
        {"entry": {"type": "trend_flip"}, "filters": [{"type": "model", "min_score": 0}],
         "exit": EXIT}
    )  # fmt: skip
    idea = {"id": 1, "key": rules.key(spec), "spec": spec, "what": rules.describe(spec)}
    assert runner.to_paper(conn, idea, 1) is None
    assert conn.execute("SELECT COUNT(*) FROM paper_candidates").fetchone()[0] == 0
