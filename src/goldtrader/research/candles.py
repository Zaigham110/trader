"""Candle patterns as lab entries (D-092): are the textbook shapes worth anything on gold?

Each pattern is read on N-minute candles built from *completed* groups of 1-minute bars (mid
prices), and its signal appears on the 1-minute bar that completes the last candle of the pattern,
so nothing looks ahead. The shape thresholds are fixed constants here, not settings: every setting
is one more thing a search can fit to noise, and the textbook definitions are what is being tested.

    engulfing     a candle whose body covers the previous, opposite candle's body
    pin_bar       a long wick on one side (hammer / shooting star): price was rejected there
    inside_break  a candle inside the one before it, then a close beyond that earlier candle
    three_bars    three candles in a row the same way, each closing beyond the last
    star          a strong candle, a small one, then a strong candle back the other way

`swing` asks that a reversal pattern (engulfing, pin_bar, star) comes at an extreme: its low is the
lowest of the last `swing` candles for a buy, its high the highest for a sell. 0 means anywhere.
For the two continuation patterns `swing` is not used.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from goldtrader.backtest.strategies import SignalFrame

PATTERNS = ("engulfing", "pin_bar", "inside_break", "three_bars", "star")
REVERSALS = ("engulfing", "pin_bar", "star")

PIN_WICK_SHARE = 0.6  # the long wick is at least this share of the candle's range
PIN_OTHER_WICK = 0.25  # and the opposite wick at most this share
STRONG_BODY = 0.5  # a "strong" candle: body at least half its range
SMALL_BODY = 0.3  # a "small" candle: body at most this share of the average range
MIN_RANGE = 0.5  # candles smaller than this share of the average range are ignored
AVG_BARS = 20  # candles in that average


def candles(df: pd.DataFrame, minutes: int) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """(index of the 1-minute bar completing each candle, its mid open/high/low/close).
    The final group counts only if it is complete."""
    span = int(minutes) * 60
    t = df["time"].to_numpy(dtype=np.int64)
    empty = np.zeros(0)
    if len(t) < 2 or span < 60:
        return np.zeros(0, dtype=np.int64), dict.fromkeys(("o", "h", "l", "c"), empty)
    bucket = t // span
    last = np.nonzero(bucket[1:] != bucket[:-1])[0]
    first = np.concatenate(([0], last + 1))
    if (t[-1] + 60) % span == 0:
        last = np.append(last, len(t) - 1)
    # `first` may hold one more start than `last`: the group still forming, which is left out
    mid = {
        k: (df[f"bid_{k}"].to_numpy(dtype=float) + df[f"ask_{k}"].to_numpy(dtype=float)) / 2.0
        for k in ("open", "high", "low", "close")
    }
    if not len(last):
        return last, dict.fromkeys(("o", "h", "l", "c"), empty)
    return last, {
        "o": mid["open"][first[: len(last)]],
        "h": np.maximum.reduceat(mid["high"], first)[: len(last)],
        "l": np.minimum.reduceat(mid["low"], first)[: len(last)],
        "c": mid["close"][last],
    }


def _prev(a: np.ndarray, k: int = 1) -> np.ndarray:
    out = np.full(len(a), np.nan)
    out[k:] = a[:-k]
    return out


def pattern_side(o: np.ndarray, h: np.ndarray, lo: np.ndarray, c: np.ndarray, pattern: str,
                 swing: int = 0) -> np.ndarray:  # fmt: skip
    """+1 (buy), -1 (sell) or 0 per candle; each value uses that candle and earlier ones only."""
    n = len(c)
    side = np.zeros(n, dtype=np.int8)
    if n < AVG_BARS + 3:
        return side
    rng = h - lo
    body = np.abs(c - o)
    avg = pd.Series(rng).rolling(AVG_BARS, min_periods=AVG_BARS).mean().shift(1).to_numpy()
    with np.errstate(invalid="ignore", divide="ignore"):
        big = rng >= MIN_RANGE * avg
        up, down = c > o, c < o
        o1, c1, h1, l1 = _prev(o), _prev(c), _prev(h), _prev(lo)
        if pattern == "engulfing":
            cover_up = up & (c1 < o1) & (o <= c1) & (c >= o1) & (body > np.abs(c1 - o1))
            cover_dn = down & (c1 > o1) & (o >= c1) & (c <= o1) & (body > np.abs(c1 - o1))
            buy, sell = cover_up & big, cover_dn & big
        elif pattern == "pin_bar":
            lower = np.minimum(o, c) - lo
            upper = h - np.maximum(o, c)
            share_lo, share_up = lower / rng, upper / rng
            buy = big & (share_lo >= PIN_WICK_SHARE) & (share_up <= PIN_OTHER_WICK)
            sell = big & (share_up >= PIN_WICK_SHARE) & (share_lo <= PIN_OTHER_WICK)
        elif pattern == "inside_break":
            h2, l2 = _prev(h, 2), _prev(lo, 2)
            inside = (h1 <= h2) & (l1 >= l2)  # the candle before was inside its own predecessor
            buy, sell = inside & (c > h2), inside & (c < l2)
        elif pattern == "three_bars":
            o2, c2 = _prev(o, 2), _prev(c, 2)
            strong = body >= STRONG_BODY * rng
            s1, s2 = _prev(strong.astype(float)) == 1, _prev(strong.astype(float), 2) == 1
            buy = up & (c1 > o1) & (c2 > o2) & (c > c1) & (c1 > c2) & strong & s1 & s2
            sell = down & (c1 < o1) & (c2 < o2) & (c < c1) & (c1 < c2) & strong & s1 & s2
            # only the first candle that completes a run, not every candle of a long run
            first_buy, first_sell = (
                buy & ~(_prev(buy.astype(float)) == 1),
                sell & ~(_prev(sell.astype(float)) == 1),
            )
            buy, sell = first_buy, first_sell
        elif pattern == "star":
            o2, c2, h2, l2 = _prev(o, 2), _prev(c, 2), _prev(h, 2), _prev(lo, 2)
            strong0 = body >= STRONG_BODY * rng
            strong2 = np.abs(c2 - o2) >= STRONG_BODY * (h2 - l2)
            small1 = np.abs(c1 - o1) <= SMALL_BODY * avg
            half2 = (o2 + c2) / 2.0
            buy = (c2 < o2) & strong2 & small1 & up & strong0 & (c > half2) & big
            sell = (c2 > o2) & strong2 & small1 & down & strong0 & (c < half2) & big
        else:
            raise ValueError(f"unknown candle pattern {pattern!r}")
        if swing > 0 and pattern in REVERSALS:
            k = 3 if pattern == "star" else 2 if pattern == "engulfing" else 1
            low_k = pd.Series(lo).rolling(k, min_periods=k).min().to_numpy()
            high_k = pd.Series(h).rolling(k, min_periods=k).max().to_numpy()
            low_n = pd.Series(lo).rolling(swing, min_periods=swing).min().to_numpy()
            high_n = pd.Series(h).rolling(swing, min_periods=swing).max().to_numpy()
            buy, sell = buy & (low_k <= low_n), sell & (high_k >= high_n)
    side[np.nan_to_num(buy, nan=0).astype(bool)] = 1
    side[np.nan_to_num(sell, nan=0).astype(bool)] = -1
    return side


@dataclass(frozen=True)
class CandlePattern:
    """A candle pattern on N-minute bars, as a strategy the backtester can run. Research only:
    it is not in `build_strategy`, so no live or paper bundle can be made from it except through
    the lab's own rules."""

    id: str = "candle_v1"
    kind: str = "candle"
    minutes: int = 15
    pattern: str = "engulfing"
    swing: int = 0
    stop_atr: float = 3.0
    target_atr: float = 6.0

    def signals(self, df: pd.DataFrame) -> SignalFrame:
        side = np.zeros(len(df), dtype=np.int8)
        last, k = candles(df, self.minutes)
        if len(last):
            s = pattern_side(k["o"], k["h"], k["l"], k["c"], self.pattern, int(self.swing))
            side[last[s != 0]] = s[s != 0]
        return SignalFrame(side, self.stop_atr, self.target_atr)
