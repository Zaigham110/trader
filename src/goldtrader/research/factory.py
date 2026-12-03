"""The setup factory (2026-12-02 restructure): the search for a setup with an edge, done by code.

Before this the Head trader guessed setups by hand, four in a look, on 75 days of prices, and
paid for every look. The factory tries thousands of setups a night on the multi-year history at
no AI cost and hands the desk only what survives:

1. **Search years** (2024 to now, `research_history.sqlite`): enough trades, a mean of at least
   +0.05 R, a t-value of at least 3, a profit in every calendar year, better than entering blindly.
2. **Stress**: still a profit with the spread 1.5 times as wide.
3. **Unseen years** (2021 to 2023, `research_history_old.sqlite`, never searched): at most a few
   setups a night are shown to this data, and one must make money there too.

Thousands of tries produce lucky winners, which is why step 3 exists and is rationed, and why a
pass is still only a licence to trade 0.01 lot on demo: the live record decides after that. Every
setup tried is counted in `factory_tried`, so the number of tries is always known.
"""

from __future__ import annotations

import json
import logging
import math
import random
import sqlite3
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from goldtrader.brain import setups as tester
from goldtrader.brain.setups import SetupSpec

log = logging.getLogger(__name__)

AGENT = "factory"
UNSEEN_BEFORE_S = 1_704_067_200  # 2024-01-01 UTC: the unseen years end here
MIN_TRADES = 150
MIN_YEAR_TRADES = 20
MIN_MEAN_R = 0.05
MIN_T = 3.0
STRESS = 1.5
UNSEEN_MIN_TRADES = 60
UNSEEN_MIN_T = 2.0
UNSEEN_PER_NIGHT = 3
WAITING = "cleared the search years; waits for a turn on the unseen years"
KEEP_NEAR = 15  # near misses kept in `setups` each night, for the page and the Researcher
HEAD_DAYS = 150  # the Head trader's own setups are re-tested on as many days as it tested them
PLAN_SHARE = 0.5  # of the new setups follow the Researcher's plan; the rest search everywhere
STAT_MIN_TRADES = 50  # a setup with fewer trades says nothing about its conditions
GOOD_T = 2.0  # a t-value from which a setup counts as promising in the per-condition table

SESSIONS = {"asia": (0, 7), "london": (7, 12), "new_york": (12, 17), "late": (17, 22)}
_BAND_LOW, _BAND_HIGH = (0.0, 0.25), (0.75, 1.0)

# One condition = a tag for the name and the fields it sets.
CONDITIONS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("60m up", {"move_60": "up"}),
    ("60m down", {"move_60": "down"}),
    ("4h up", {"move_240": "up"}),
    ("4h down", {"move_240": "down"}),
    ("day up", {"move_1440": "up"}),
    ("day down", {"move_1440": "down"}),
    ("low of 1h", {"pos_60_min": _BAND_LOW[0], "pos_60_max": _BAND_LOW[1]}),
    ("high of 1h", {"pos_60_min": _BAND_HIGH[0], "pos_60_max": _BAND_HIGH[1]}),
    ("low of 4h", {"pos_240_min": _BAND_LOW[0], "pos_240_max": _BAND_LOW[1]}),
    ("high of 4h", {"pos_240_min": _BAND_HIGH[0], "pos_240_max": _BAND_HIGH[1]}),
    ("buyers", {"buying_15_min": 0.6}),
    ("sellers", {"buying_15_max": 0.4}),
    ("calm", {"vol_max": 0.8}),
    ("normal vol", {"vol_min": 0.8, "vol_max": 1.5}),
    ("stressed", {"vol_min": 1.5}),
    ("pulled back", {"run_60_max": -3.0}),
    ("extended", {"run_60_min": 3.0}),
    ("breaks 15m high", {"trigger": "break_high", "trigger_minutes": 15}),
    ("breaks 1h high", {"trigger": "break_high", "trigger_minutes": 60}),
    ("breaks 4h high", {"trigger": "break_high", "trigger_minutes": 240}),
    ("breaks 15m low", {"trigger": "break_low", "trigger_minutes": 15}),
    ("breaks 1h low", {"trigger": "break_low", "trigger_minutes": 60}),
    ("breaks 4h low", {"trigger": "break_low", "trigger_minutes": 240}),
    ("asia", {"hour_from": 0, "hour_to": 7}),
    ("london", {"hour_from": 7, "hour_to": 12}),
    ("new york", {"hour_from": 12, "hour_to": 17}),
    ("late", {"hour_from": 17, "hour_to": 22}),
    ("above y-high", {"prev_day": "above_high"}),
    ("under y-low", {"prev_day": "below_low"}),
    ("upper y-range", {"prev_day": "inside_upper"}),
    ("lower y-range", {"prev_day": "inside_lower"}),
    ("tight spread", {"spread_atr_max": 0.5}),
)
EXITS: tuple[tuple[float, float, int], ...] = tuple(
    (stop, target, hold)
    for stop in (2.0, 3.0, 4.0, 6.0)
    for target in (1.0, 1.5, 2.0, 3.0)
    for hold in (60, 180, 360)
)


