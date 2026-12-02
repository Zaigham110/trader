"""The owner's five trading guides (Drive folder "Trading training", 2026-12-02) as code.

Each guide is written down once, before any result was seen, with the plainest reading of its
checklist, and is not tuned afterwards: a rule fitted to the result would prove nothing. Where a
guide leaves a number open ("a clear level", "just outside the line") the choice is stated here.

Common to all: signals are read on closed 5-minute or 1-hour candles made from the 1-minute
history; the entry is the next minute's open (ask for a buy, bid for a sell); the stop is where
the guide puts it plus a quarter of the 5-minute average range; the target is 2 times the risk
(the guides ask for "at least 1:2"); a trade still open after 8 hours is closed at the price; one
trade at a time per guide; a stop tighter than 3 spreads is not taken. A stop is filled at its own
price even through a gap, which flatters every result a little.

- **retest**: two 1-hour swing lows at one level (support that held twice), a 1-hour close below
  it, then within 24 hours a 5-minute candle that reaches the level again and closes back under
  it, red: sell, stop above the level. Mirrored for a broken resistance.
- **box**: yesterday's high, low and middle. A 5-minute candle that touches yesterday's low,
  closes back above it, green, in the lower half: buy, stop below. Mirrored at the high.
- **ny10**: 10:00 New York (20:30 India in winter). Direction from the daily chart. For a buy: the
  hour before is the small range; price drops under it (the shake-out); then three 5-minute
  candles leave a gap upward; buy when price comes back to the gap, stop under the shake-out.
- **three_tf**: daily direction (yesterday made a higher high and a higher low), a 1-hour swing
  low as support, a strong green 5-minute candle off it, no 1-hour swing high inside the target.
- **volume**: a 1-hour close above the highest high of the last 24 hours, with the daily
  direction; "confirmed" when that hour's tick count is above the average of the 10 before it.
  The guide's claim is that the confirmed ones do better, so both are reported.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace as NS
from typing import Any

import numpy as np

TARGET_R = 2.0
HOLD = 480
PAD = 0.25  # of the 5-minute average range, added to every stop
PIVOT = 3  # a 1-hour swing low: the lowest low of 3 hours each side


# ----------------------------------------------------------------------------- data
def minute(df: Any) -> NS:
    g = lambda k: df[k].to_numpy(dtype="float64")  # noqa: E731
    return NS(
        t=df["time"].to_numpy(dtype="int64"),
        bo=g("bid_open"),
        bh=g("bid_high"),
        bl=g("bid_low"),
        bc=g("bid_close"),
        ao=g("ask_open"),
        ah=g("ask_high"),
        al=g("ask_low"),
        ac=g("ask_close"),
        v=g("ticks"),
    )


def bars(m: NS, seconds: int) -> NS:
    """Bid candles of `seconds` from the minutes; `end` is the index of each one's last minute."""
    key = m.t // seconds
    starts = np.concatenate([[0], np.flatnonzero(np.diff(key)) + 1])
    ends = np.concatenate([starts[1:] - 1, [len(key) - 1]])
    h = np.maximum.reduceat(m.bh, starts)
    lo = np.minimum.reduceat(m.bl, starts)
    rng = h - lo
    c = np.cumsum(np.concatenate([[0.0], rng]))
    atr = np.full(len(rng), np.nan)
    atr[13:] = (c[14:] - c[:-14]) / 14
    return NS(
        t=key[starts] * seconds,
        o=m.bo[starts],
        h=h,
        l=lo,
        c=m.bc[ends],
        v=np.add.reduceat(m.v, starts),
        end=ends,
        atr=atr,
    )


