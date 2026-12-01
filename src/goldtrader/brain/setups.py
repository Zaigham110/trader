"""The setup tester: a setup the Head trader describes is run on the stored 1-minute prices.

Found 2026-12-01: the Head trader entered on its reading of the chart and nothing it used had
ever been checked against the past. Seven trades, two won. Simple entries tested over 75 days all
lost about the spread, whatever the stop. So a setup is now a small, exact description (side, the
conditions that must hold, stop, target), the same description is run over every stored minute
with the spread paid, and the desk can check on the newest candle whether it holds now.

A pass here is weak evidence, not proof: a few months of prices, and the more setups are tried
the likelier one passes by luck. That is why the result is split into an earlier and a later
half that must both be positive, is compared with entering blindly, and why the count of setups
tried is shown beside every result.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import Field

from goldtrader.contracts import Strict

ATR_BARS = 14
MIN_TRADES = 30  # fewer than this is an anecdote
MIN_HALF = 10
MIN_MEAN_R = 0.05

Move = Literal["up", "down", "any"]
NEW_DEFAULTS: dict[str, Any] = {
    "move_1440": "any",
    "prev_day": "any",
    "weekdays": [],
    "spread_atr_max": 10.0,
}
DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


class SetupSpec(Strict):
    """One setup. Every condition is read on a closed 1-minute candle; the entry is at its close."""

    name: str = Field(min_length=3, max_length=60)
    side: Literal["long", "short"]
    # the net move of price over the last 15, 60 and 240 minutes
    move_15: Move = "any"
    move_60: Move = "any"
    move_240: Move = "any"
    # where price sits in the range of the last 60 / 240 minutes: 0 = at the low, 1 = at the high
    pos_60_min: float = Field(0.0, ge=0, le=1)
    pos_60_max: float = Field(1.0, ge=0, le=1)
    pos_240_min: float = Field(0.0, ge=0, le=1)
    pos_240_max: float = Field(1.0, ge=0, le=1)
    # share of activity on rising minutes over the last 15 minutes (get_pressure's buying_share)
    buying_15_min: float = Field(0.0, ge=0, le=1)
    buying_15_max: float = Field(1.0, ge=0, le=1)
    # the 1-minute ATR against its own median of the last day: under 0.8 calm, over 1.5 stress
    vol_min: float = Field(0.0, ge=0, le=20)
    vol_max: float = Field(20.0, ge=0, le=20)
    # how far price has already run in the trade's direction over the last 60 minutes, in 1-minute
    # ATRs: negative = it pulled back against the trade, large positive = the move is extended
    run_60_min: float = Field(-500.0, ge=-500, le=500)
    run_60_max: float = Field(500.0, ge=-500, le=500)
    # this candle closes beyond the high (or low) of the trigger_minutes before it
    trigger: Literal["any", "break_high", "break_low"] = "any"
    trigger_minutes: Literal[15, 60, 240] = 60
    # 2026-12-02, for the setup factory. The net move over the last day:
    move_1440: Move = "any"
    # where this candle closes against the day before (UTC days): above its high, under its low,
    # or inside its range in the upper or the lower half
    prev_day: Literal["any", "above_high", "below_low", "inside_upper", "inside_lower"] = "any"
    # days of the week it may trade, Monday = 0; empty = every day
    weekdays: tuple[int, ...] = ()
    # the spread at entry is at most this share of the 1-minute ATR
    spread_atr_max: float = Field(10.0, gt=0, le=10)
    hour_from: int = Field(0, ge=0, le=23)  # UTC, inclusive
    hour_to: int = Field(24, ge=1, le=24)  # UTC, exclusive
    stop_atr: float = Field(ge=1.0, le=6.0)  # stop distance in 1-minute ATRs
    target_r: float = Field(ge=1.0, le=4.0)  # target as a multiple of the stop distance
    max_hold_minutes: int = Field(180, ge=15, le=480)


def spec_key(spec: SetupSpec) -> str:
    d = spec.model_dump(mode="json")
    d.pop("name")
    for k, default in NEW_DEFAULTS.items():  # a setup stored before these fields keeps its key
        if d.get(k) == default:
            d.pop(k)
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]


def describe(spec: SetupSpec) -> str:
    """The setup in one line of plain words, only the conditions that are set."""
    s, parts = spec, []
    for n in (15, 60, 240, 1440):
        m = getattr(s, f"move_{n}")
        if m != "any":
            parts.append(f"{n}m move {m}" if n < 1440 else f"last day's move {m}")
    if s.prev_day != "any":
        parts.append(
            {
                "above_high": "above the previous day's high",
                "below_low": "under the previous day's low",
                "inside_upper": "in the upper half of the previous day's range",
                "inside_lower": "in the lower half of the previous day's range",
            }[s.prev_day]
        )
    if s.weekdays:
        parts.append("on " + "/".join(DAY_NAMES[d] for d in sorted(set(s.weekdays)) if 0 <= d < 7))
    if s.spread_atr_max < 10:
        parts.append(f"spread at most {s.spread_atr_max:g} of the ATR")
    for n in (60, 240):
        lo, hi = getattr(s, f"pos_{n}_min"), getattr(s, f"pos_{n}_max")
        if lo > 0 or hi < 1:
            parts.append(f"price at {lo:g}-{hi:g} of the {n}m range")
    if s.buying_15_min > 0 or s.buying_15_max < 1:
        parts.append(f"15m buying share {s.buying_15_min:g}-{s.buying_15_max:g}")
    if s.vol_min > 0 or s.vol_max < 20:
        parts.append(f"volatility ratio {s.vol_min:g}-{s.vol_max:g}")
    if s.run_60_min > -500 or s.run_60_max < 500:
        lo = "any" if s.run_60_min <= -500 else f"{s.run_60_min:g}"
        hi = "any" if s.run_60_max >= 500 else f"{s.run_60_max:g}"
        parts.append(f"60m run in the trade's direction {lo} to {hi} ATR")
    if s.trigger != "any":
        word = "high" if s.trigger == "break_high" else "low"
        parts.append(f"close beyond the {s.trigger_minutes}m {word}")
    if s.hour_from > 0 or s.hour_to < 24:
        parts.append(f"{s.hour_from:02d}-{s.hour_to:02d} UTC")
    when = "; ".join(parts) or "no condition (every minute)"
    return (
        f"{s.side} when {when}. Stop {s.stop_atr:g} ATR, target {s.target_r:g}x the stop, "
        f"held at most {s.max_hold_minutes} min"
    )


def arrays(df: pd.DataFrame) -> dict[str, np.ndarray]:
    """The readings every condition uses, one value per 1-minute candle."""
    mid = lambda k: (df[f"bid_{k}"] + df[f"ask_{k}"]) / 2.0  # noqa: E731
    o, h, lo, c = mid("open"), mid("high"), mid("low"), mid("close")
    prev = c.shift(1)
    tr = pd.concat([h - lo, (h - prev).abs(), (lo - prev).abs()], axis=1).max(axis=1)
    atr = tr.rolling(ATR_BARS).mean()
    out: dict[str, Any] = {"atr": atr, "close": c}
    for n in (15, 60, 240):
        out[f"move_{n}"] = c - c.shift(n)
        top, bottom = h.rolling(n).max(), lo.rolling(n).min()
        out[f"pos_{n}"] = ((c - bottom) / (top - bottom).where(top > bottom)).fillna(0.5)
        out[f"prior_high_{n}"] = h.shift(1).rolling(n).max()
        out[f"prior_low_{n}"] = lo.shift(1).rolling(n).min()
    out["move_1440"] = c - c.shift(1440)
    # the previous UTC day's high and low, the same for every candle of a day
    day = (df["time"].astype("int64") // 86400).to_numpy()
    by_day = pd.DataFrame({"day": day, "h": h.to_numpy(), "l": lo.to_numpy()}).groupby("day")
    daily = by_day.agg(h=("h", "max"), l=("l", "min")).shift(1)
    out["prev_high"] = pd.Series(daily["h"].reindex(day).to_numpy(), index=c.index)
    out["prev_low"] = pd.Series(daily["l"].reindex(day).to_numpy(), index=c.index)
    out["spread"] = df["ask_close"] - df["bid_close"]
    ticks = df["ticks"].fillna(0).astype(float) if "ticks" in df else c * 0.0 + 1.0
    if float(ticks.sum()) <= 0:
        ticks = c * 0.0 + 1.0
    up = ticks.where(c > o, 0.0).rolling(15).sum()
    down = ticks.where(c < o, 0.0).rolling(15).sum()
    out["buying_15"] = (up / (up + down).where((up + down) > 0)).fillna(0.5)
    out["vol"] = (atr / atr.rolling(1440, min_periods=240).median()).fillna(1.0)
    res = {k: np.asarray(v, dtype="float64") for k, v in out.items()}
    for k in ("bid_high", "bid_low", "bid_close", "ask_high", "ask_low", "ask_close"):
        res[k] = np.asarray(df[k], dtype="float64")
    res["time"] = np.asarray(df["time"], dtype="int64")
    return res


def mask(spec: SetupSpec, a: dict[str, np.ndarray]) -> np.ndarray:
    """True on every candle where the setup's conditions hold."""
    s = spec
    sign = 1.0 if s.side == "long" else -1.0
    with np.errstate(invalid="ignore", divide="ignore"):
        ok = np.isfinite(a["atr"]) & (a["atr"] > 0) & np.isfinite(a["move_240"])
        for n in (15, 60, 240):
            m = getattr(s, f"move_{n}")
            if m == "up":
                ok &= a[f"move_{n}"] > 0
            elif m == "down":
                ok &= a[f"move_{n}"] < 0
        for n in (60, 240):
            p = a[f"pos_{n}"]
            ok &= (p >= getattr(s, f"pos_{n}_min")) & (p <= getattr(s, f"pos_{n}_max"))
        ok &= (a["buying_15"] >= s.buying_15_min) & (a["buying_15"] <= s.buying_15_max)
        ok &= (a["vol"] >= s.vol_min) & (a["vol"] <= s.vol_max)
        run = a["move_60"] * sign / a["atr"]
        ok &= (run >= s.run_60_min) & (run <= s.run_60_max)
        if s.trigger == "break_high":
            ok &= a["close"] > a[f"prior_high_{s.trigger_minutes}"]
        elif s.trigger == "break_low":
            ok &= a["close"] < a[f"prior_low_{s.trigger_minutes}"]
        if s.move_1440 == "up":
            ok &= a["move_1440"] > 0
        elif s.move_1440 == "down":
            ok &= a["move_1440"] < 0
        if s.prev_day != "any":
            ph, pl, c = a["prev_high"], a["prev_low"], a["close"]
            mid_day = (ph + pl) / 2.0
            if s.prev_day == "above_high":
                ok &= c > ph
            elif s.prev_day == "below_low":
                ok &= c < pl
            elif s.prev_day == "inside_upper":
                ok &= (c <= ph) & (c >= mid_day)
            else:
                ok &= (c >= pl) & (c < mid_day)
        if s.weekdays:
            dow = ((a["time"] // 86400) + 3) % 7  # 1970-01-01 was a Thursday; Monday = 0
            ok &= np.isin(dow, np.asarray(sorted(set(s.weekdays)), dtype="int64"))
        if s.spread_atr_max < 10:
            ok &= a["spread"] <= s.spread_atr_max * a["atr"]
        hour = (a["time"] % 86400) // 3600
        ok &= (hour >= s.hour_from) & (hour < s.hour_to)
    return ok


def simulate(
    spec: SetupSpec, a: dict[str, np.ndarray], where: np.ndarray
) -> list[tuple[int, float]]:
    """One trade at a time, entered at the close of a candle in `where`, the spread paid: a long
    buys at the ask and is closed on the bid, a short the other way. If stop and target are both
    inside one candle the stop is taken. Returns (candle index, result in R)."""
    s, n = spec, len(a["time"])
    long = s.side == "long"
    out: list[tuple[int, float]] = []
    free = 0
    for i in np.flatnonzero(where):
        i = int(i)
        if i < free or i + 2 >= n:
            continue
        dist = s.stop_atr * a["atr"][i]
        entry = a["ask_close"][i] if long else a["bid_close"][i]
        if not dist > 0:
            continue
        last = min(n - 1, i + s.max_hold_minutes)
        gaps = np.flatnonzero(np.diff(a["time"][i : last + 1]) > 3600)
        if len(gaps):
            last = i + int(gaps[0])  # the market shut: out at the last candle before it
        if last <= i:
            continue
        seg = slice(i + 1, last + 1)
        if long:
            hit_stop = a["bid_low"][seg] <= entry - dist
            hit_target = a["bid_high"][seg] >= entry + s.target_r * dist
        else:
            hit_stop = a["ask_high"][seg] >= entry + dist
            hit_target = a["ask_low"][seg] <= entry - s.target_r * dist
        first_stop = int(np.argmax(hit_stop)) if hit_stop.any() else 10**9
        first_target = int(np.argmax(hit_target)) if hit_target.any() else 10**9
        if first_stop <= first_target and first_stop < 10**9:
            r, end = -1.0, i + 1 + first_stop
        elif first_target < 10**9:
            r, end = float(s.target_r), i + 1 + first_target
        else:
            x = a["bid_close"][last] if long else a["ask_close"][last]
            r, end = float((x - entry) * (1 if long else -1) / dist), last
        out.append((i, r))
        free = end + 1
    return out


def _part(rs: list[float]) -> dict[str, Any]:
    if not rs:
        return {"n": 0, "won_pct": 0, "mean_r": 0.0, "total_r": 0.0}
    return {
        "n": len(rs),
        "won_pct": round(100 * sum(1 for r in rs if r > 0) / len(rs)),
        "mean_r": round(float(np.mean(rs)), 3),
        "total_r": round(float(np.sum(rs)), 1),
    }


def evaluate(spec: SetupSpec, df: pd.DataFrame, a: dict[str, np.ndarray] | None = None) -> dict:
    """The setup on every stored minute. `passes` needs enough trades, a positive result in the
    earlier and in the later half of the period, and a better result than entering blindly."""
    a = a if a is not None else arrays(df)
    t = a["time"]
    trades = simulate(spec, a, mask(spec, a))
    half = (int(t[0]) + int(t[-1])) // 2
    rs = [r for _, r in trades]
    first = [r for i, r in trades if t[i] < half]
    second = [r for i, r in trades if t[i] >= half]
    blind = np.zeros(len(t), dtype=bool)
    blind[300::30] = True
    blind &= np.isfinite(a["atr"]) & (a["atr"] > 0)
    base = _part([r for _, r in simulate(spec, a, blind)])
    days = max(1.0, (int(t[-1]) - int(t[0])) / 86400.0)
    res = {
        **_part(rs),
        "earlier_half": _part(first),
        "later_half": _part(second),
        "blind_entry_mean_r": base["mean_r"],
        "days": round(days),
        "trades_per_week": round(len(rs) / days * 7, 1),
        "mean_stop_usd": round(float(np.nanmean(a["atr"][-1440:])) * spec.stop_atr, 1),
    }
    why = []
    if res["n"] < MIN_TRADES:
        why.append(f"only {res['n']} trades (needs {MIN_TRADES})")
    if len(first) < MIN_HALF or len(second) < MIN_HALF:
        why.append(f"too few trades in one half (needs {MIN_HALF} in each)")
    if res["mean_r"] < MIN_MEAN_R:
        why.append(f"mean {res['mean_r']:+.3f} R is under {MIN_MEAN_R:+.2f} R")
    if first and float(np.mean(first)) <= 0:
        why.append("the earlier half lost")
    if second and float(np.mean(second)) <= 0:
        why.append("the later half lost")
    if res["mean_r"] <= base["mean_r"]:
        why.append("no better than entering blindly")
    res["passes"] = not why
    res["why_not"] = "; ".join(why)
    return res


def active(spec: SetupSpec, a: dict[str, np.ndarray], lookback: int = 3) -> bool:
    """Do the conditions hold on one of the newest closed candles? The newest row may still be
    forming, so it is left out."""
    m = mask(spec, a)
    return bool(len(m) > lookback + 1 and m[-(lookback + 1) : -1].any())


def numbers(res: dict[str, Any]) -> str:
    e, lt = res.get("earlier_half") or {}, res.get("later_half") or {}
    return (
        f"{res.get('n', 0)} trades in {res.get('days', 0)} days, {res.get('won_pct', 0)}% won, "
        f"mean {float(res.get('mean_r') or 0):+.3f} R (earlier half {float(e.get('mean_r') or 0):+.2f}, "
        f"later half {float(lt.get('mean_r') or 0):+.2f}; entering blindly "
        f"{float(res.get('blind_entry_mean_r') or 0):+.3f})"
    )
