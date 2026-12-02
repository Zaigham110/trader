"""The owner's trading guides as code (2026-12-02): the trade maths and the New York clock."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace as NS

import numpy as np
import pytest

from goldtrader.research import guides


def _minutes(bid_low, bid_high, spread=0.2):
    n = len(bid_low)
    lo, hi = np.array(bid_low, float), np.array(bid_high, float)
    mid = (lo + hi) / 2
    return NS(
        t=np.arange(n) * 60, bo=mid, bh=hi, bl=lo, bc=mid,
        ao=mid + spread, ah=hi + spread, al=lo + spread, ac=mid + spread, v=np.ones(n),
    )  # fmt: skip


def test_a_buy_is_entered_at_the_ask_and_the_stop_wins_inside_one_minute():
    m = _minutes([100, 100, 97, 100], [101, 101, 104, 101])
    # entry at minute 1: ask 100.7, stop 98.7, risk 2, target 104.7 (bid never gets there)
    assert guides.simulate(m, [(0, 1, 98.7)]) == [(1, -1.0)]
    assert guides.simulate(m, [(0, 1, 98.7)], 1.0) == [(1, -1.0)]  # both in minute 2: the stop
    m2 = _minutes([100, 100, 100, 100], [101, 101, 104, 101])
    assert guides.simulate(m2, [(0, 1, 98.7)], 1.0) == [(1, 1.0)]
    assert guides.simulate(m2, [(0, 1, 100.6)]) == []  # a stop inside 3 spreads is not taken
    assert guides.stats([(1, 1.0), (2, -1.0), (3, 2.0)])["won_pct"] == 67


def test_ten_in_new_york_follows_us_summer_time():
    assert guides.ny_ten_utc(date(2026, 1, 15)) % 86400 == 15 * 3600
    assert guides.ny_ten_utc(date(2026, 7, 15)) % 86400 == 14 * 3600
    assert guides.ny_ten_utc(date(2026, 3, 8)) % 86400 == 14 * 3600  # the second Sunday of March
    assert guides.ny_ten_utc(date(2026, 11, 1)) % 86400 == 15 * 3600  # the first Sunday of November


def test_the_live_guide_job_writes_one_paper_trade_from_the_tested_rule(monkeypatch):
    import sqlite3
    from datetime import UTC, datetime

    from goldtrader.brain import guide_ny10
    from goldtrader.db import migrate

    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn)
    t10 = guides.ny_ten_utc(date(2026, 12, 2))
    start = t10 - 4 * 86400
    n = (t10 + 3600 - start) // 60
    rng = np.random.default_rng(1)
    px = 4000 + np.cumsum(rng.normal(0, 0.3, n))
    for k in range(n):
        o, c = (px[k - 1] if k else px[0]), px[k]
        h, lo = max(o, c) + 0.2, min(o, c) - 0.2
        conn.execute(
            "INSERT INTO bars VALUES ('XAUUSDm',60,?,?,?,?,?,?,?,?,?,5,'synthetic')",
            (start + k * 60, o, h, lo, c, o + 0.2, h + 0.2, lo + 0.2, c + 0.2),
        )
    now_ms = (start + n * 60) * 1000
    assert guide_ny10.tick(conn, "XAUUSDm", (t10 - 600) * 1000) is None  # before 10:00: nothing
    # the rule itself is tested on the histories; here: whatever it says is what gets written
    last = n - 1
    monkeypatch.setattr(guides, "ny10", lambda f: [(last, 1, float(px[last]) - 5.0)])
    said = guide_ny10.tick(conn, "XAUUSDm", now_ms)
    assert said and "paper trade #1: long" in said
    side, entry, stop, target = conn.execute(
        "SELECT side, entry, stop, target FROM paper_trades WHERE agent='guide_ny10'"
    ).fetchone()
    assert side == "long" and target - entry == pytest.approx(2 * (entry - stop))
    assert guide_ny10.tick(conn, "XAUUSDm", now_ms + 60_000) is None  # one a day
    assert datetime.fromtimestamp(t10, UTC).hour == 15
