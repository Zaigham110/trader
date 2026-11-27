"""Outside data for the trained score (D-094): values are stored with the moment they became
known, and a bar's columns never use anything known later."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime

import numpy as np

from goldtrader.data.features import add_features
from goldtrader.data.synthetic import generate_bars
from goldtrader.research import macro, model

DAY = 86400


def _frame(days: int = 8, seed: int = 3):
    start = datetime(2026, 9, 1, tzinfo=UTC)
    return add_features(generate_bars(start, days, seed=seed, seconds=60))


def _ts(y: int, m: int, d: int) -> int:
    return int(datetime(y, m, d, tzinfo=UTC).timestamp())


def _fill(path, df, seed: int = 1) -> sqlite3.Connection:
    """A history database with a EURUSD minute for every bar, daily yields and weekly reports."""
    conn = sqlite3.connect(path)
    rng = np.random.default_rng(seed)
    t = df["time"].to_numpy(dtype=np.int64)
    eur = 1.1 * np.exp(np.cumsum(rng.normal(0, 1e-4, len(t))))
    macro._store(conn, "eurusd", list(zip((t + 60).tolist(), eur.tolist(), strict=True)))
    first = int(t[0]) // DAY * DAY
    days = [first + k * DAY for k in range(-40, 12)]
    macro._store(conn, "ry10", [(d, 2.0 + 0.01 * k) for k, d in enumerate(days)])
    weeks = [first + k * 7 * DAY for k in range(-40, 3)]
    macro._store(conn, "cot_mm", [(w, 0.2 + 0.01 * (k % 5)) for k, w in enumerate(weeks)])
    macro._store(conn, "cot_oi", [(w, 400000.0 + 1000 * k) for k, w in enumerate(weeks)])
    return conn


def test_each_file_is_stored_with_the_moment_it_became_known(tmp_path):
    conn = sqlite3.connect(tmp_path / "h.sqlite")
    y = tmp_path / "real_yield_2026.csv"
    y.write_text(
        'Date,"5 YR","7 YR","10 YR","20 YR","30 YR"\n'
        "11/25/2026,2.52,2.61,2.73,2.98,3.13\n11/24/2026,2.50,2.60,2.70,2.95,3.10\n",
        encoding="utf-8",
    )
    r = macro.import_path(conn, y)
    assert r["added"] == 2 and "refused" not in r
    t, v = macro._series(conn, "ry10")
    assert t.tolist() == [_ts(2026, 11, 25), _ts(2026, 11, 26)]  # the day after each date
    assert v.tolist() == [2.70, 2.73]
    assert macro.import_path(conn, y)["added"] == 0  # stored values are never replaced

    head = (
        "Market_and_Exchange_Names,Report_Date_as_YYYY-MM-DD,CFTC_Contract_Market_Code,"
        "Open_Interest_All,M_Money_Positions_Long_All,M_Money_Positions_Short_All\n"
    )
    c = tmp_path / "fut_disagg_txt_2026.txt"
    c.write_text(
        head
        + "GOLD - COMMODITY EXCHANGE INC.,2026-11-17,088691,  400000,  120000,   20000\n"
        + "SILVER - COMMODITY EXCHANGE INC.,2026-11-17,084691,  150000,   40000,   10000\n",
        encoding="latin-1",
    )
    r = macro.import_path(conn, c)
    assert r["rows"] == 1 and r["added"] == 2  # gold only: its position and its open interest
    t, v = macro._series(conn, "cot_mm")
    assert t.tolist() == [_ts(2026, 11, 23)]  # the Monday after the Tuesday report
    assert np.isclose(v[0], 0.25)
    assert macro._series(conn, "cot_oi")[1].tolist() == [400000.0]

    bad = tmp_path / "notes.csv"
    bad.write_text("a,b\n1,2\n", encoding="utf-8")
    assert "refused" in macro.import_path(conn, bad)
    assert set(macro.coverage(conn)) == {"ry10", "cot_mm", "cot_oi"}


def test_columns_use_only_what_was_known_by_the_bar_close(tmp_path):
    df = _frame()
    path = tmp_path / "h.sqlite"
    conn = _fill(path, df)
    conn.close()
    full = macro.columns(df, str(path))
    assert list(full.columns) == list(macro.FEATURES)
    assert np.isfinite(full.to_numpy()).all()
    late = full.iloc[len(df) // 2 :]
    assert (late.abs().sum() > 0).all()  # every column carries something
    # dropping the newest bars changes nothing before them
    k = len(df) - 1234
    assert np.allclose(macro.columns(df.iloc[:k].copy(), str(path)).to_numpy(), full.iloc[:k])
    # a value that becomes known later changes no earlier bar, only later ones
    t = df["time"].to_numpy(dtype=np.int64)
    border = int(t[len(df) // 2]) + 60
    conn = sqlite3.connect(path)
    macro._store(conn, "ry10", [(border + 1, 9.0)])
    macro._store(conn, "cot_mm", [(border + 1, 0.9)])
    macro._store(conn, "cot_oi", [(border + 1, 900000.0)])
    conn.close()
    changed = macro.columns(df, str(path))
    before = t + 60 <= border
    assert np.allclose(changed[before].to_numpy(), full[before].to_numpy())
    assert not np.allclose(changed[~before].to_numpy(), full[~before].to_numpy())


def test_a_bar_without_outside_data_gets_zeros_not_a_missing_score(tmp_path):
    df = _frame(days=4)
    assert (macro.columns(df, str(tmp_path / "absent.sqlite")) == 0).all().all()
    assert (macro.columns(df, None) == 0).all().all()
    # a EURUSD price that stopped arriving is not carried forward
    path = tmp_path / "h.sqlite"
    conn = _fill(path, df)
    cut = int(df["time"].iloc[len(df) // 2])
    conn.execute("DELETE FROM macro_series WHERE name='eurusd' AND known_s > ?", (cut,))
    conn.commit()
    conn.close()
    cols = macro.columns(df, str(path))
    stale = df["time"].to_numpy() > cut + macro.EUR_STALE_S
    assert (cols.loc[stale, ["eur_ret60", "eur_ret240", "eur_ret1440"]] == 0).all().all()


def test_the_model_takes_the_outside_columns_only_when_asked(tmp_path, monkeypatch):
    df = _frame(days=16)
    path = tmp_path / "h.sqlite"
    _fill(path, df).close()
    monkeypatch.setattr(macro, "SOURCE", str(path))
    assert list(model.features(df).columns) == list(model.FEATURES)
    both = model.features(df, with_macro=True)
    assert list(both.columns) == list(model.FEATURES) + list(macro.FEATURES)
    kw = {"block_days": 2, "min_train_days": 4, "n_trees": 15, "min_train_rows": 300}
    plain = model.walk_forward_scores(df, **kw)
    with_outside = model.walk_forward_scores(df, with_macro=True, **kw)
    assert np.isfinite(with_outside).sum() == np.isfinite(plain).sum() > 1000
    # the outside columns do reach the model: one that gives the answer away is picked up
    y = model.outcome(df)
    real = macro.columns

    def giveaway(frame, db=None):
        cols = real(frame, db)
        cols["eur_ret60"] = np.nan_to_num(model.outcome(frame))
        return cols

    monkeypatch.setattr(macro, "columns", giveaway)
    told = model.walk_forward_scores(df, with_macro=True, **kw)
    ok = np.isfinite(told) & np.isfinite(plain) & np.isfinite(y)
    assert np.corrcoef(told[ok], y[ok])[0, 1] > np.corrcoef(plain[ok], y[ok])[0, 1] + 0.3