# ----------------------------------------------------------------------------- data
def load_frame(path: str | Path, symbol: str, start_s: int | None, end_s: int | None) -> Any:
    """1-minute bid/ask candles from a history database, read-only. None when too few."""
    from goldtrader.data.resample import bars_to_frame
    from goldtrader.db.repo import Repo

    p = Path(path)
    if not p.exists():
        return None
    conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        bars = Repo(conn).load_bars(symbol, 60, start_s=start_s, end_s=end_s)
    finally:
        conn.close()
    if len(bars) < 5000:
        return None
    return bars_to_frame(bars, 60)


def stressed(a: dict[str, np.ndarray], mult: float = STRESS) -> dict[str, np.ndarray]:
    """The same candles with the spread `mult` times as wide, the extra split on both sides."""
    out = dict(a)
    for k in ("high", "low", "close"):
        extra = (a[f"ask_{k}"] - a[f"bid_{k}"]) * (mult - 1.0) / 2.0
        out[f"bid_{k}"] = a[f"bid_{k}"] - extra
        out[f"ask_{k}"] = a[f"ask_{k}"] + extra
    return out


# ----------------------------------------------------------------------------- scoring
def t_value(rs: list[float]) -> float:
    if len(rs) < 2:
        return 0.0
    sd = float(np.std(rs, ddof=1))
    return 0.0 if sd <= 0 else float(np.mean(rs)) / sd * math.sqrt(len(rs))


def _part(rs: list[float]) -> dict[str, Any]:
    if not rs:
        return {"n": 0, "won_pct": 0, "mean_r": 0.0, "total_r": 0.0}
    return {
        "n": len(rs),
        "won_pct": round(100 * sum(1 for r in rs if r > 0) / len(rs)),
        "mean_r": round(float(np.mean(rs)), 3),
        "total_r": round(float(np.sum(rs)), 1),
    }