def frames(m: NS) -> NS:
    b5, b60, bd = bars(m, 300), bars(m, 3600), bars(m, 86400)
    n = len(bd.t)
    up, down = np.zeros(n, bool), np.zeros(n, bool)  # the direction for day d, from d-1 and d-2
    up[2:] = (bd.h[1:-1] > bd.h[:-2]) & (bd.l[1:-1] > bd.l[:-2])
    down[2:] = (bd.h[1:-1] < bd.h[:-2]) & (bd.l[1:-1] < bd.l[:-2])
    k = len(b60.t)
    plow, phigh = np.zeros(k, bool), np.zeros(k, bool)
    for j in range(PIVOT, k - PIVOT):
        plow[j] = b60.l[j] == b60.l[j - PIVOT : j + PIVOT + 1].min()
        phigh[j] = b60.h[j] == b60.h[j - PIVOT : j + PIVOT + 1].max()
    return NS(
        m=m,
        b5=b5,
        b60=b60,
        bd=bd,
        up=up,
        down=down,
        plow=plow,
        phigh=phigh,
        day5=np.searchsorted(bd.t, b5.t, "right") - 1,
        day60=np.searchsorted(bd.t, b60.t, "right") - 1,
        first5=np.searchsorted(b5.t, b60.t, "left"),  # first 5-minute candle of each hour
    )


# ----------------------------------------------------------------------------- the trades
def simulate(m: NS, signals: list[tuple[int, int, float]], target_r: float = TARGET_R) -> list:
    """signals: (index of the minute the signal closed on, +1 buy / -1 sell, stop price).
    Returns (entry index, R). The stop wins when both are inside one minute."""
    out: list[tuple[int, float]] = []
    busy, n = -1, len(m.t)
    for i, side, stop in sorted(signals):
        e = i + 1
        if e >= n or e <= busy or m.t[e] - m.t[i] > 300:
            continue
        entry = m.ao[e] if side > 0 else m.bo[e]
        risk = (entry - stop) * side
        if not risk > 3 * (m.ao[e] - m.bo[e]):
            continue
        end = min(n, e + HOLD)
        tgt = entry + side * target_r * risk
        if side > 0:
            hs, ht = m.bl[e:end] <= stop, m.bh[e:end] >= tgt
        else:
            hs, ht = m.ah[e:end] >= stop, m.al[e:end] <= tgt
        js = int(hs.argmax()) if hs.any() else 10**9
        jt = int(ht.argmax()) if ht.any() else 10**9
        if js <= jt and js < 10**9:
            r, j = -1.0, js
        elif jt < 10**9:
            r, j = target_r, jt
        else:
            j = end - e - 1
            px = m.bc[e + j] if side > 0 else m.ac[e + j]
            r = (px - entry) * side / risk
        out.append((e, float(r)))
        busy = e + j
    return out


# ----------------------------------------------------------------------------- the guides
def _roll(x: np.ndarray, fn: Any) -> np.ndarray:
    """fn over each candle and the two before it."""
    y = x.copy()
    y[1:] = fn(y[1:], x[:-1])
    y[2:] = fn(y[2:], x[:-2])
    return y


def box(f: NS) -> list:
    b, d = f.b5, f.day5
    ok = (d >= 1) & np.isfinite(b.atr)
    hi, lo = f.bd.h[np.maximum(d - 1, 0)], f.bd.l[np.maximum(d - 1, 0)]
    mid = (hi + lo) / 2
    long = ok & (b.l <= lo) & (b.c > lo) & (b.c > b.o) & (b.c < mid)
    short = ok & (b.h >= hi) & (b.c < hi) & (b.c < b.o) & (b.c > mid)
    sl = _roll(b.l, np.minimum) - PAD * b.atr
    sh = _roll(b.h, np.maximum) + PAD * b.atr
    return [(int(b.end[i]), 1, float(sl[i])) for i in np.flatnonzero(long)] + [
        (int(b.end[i]), -1, float(sh[i])) for i in np.flatnonzero(short)
    ]


def _levels(f: NS, k: int, which: np.ndarray, price: np.ndarray, back: int) -> list[float]:
    """Swing points confirmed before hour k, within `back` hours."""
    lo = max(0, k - back)
    return [float(price[j]) for j in range(lo, k - PIVOT) if which[j]]


