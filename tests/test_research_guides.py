"""The owner's trading guides as code (2026-12-02): the trade maths and the New York clock."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace as NS

import numpy as np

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