class Scorer:
    """Scores setups on one frame; the blind-entry result is kept per exit so it is run once."""

    def __init__(self, a: dict[str, np.ndarray]) -> None:
        self.a = a
        self.t = a["time"]
        self._blind: dict[tuple, float] = {}
        self._stress: dict[str, np.ndarray] | None = None
        dt = [datetime.fromtimestamp(int(x), UTC).year for x in (self.t[0], self.t[-1])]
        self.year_span = list(range(dt[0], dt[1] + 1))

    def year(self, i: int) -> int:
        return datetime.fromtimestamp(int(self.t[i]), UTC).year

    def blind(self, spec: SetupSpec) -> float:
        key = (spec.side, spec.stop_atr, spec.target_r, spec.max_hold_minutes)
        if key not in self._blind:
            where = np.zeros(len(self.t), dtype=bool)
            where[1500::30] = True
            where &= np.isfinite(self.a["atr"]) & (self.a["atr"] > 0)
            rs = [r for _, r in tester.simulate(spec, self.a, where)]
            self._blind[key] = float(np.mean(rs)) if rs else 0.0
        return self._blind[key]

    def score(self, spec: SetupSpec, *, full: bool = True) -> dict[str, Any]:
        """The setup on this frame. `screen` is True when it clears every search-year test."""
        where = tester.mask(spec, self.a)
        trades = tester.simulate(spec, self.a, where)
        rs = [r for _, r in trades]
        res: dict[str, Any] = {**_part(rs), "t": round(t_value(rs), 2)}
        days = max(1.0, (int(self.t[-1]) - int(self.t[0])) / 86400.0)
        res["days"] = round(days)
        res["trades_per_week"] = round(len(rs) / days * 7, 1)
        why: list[str] = []
        if res["n"] < MIN_TRADES:
            why.append(f"only {res['n']} trades (needs {MIN_TRADES})")
        if res["mean_r"] < MIN_MEAN_R:
            why.append(f"mean {res['mean_r']:+.3f} R is under {MIN_MEAN_R:+.2f} R")
        if res["t"] < MIN_T:
            why.append(f"t-value {res['t']:.1f} is under {MIN_T:g}: it could be luck")
        if why and not full:
            res["screen"], res["why_not"] = False, "; ".join(why)
            return res
        half = (int(self.t[0]) + int(self.t[-1])) // 2
        res["earlier_half"] = _part([r for i, r in trades if self.t[i] < half])
        res["later_half"] = _part([r for i, r in trades if self.t[i] >= half])
        years: dict[str, dict[str, Any]] = {}
        for y in self.year_span:
            years[str(y)] = _part([r for i, r in trades if self.year(i) == y])
        res["years"] = years
        for y, p in years.items():
            if p["n"] < MIN_YEAR_TRADES:
                why.append(f"only {p['n']} trades in {y}")
            elif p["mean_r"] <= 0:
                why.append(f"{y} lost ({p['mean_r']:+.3f} R)")
        res["blind_entry_mean_r"] = round(self.blind(spec), 3)
        if res["mean_r"] <= res["blind_entry_mean_r"]:
            why.append("no better than entering blindly")
        if not why:
            if self._stress is None:
                self._stress = stressed(self.a)
            srs = [r for _, r in tester.simulate(spec, self._stress, where)]
            res["stress_mean_r"] = round(float(np.mean(srs)), 3) if srs else 0.0
            if res["stress_mean_r"] <= 0:
                why.append(f"loses with the spread {STRESS:g}x as wide")
        res["mean_stop_usd"] = round(float(np.nanmean(self.a["atr"][-1440:])) * spec.stop_atr, 1)
        res["screen"], res["why_not"] = (not why), "; ".join(why)
        return res


def unseen_check(spec: SetupSpec, scorer: Scorer) -> dict[str, Any]:
    """The setup on years the search never saw. `ok` when it made money there too."""
    where = tester.mask(spec, scorer.a)
    rs = [r for _, r in tester.simulate(spec, scorer.a, where)]
    out = {**_part(rs), "t": round(t_value(rs), 2)}
    why = []
    if out["n"] < UNSEEN_MIN_TRADES:
        why.append(f"only {out['n']} trades")
    if out["mean_r"] <= 0:
        why.append(f"lost ({out['mean_r']:+.3f} R)")
    elif out["t"] < UNSEEN_MIN_T:
        why.append(f"t-value {out['t']:.1f} is under {UNSEEN_MIN_T:g}")
    out["ok"], out["why_not"] = (not why), "; ".join(why)
    return out


def old_check(spec: SetupSpec, scorer: Scorer) -> dict[str, Any]:
    """The setup on the 2009 to 2020 prices of another provider (`research/histdata.py`): bid
    prices with an assumed spread, so the bar is only that it did not lose there."""
    where = tester.mask(spec, scorer.a)
    rs = [r for _, r in tester.simulate(spec, scorer.a, where)]
    out = {**_part(rs), "t": round(t_value(rs), 2)}
    why = []
    if out["n"] < UNSEEN_MIN_TRADES:
        why.append(f"only {out['n']} trades")
    elif out["mean_r"] <= 0:
        why.append(f"lost ({out['mean_r']:+.3f} R)")
    out["ok"], out["why_not"] = (not why), "; ".join(why)
    return out


