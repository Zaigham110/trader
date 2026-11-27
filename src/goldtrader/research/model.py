"""A trained score for every bar: where is the price likely to go in the next hour? (D-093)

This is the one place the system is *trained* on its own history rather than told what to do.
A small boosted-tree model learns, from what the market looked like at a bar, how far the price
moved over the next HORIZON minutes (in ATR). Rules can then ask for the score to agree with
their signal (the `model` filter in the rule language).

The danger of a trained model is that it remembers the past it was fitted to. Two things keep
its scores honest:

  * walk-forward: the score of a bar comes from a model fitted only to bars that ended before
    that bar's block began. A model is refitted every BLOCK_DAYS on all earlier data whose
    outcome was already known by then. No bar is ever scored by a model that saw it, so the
    lab's gates judge the scores as they would have been available at the time.
  * no scores, no trade: bars before the first model (the first MIN_TRAIN_DAYS of history) have
    no score, and a rule with the model filter gives no signal there.

Block borders are fixed moments in time, not counted from the data, so adding newer bars never
changes an older score.
"""

from __future__ import annotations

from typing import Any

import numpy as np
import pandas as pd

from goldtrader.research import macro
from goldtrader.research.boost import Booster

HORIZON = 60  # minutes ahead the model is asked about
BLOCK_DAYS = 30  # a new model this often
MIN_TRAIN_DAYS = 60  # history needed before the first model
SAMPLE_EVERY = 5  # train on every 5th minute: neighbouring minutes say nearly the same thing
CLIP_SD = 3.0  # outcomes beyond this many standard deviations are cut back before fitting
MIN_TRAIN_ROWS = 3000
USE_MACRO = False  # whether the lab's score also sees the outside data of D-094

FEATURES = (
    "ret5", "ret15", "ret60", "ret240", "ret1440",
    "pos60", "pos240", "pos1440",
    "ema_gap", "ema_dist", "trend",
    "vol_pctile", "rv_pctile", "vol_ratio", "spread_atr",
    "hour_sin", "hour_cos", "weekday",
    "body15", "upper15", "lower15", "body60", "upper60", "lower60",
)  # fmt: skip