def three_tf(f: NS) -> list:
    b5, b60, sig = f.b5, f.b60, []
    for k in range(60, len(b60.t)):
        d = f.day60[k]
        a60 = b60.atr[k - 1]
        if d < 2 or not np.isfinite(a60) or not (f.up[d] or f.down[d]):
            continue
        s, e = f.first5[k], f.first5[k + 1] if k + 1 < len(b60.t) else len(b5.t)
        if e <= s:
            continue
        o, h, lo, c, atr = b5.o[s:e], b5.h[s:e], b5.l[s:e], b5.c[s:e], b5.atr[s:e]
        lows, highs = _levels(f, k, f.plow, b60.l, 48), _levels(f, k, f.phigh, b60.h, 48)
        if f.up[d]:
            for lv in lows:
                hit = (lo <= lv + PAD * a60) & (c > lv) & (c - o >= 0.5 * atr)
                for i in np.flatnonzero(hit):
                    stop = min(lo[i], lv) - PAD * atr[i]
                    room = c[i] + TARGET_R * (c[i] - stop)
                    if not any(c[i] < x < room for x in highs):
                        sig.append((int(b5.end[s + i]), 1, float(stop)))
        else:
            for lv in highs:
                hit = (h >= lv - PAD * a60) & (c < lv) & (o - c >= 0.5 * atr)
                for i in np.flatnonzero(hit):
                    stop = max(h[i], lv) + PAD * atr[i]
                    room = c[i] - TARGET_R * (stop - c[i])
                    if not any(room < x < c[i] for x in lows):
                        sig.append((int(b5.end[s + i]), -1, float(stop)))
    return sig


def retest(f: NS) -> list:
    b5, b60, sig = f.b5, f.b60, []
    pending: list[tuple[float, int, int]] = []  # level, side of the trade, last hour it is valid
    for k in range(80, len(b60.t)):
        a60 = b60.atr[k - 1]
        if not np.isfinite(a60):
            continue
        tol = PAD * a60
        # a level broken by the hour that just closed
        for which, price, side in ((f.plow, b60.l, -1), (f.phigh, b60.h, 1)):
            pts = _levels(f, k - 1, which, price, 72)
            for p in pts:
                if sum(1 for q in pts if abs(q - p) <= tol) < 2:
                    continue
                lv = float(np.mean([q for q in pts if abs(q - p) <= tol]))
                c1, c0 = b60.c[k - 1], b60.c[k - 2]
                broke = (c1 < lv - 0.1 * a60 <= c0) if side < 0 else (c1 > lv + 0.1 * a60 >= c0)
                if broke and not any(abs(lv - x[0]) <= tol and x[1] == side for x in pending):
                    pending.append((lv, side, k + 24))
        pending = [x for x in pending if x[2] >= k]
        if not pending:
            continue
        s, e = f.first5[k], f.first5[k + 1] if k + 1 < len(b60.t) else len(b5.t)
        keep = []
        for lv, side, until in pending:
            done = False
            for i in range(s, e):
                if not np.isfinite(b5.atr[i]):
                    continue
                if side < 0:
                    if b5.c[i] > lv + 0.5 * a60:
                        done = True  # the level was taken back: no trade
                    elif b5.h[i] >= lv - 0.1 * a60 and b5.c[i] < lv and b5.c[i] < b5.o[i]:
                        stop = max(b5.h[max(0, i - 2) : i + 1].max(), lv) + PAD * b5.atr[i]
                        sig.append((int(b5.end[i]), -1, float(stop)))
                        done = True
                else:
                    if b5.c[i] < lv - 0.5 * a60:
                        done = True
                    elif b5.l[i] <= lv + 0.1 * a60 and b5.c[i] > lv and b5.c[i] > b5.o[i]:
                        stop = min(b5.l[max(0, i - 2) : i + 1].min(), lv) - PAD * b5.atr[i]
                        sig.append((int(b5.end[i]), 1, float(stop)))
                        done = True
                if done:
                    break
            if not done:
                keep.append((lv, side, until))
        pending = keep
    return sig