# ----------------------------------------------------------------------------- generation
def _conflict(fields: dict[str, Any], new: dict[str, Any]) -> bool:
    return any(k in fields for k in new)


TAGS = tuple(t for t, _ in CONDITIONS)
_DEFAULTS = SetupSpec(name="xxx", side="long", stop_atr=2, target_r=1).model_dump(mode="json")


def tags_of(spec: SetupSpec) -> list[str]:
    """The conditions of the list a setup uses, whatever its name says."""
    d = spec.model_dump(mode="json")
    return [
        tag
        for tag, sets in CONDITIONS
        if all(d.get(k) == v for k, v in sets.items())
        and any(d.get(k) != _DEFAULTS.get(k) for k in sets)
    ]


def clean_plan(plan: Any) -> dict[str, Any] | None:
    """The Researcher's plan with only what the factory knows: condition names from the list, a
    side or none. None when nothing usable is left."""
    if not isinstance(plan, dict):
        return None
    avoid = [t for t in dict.fromkeys(plan.get("avoid") or []) if t in TAGS]
    prefer = [t for t in dict.fromkeys(plan.get("prefer") or []) if t in TAGS and t not in avoid]
    side = plan.get("side") if plan.get("side") in ("long", "short") else None
    if not (prefer or avoid or side):
        return None
    return {"prefer": prefer, "avoid": avoid, "side": side}


def make(
    rng: random.Random,
    focus: dict[str, Any] | None = None,
    tags: list[int] | None = None,
    plan: dict[str, Any] | None = None,
) -> SetupSpec:
    """One random setup: a side, one to four conditions that do not set the same field, an exit.
    With a plan: its side, none of the conditions it avoids, and one it prefers always in."""
    side = (plan or {}).get("side") or rng.choice(("long", "short"))
    fields: dict[str, Any] = {}
    names: list[str] = []
    if tags is not None:
        picks = tags
    elif plan:
        allowed = [i for i, t in enumerate(TAGS) if t not in plan["avoid"]]
        first = (
            [rng.choice([i for i in allowed if TAGS[i] in plan["prefer"]])]
            if plan["prefer"]
            else []
        )
        rest = [i for i in allowed if i not in first]
        k = min(len(rest), rng.randint(0 if first else 1, 3))
        picks = first + rng.sample(rest, k)
    else:
        picks = rng.sample(range(len(CONDITIONS)), rng.randint(1, 4))
    for i in picks:
        tag, sets = CONDITIONS[i]
        if _conflict(fields, sets):
            continue
        fields.update(sets)
        names.append(tag)
    stop, target, hold = rng.choice(EXITS)
    body = {
        "side": side,
        **fields,
        "stop_atr": stop,
        "target_r": target,
        "max_hold_minutes": hold,
        **(focus or {}),
    }
    name = f"{body['side']} " + ", ".join(names)
    return SetupSpec(name=name[:60], **body)


def mutate(spec: SetupSpec, rng: random.Random) -> SetupSpec:
    """A neighbour of a promising setup: another exit, or one condition added."""
    d = spec.model_dump(mode="json")
    name = d.pop("name")
    if rng.random() < 0.6:
        d["stop_atr"], d["target_r"], d["max_hold_minutes"] = rng.choice(EXITS)
    else:
        tag, sets = rng.choice(CONDITIONS)
        if all(d.get(k) == _DEFAULTS.get(k) for k in sets):
            d.update(sets)
            name = f"{name}, {tag}"
    return SetupSpec(name=name[:60], **d)


# ----------------------------------------------------------------------------- one night
def _setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    r = conn.execute("SELECT value_json FROM company_settings WHERE key=?", (key,)).fetchone()
    try:
        return json.loads(r[0]) if r else default
    except ValueError:
        return default