def features(df: pd.DataFrame, *, with_macro: bool = False) -> pd.DataFrame:
    """What the market looked like at each bar's close. Every column uses that bar and earlier
    ones only, and is in units that mean the same at any price level (ATR, shares, percentiles).
    `with_macro` adds the outside columns (dollar, real yields, positioning) of D-094."""
    mid, atr = df["mid_close"], df["atr"].where(df["atr"] > 0)
    out = pd.DataFrame(index=df.index)
    for n in (5, 15, 60, 240, 1440):
        out[f"ret{n}"] = (mid - mid.shift(n)) / atr / np.sqrt(n)
    for n in (60, 240, 1440):
        hi = df["mid_high"].rolling(n, min_periods=n).max()
        lo = df["mid_low"].rolling(n, min_periods=n).min()
        out[f"pos{n}"] = (mid - lo) / (hi - lo).where(hi > lo)
    out["ema_gap"] = (df["ema_fast"] - df["ema_slow"]) / atr
    out["ema_dist"] = (mid - df["ema_fast"]) / atr
    out["trend"] = df["trend_state"].astype(float)
    out["vol_pctile"] = df["atr_pctile"]
    out["rv_pctile"] = df["rv_pctile"]
    out["vol_ratio"] = df["atr"] / df["atr"].rolling(1440, min_periods=1440).mean()
    out["spread_atr"] = df["spread_close"] / atr
    hour = df["hour_utc"].astype(float) + (df["time"] % 3600) / 3600.0
    out["hour_sin"], out["hour_cos"] = np.sin(2 * np.pi * hour / 24), np.cos(2 * np.pi * hour / 24)
    out["weekday"] = ((df["time"] // 86400) + 3) % 7  # 0 = Monday
    for n in (15, 60):  # the candle of the last n minutes: body and wicks as shares of its range
        o = mid.shift(n)
        hi = df["mid_high"].rolling(n, min_periods=n).max()
        lo = df["mid_low"].rolling(n, min_periods=n).min()
        rng = (hi - lo).where(hi > lo)
        out[f"body{n}"] = (mid - o) / rng
        out[f"upper{n}"] = (hi - np.maximum(mid, o)) / rng
        out[f"lower{n}"] = (np.minimum(mid, o) - lo) / rng
    out = out[list(FEATURES)]
    return pd.concat([out, macro.columns(df)], axis=1) if with_macro else out


def outcome(df: pd.DataFrame, horizon: int = HORIZON) -> np.ndarray:
    """The move of the mid price over the next `horizon` bars, in ATR of the bar it starts at.
    NaN where those bars do not exist or span a market break."""
    mid = df["mid_close"].to_numpy(dtype=float)
    atr = df["atr"].to_numpy(dtype=float)
    t = df["time"].to_numpy(dtype=np.int64)
    y = np.full(len(df), np.nan)
    if len(df) > horizon:
        ahead = t[horizon:] - t[:-horizon]
        ok = (ahead <= horizon * 90) & (atr[:-horizon] > 0)
        with np.errstate(invalid="ignore", divide="ignore"):
            y[:-horizon] = np.where(ok, (mid[horizon:] - mid[:-horizon]) / atr[:-horizon], np.nan)
    return y


def walk_forward_scores(
    df: pd.DataFrame,
    *,
    horizon: int = HORIZON,
    block_days: int = BLOCK_DAYS,
    min_train_days: int = MIN_TRAIN_DAYS,
    n_trees: int = 120,
    min_train_rows: int = MIN_TRAIN_ROWS,
    with_macro: bool = False,
) -> np.ndarray:
    """One score per bar (the expected move over the next `horizon` minutes, in ATR; NaN where no
    model existed yet). See the module text for why this never looks ahead."""
    score = np.full(len(df), np.nan)
    if len(df) < 2000:
        return score
    x = features(df, with_macro=with_macro).to_numpy(dtype=float)
    y = outcome(df, horizon)
    t = df["time"].to_numpy(dtype=np.int64)
    known_at = np.full(len(df), np.iinfo(np.int64).max)
    known_at[:-horizon] = t[horizon:]  # when each bar's outcome became known
    usable = np.isfinite(x).all(axis=1)
    sample = usable & np.isfinite(y) & ((t // 60) % SAMPLE_EVERY == 0)
    block = block_days * 86400
    first = (int(t[0]) + min_train_days * 86400 + block - 1) // block * block
    for start in range(first, int(t[-1]) + 1, block):
        train = sample & (known_at < start)
        here = usable & (t >= start) & (t < start + block)
        if int(train.sum()) < min_train_rows or not here.any():
            continue
        yt = y[train]
        lim = CLIP_SD * float(yt.std())
        model = Booster(n_trees=n_trees, seed=start % 100_003).fit(x[train], np.clip(yt, -lim, lim))
        score[here] = model.predict(x[here])
    return score


_CACHE: dict[tuple[int, int, int, bool], np.ndarray] = {}


def scores(df: pd.DataFrame, with_macro: bool | None = None) -> np.ndarray:
    """`walk_forward_scores` with the standard settings, remembered per frame within a process."""
    if not len(df):
        return np.zeros(0)
    use = USE_MACRO if with_macro is None else with_macro
    k = (int(df["time"].iloc[0]), int(df["time"].iloc[-1]), len(df), use)
    if k not in _CACHE:
        for old in [c for c in _CACHE if c[:3] != k[:3]]:
            del _CACHE[old]  # one frame at a time is all a lab process ever holds
        _CACHE[k] = walk_forward_scores(df, with_macro=use)
    return _CACHE[k]


def report(
    df: pd.DataFrame, cuts: list[int] | None = None, with_macro: bool | None = None
) -> dict[str, Any]:
    """How good are the scores, judged only on bars the scoring model had never seen?
    Per period: the link between score and what happened next, and the average move after the
    most confident tenth of scores in each direction, before costs."""
    s = scores(df, with_macro)
    y = outcome(df)
    t = df["time"].to_numpy(dtype=np.int64)
    spread = (df["spread_close"] / df["atr"].where(df["atr"] > 0)).to_numpy(dtype=float)
    ok = np.isfinite(s) & np.isfinite(y) & ((t // 60) % SAMPLE_EVERY == 0)
    out: dict[str, Any] = {
        "bars_scored": int(np.isfinite(s).sum()),
        "first_scored": int(t[np.isfinite(s)][0]) if np.isfinite(s).any() else None,
        "horizon_minutes": HORIZON,
        "periods": [],
    }
    spans = [(int(t[0]), int(t[-1]) + 1)]
    if cuts:
        spans = [(cuts[i], cuts[i + 1]) for i in range(len(cuts) - 1)] + [(cuts[0], cuts[-1])]
    for lo, hi in spans:
        m = ok & (t >= lo) & (t < hi)
        if int(m.sum()) < 500:
            out["periods"].append({"from": lo, "to": hi, "n": int(m.sum())})
            continue
        sm, ym = s[m], y[m]
        top, bot = sm >= np.quantile(sm, 0.9), sm <= np.quantile(sm, 0.1)
        out["periods"].append(
            {
                "from": lo,
                "to": hi,
                "n": int(m.sum()),
                "corr": round(float(np.corrcoef(sm, ym)[0, 1]), 4),
                "same_sign": round(float((np.sign(sm) == np.sign(ym)).mean()), 4),
                "after_top_tenth": round(float(ym[top].mean()), 3),
                "after_bottom_tenth": round(float(ym[bot].mean()), 3),
                "after_any_bar": round(float(ym.mean()), 3),
                "spread_atr": round(float(np.nanmedian(spread[m])), 3),
            }
        )
    return out