def ny_ten_utc(day: date) -> int:
    """10:00 New York on `day` as epoch seconds UTC (US summer time: second Sunday of March to
    the first Sunday of November, the rule since 2007)."""
    mar = date(day.year, 3, 1)
    start = mar + timedelta(days=(6 - mar.weekday()) % 7 + 7)
    nov = date(day.year, 11, 1)
    stop = nov + timedelta(days=(6 - nov.weekday()) % 7)
    hour = 14 if start <= day < stop else 15
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=UTC).timestamp())


def ny10(f: NS) -> list:
    b, m, sig = f.b5, f.m, []
    for d in range(2, len(f.bd.t)):
        side = 1 if f.up[d] else -1 if f.down[d] else 0
        if not side:
            continue
        t10 = ny_ten_utc(datetime.fromtimestamp(int(f.bd.t[d]), UTC).date())
        a, s, e = (int(np.searchsorted(b.t, x)) for x in (t10 - 3600, t10, t10 + 4 * 3600))
        if s - a < 10 or e - s < 6 or not np.isfinite(b.atr[s]):
            continue
        hi, lo = b.h[a:s].max(), b.l[a:s].min()
        out = b.l[s:e] < lo if side > 0 else b.h[s:e] > hi
        if not out.any():
            continue
        sh = s + int(out.argmax())  # the shake-out candle
        for k in range(max(sh + 1, s + 2), e):
            gap = b.l[k] > b.h[k - 2] if side > 0 else b.h[k] < b.l[k - 2]
            if not gap:
                continue
            edge = b.l[k] if side > 0 else b.h[k]
            ext = b.l[sh : k + 1].min() if side > 0 else b.h[sh : k + 1].max()
            stop = ext - side * PAD * b.atr[k]
            i0 = int(b.end[k]) + 1
            i1 = int(np.searchsorted(m.t, t10 + 4 * 3600))
            back = m.bl[i0:i1] <= edge if side > 0 else m.bh[i0:i1] >= edge
            if back.any():
                sig.append((i0 + int(back.argmax()), side, float(stop)))
            break
    return sig


def volume(f: NS) -> tuple[list, list]:
    """(confirmed by volume, not confirmed)."""
    b, yes, no = f.b60, [], []
    for k in range(30, len(b.t)):
        d = f.day60[k]
        if d < 2:
            continue
        top, bottom = b.h[k - 24 : k].max(), b.l[k - 24 : k].min()
        if f.up[d] and b.c[k] > top >= b.c[k - 1]:
            s = (int(b.end[k]), 1, float(b.l[k]))
        elif f.down[d] and b.c[k] < bottom <= b.c[k - 1]:
            s = (int(b.end[k]), -1, float(b.h[k]))
        else:
            continue
        (yes if b.v[k] > b.v[k - 10 : k].mean() else no).append(s)
    return yes, no


# ----------------------------------------------------------------------------- the report
def stats(trades: list[tuple[int, float]]) -> dict[str, Any]:
    rs = [r for _, r in trades]
    n = len(rs)
    if n < 2:
        return {"n": n, "won_pct": 0, "mean_r": 0.0, "t": 0.0, "total_r": round(sum(rs), 1)}
    sd = float(np.std(rs, ddof=1))
    return {
        "n": n,
        "won_pct": round(100 * sum(1 for r in rs if r > 0) / n),
        "mean_r": round(float(np.mean(rs)), 3),
        "t": round(float(np.mean(rs)) / sd * math.sqrt(n), 2) if sd > 0 else 0.0,
        "total_r": round(float(np.sum(rs)), 1),
    }


def run(df: Any, with_volume: bool = True) -> dict[str, dict[str, Any]]:
    """Every guide on one history. `with_volume` False when the history has no tick counts."""
    f = frames(minute(df))
    sigs = {"retest": retest(f), "box": box(f), "ny10": ny10(f), "three_tf": three_tf(f)}
    if with_volume:
        sigs["volume_confirmed"], sigs["volume_not_confirmed"] = volume(f)
    out = {}
    for name, s in sigs.items():
        out[name] = {
            **stats(simulate(f.m, s)),
            "at_1r": stats(simulate(f.m, s, 1.0)),
            "signals": len(s),
        }
    return out