def _set(conn: sqlite3.Connection, key: str, value: Any, now_ms: int) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO company_settings(key, value_json, at_ms, by) VALUES (?,?,?,?)",
        (key, json.dumps(value), now_ms, AGENT),
    )


def _save(
    conn: sqlite3.Connection, spec: SetupSpec, res: dict[str, Any], passes: bool, now_ms: int
) -> int:
    key = tester.spec_key(spec)
    body = json.dumps({**res, "passes": passes, "tested_ms": now_ms})
    conn.execute(
        "INSERT INTO setups(created_ms, agent, name, spec_json, spec_key, result_json, tested_ms, "
        "passes, status) VALUES (?,?,?,?,?,?,?,?,'active') ON CONFLICT(agent, spec_key) DO UPDATE "
        "SET result_json=excluded.result_json, tested_ms=excluded.tested_ms, passes=excluded.passes",
        (now_ms, AGENT, spec.name, spec.model_dump_json(), key, body, now_ms, int(passes)),
    )
    return int(
        conn.execute("SELECT id FROM setups WHERE agent=? AND spec_key=?", (AGENT, key)).fetchone()[
            0
        ]
    )


def run(
    conn: sqlite3.Connection,
    search: Any,
    unseen_loader: Callable[[], Any] | None,
    *,
    tries: int,
    seed: int,
    now_ms: int,
    budget_s: float | None = None,
    say: Callable[[str], None] | None = None,
    old_loader: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """One session: re-check the setups that pass, try `tries` new ones on `search`, refine the
    best, show the best few to the unseen years, store what passed. Returns the summary that
    goes into the daily report."""
    began = time.monotonic()
    say = say or (lambda _m: None)
    rng = random.Random(seed)
    scorer = Scorer(tester.arrays(search))
    focus = _setting(conn, "factory_focus", None)
    focus = focus if isinstance(focus, dict) else None
    plan = clean_plan(_setting(conn, "factory_plan", None))
    planned: set[str] = set()  # keys of the setups made under the Researcher's plan
    summary: dict[str, Any] = {"tested": 0, "screened": 0, "unseen_checked": 0, "passed": 0}

    # 1. the setups that pass today must still clear the search years on the newest prices
    dropped = 0
    for sid, name, sj in conn.execute(
        "SELECT id, name, spec_json FROM setups WHERE agent=? AND passes=1 AND status='active'",
        (AGENT,),
    ).fetchall():
        try:
            spec = SetupSpec(**json.loads(sj))
        except Exception:  # noqa: BLE001 - a row from an older version
            continue
        res = scorer.score(spec)
        if not res["screen"]:
            old = json.loads(
                conn.execute("SELECT result_json FROM setups WHERE id=?", (sid,)).fetchone()[0]
            )
            old.update({"passes": False, "why_not": "no longer passes: " + res["why_not"]})
            conn.execute(
                "UPDATE setups SET passes=0, result_json=?, tested_ms=? WHERE id=?",
                (json.dumps(old), now_ms, sid),
            )
            dropped += 1
            say(f"Setup #{sid} '{name}' no longer passes on the newest prices: {res['why_not']}")
    # the Head trader's own passes (its lighter test on the last months) go stale too: they are
    # run again here each night, not inside its paid look
    try:
        recent = search[search["time"] >= int(search["time"].iloc[-1]) - HEAD_DAYS * 86400]
        recent_a = None
        for sid, name, sj in conn.execute(
            "SELECT id, name, spec_json FROM setups WHERE agent='head_trader' AND passes=1 "
            "AND status='active'"
        ).fetchall():
            try:
                spec = SetupSpec(**json.loads(sj))
            except Exception:  # noqa: BLE001 - a row from an older version
                continue
            recent_a = tester.arrays(recent) if recent_a is None else recent_a
            res = {**tester.evaluate(spec, recent, recent_a), "tested_ms": now_ms}
            conn.execute(
                "UPDATE setups SET result_json=?, tested_ms=?, passes=? WHERE id=?",
                (json.dumps(res), now_ms, int(bool(res["passes"])), sid),
            )
            if not res["passes"]:
                dropped += 1
                say(f"Setup #{sid} '{name}' no longer passes: {res['why_not']}")
    except Exception:  # noqa: BLE001 - the search must run even when this check cannot
        log.exception("factory: the Head trader's setups could not be re-tested")
    summary["dropped"] = dropped

    # 2. the search
    tried_before = {r[0] for r in conn.execute("SELECT spec_key FROM factory_tried")}
    scored: list[tuple[SetupSpec, dict[str, Any]]] = []
    seen: set[str] = set()

    def attempt(spec: SetupSpec) -> None:
        key = tester.spec_key(spec)
        if key in seen or key in tried_before:
            return
        seen.add(key)
        res = scorer.score(spec, full=False)  # the full check runs only past the quick tests
        conn.execute(
            "INSERT OR IGNORE INTO factory_tried(spec_key, tested_ms, trades, mean_r, t) "
            "VALUES (?,?,?,?,?)",
            (key, now_ms, res["n"], res["mean_r"], res["t"]),
        )
        scored.append((spec, res))

    def out_of_time() -> bool:
        return budget_s is not None and time.monotonic() - began > budget_s

    misses = 0
    while len(seen) < int(tries * 0.8) and misses < tries * 5 and not out_of_time():
        before = len(seen)
        use = plan if plan and rng.random() < PLAN_SHARE else None
        try:
            spec = make(rng, focus, plan=use)
            attempt(spec)
            if use and len(seen) > before:
                planned.add(tester.spec_key(spec))
        except Exception:  # noqa: BLE001 - a focus that makes an invalid setup
            log.exception("factory: a generated setup was refused")
        misses += 1 if len(seen) == before else 0
    # refine: neighbours of the best by t-value
    scored.sort(key=lambda x: x[1]["t"], reverse=True)
    parents = [s for s, r in scored[:40] if r["n"] >= MIN_TRADES // 2]
    misses = 0
    while parents and len(seen) < tries and misses < tries * 5 and not out_of_time():
        before = len(seen)
        try:
            attempt(mutate(rng.choice(parents), rng))
        except Exception:  # noqa: BLE001
            pass
        misses += 1 if len(seen) == before else 0
    summary["tested"] = len(seen)

    # 3. what cleared every search-year test
    finalists = [(spec, res) for spec, res in scored if res["screen"]]
    # with those of earlier nights that cleared the search years and still wait for their turn
    # on the unseen years (found on the first night: 38 cleared, 3 were shown, 35 were dropped)
    for sj in conn.execute(
        "SELECT spec_json FROM setups WHERE agent=? AND passes=0 AND status='active' "
        "AND result_json LIKE ?",
        (AGENT, f'%"{WAITING}%'),
    ).fetchall():
        try:
            spec = SetupSpec(**json.loads(sj[0]))
        except Exception:  # noqa: BLE001
            continue
        if tester.spec_key(spec) in seen:
            continue
        res = scorer.score(spec)
        if res["screen"]:
            finalists.append((spec, res))
        else:
            _save(conn, spec, res, False, now_ms)
    finalists.sort(key=lambda x: x[1]["t"], reverse=True)
    summary["screened"] = len(finalists)

    # 4. the unseen years, rationed
    passed: list[dict[str, Any]] = []
    old_scorer2: Scorer | None = None  # 2009 to 2020, loaded only when a setup gets that far
    old_missing = old_loader is None
    if finalists and unseen_loader is not None:
        old = unseen_loader()
        if old is None:
            say("The unseen years could not be loaded: nothing can pass tonight.")
        else:
            old_scorer = Scorer(tester.arrays(old))
            for spec, res in finalists[:UNSEEN_PER_NIGHT]:
                u = unseen_check(spec, old_scorer)
                summary["unseen_checked"] += 1
                res = {**res, "unseen": u}
                if not u["ok"]:
                    res["why_not"] = "failed on the unseen years 2021 to 2023: " + u["why_not"]
                elif not old_missing:
                    if old_scorer2 is None:
                        frame = old_loader()  # type: ignore[misc]
                        if frame is None:
                            old_missing = True
                            say(
                                "The 2009 to 2020 prices could not be loaded: that test is skipped."
                            )
                        else:
                            old_scorer2 = Scorer(tester.arrays(frame))
                    if old_scorer2 is not None:
                        o = old_check(spec, old_scorer2)
                        summary["old_checked"] = summary.get("old_checked", 0) + 1
                        res["old_years"] = o
                        if not o["ok"]:
                            u = {**u, "ok": False}
                            res["why_not"] = (
                                "passed 2021 to 2023 but failed on 2009 to 2020: " + o["why_not"]
                            )
                            say(f"'{spec.name}' passed 2021 to 2023 but {res['why_not']}")
                sid = _save(conn, spec, res, u["ok"], now_ms)
                if u["ok"]:
                    passed.append({"id": sid, "name": spec.name, "mean_r": res["mean_r"]})
                    say(
                        f"Setup #{sid} '{spec.name}' PASSES: {res['n']} trades since 2024 at "
                        f"{res['mean_r']:+.3f} R, {u['n']} trades in 2021 to 2023 at "
                        f"{u['mean_r']:+.3f} R. {tester.describe(spec)}"
                    )
            del old_scorer, old
    for spec, res in finalists[UNSEEN_PER_NIGHT:]:
        res = {**res, "why_not": WAITING}
        _save(conn, spec, res, False, now_ms)
    # near misses, so the page and the Researcher see what came close
    near = [(s, r) for s, r in scored if r["n"] >= MIN_TRADES and not r["screen"]]
    near.sort(key=lambda x: x[1]["t"], reverse=True)
    for spec, res in near[: max(0, KEEP_NEAR - len(finalists))]:
        _save(conn, spec, res, False, now_ms)

    # what each condition has produced so far, over all nights: what the Researcher reads
    stats = _setting(conn, "factory_stats", {})
    stats = stats if isinstance(stats, dict) else {}
    halves: dict[str, list[float]] = {"plan": [], "free": []}
    for spec, res in scored:
        if res["n"] < STAT_MIN_TRADES:
            continue
        halves["plan" if tester.spec_key(spec) in planned else "free"].append(res["t"])
        for tag in [spec.side, *tags_of(spec)]:
            row = stats.get(tag) if isinstance(stats.get(tag), list) else [0, 0.0, 0]
            stats[tag] = [
                row[0] + 1,
                round(row[1] + res["t"], 2),
                row[2] + (1 if res["t"] >= GOOD_T else 0),
            ]
    _set(conn, "factory_stats", stats, now_ms)
    if plan:
        summary["plan"] = {
            **plan,
            **{
                k: {
                    "setups": len(v),
                    "mean_t": round(float(np.mean(v)), 2) if v else 0.0,
                    "promising": sum(1 for t in v if t >= GOOD_T),
                }
                for k, v in halves.items()
            },
        }

    # the best of those with enough trades to mean something (the first night named one with 2)
    best = max(
        (x for x in scored if x[1]["n"] >= MIN_TRADES), key=lambda x: x[1]["t"], default=None
    )
    summary.update(
        {
            "passed": len(passed),
            "passed_setups": passed,
            "night": datetime.fromtimestamp(now_ms / 1000, UTC).strftime("%Y-%m-%d"),
            "seconds": round(time.monotonic() - began),
            "tried_all": int(conn.execute("SELECT COUNT(*) FROM factory_tried").fetchone()[0]),
            "focus": focus,
            "best": None
            if best is None
            else {
                "name": best[0].name,
                "trades": best[1]["n"],
                "mean_r": best[1]["mean_r"],
                "t": best[1]["t"],
                "why_not": best[1].get("why_not", ""),
            },
        }
    )
    _set(conn, "factory_last", summary, now_ms)
    return summary
