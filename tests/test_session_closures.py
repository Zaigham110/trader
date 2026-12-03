"""Holiday closures: the market counts as closed between two UTC instants."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from goldtrader.config.schema import HoursConfig
from goldtrader.session.schedule import Schedule, ScheduleState

EVE = ("2026-12-24T18:00", "2026-12-27T23:05")


def _at(*a: int) -> datetime:
    return datetime(*a, tzinfo=UTC)


def test_a_holiday_closure_shuts_the_market_and_the_look_ahead_sees_it():
    plain = Schedule(HoursConfig())
    s = Schedule(HoursConfig(), closures=(EVE,))
    thu = _at(2026, 12, 24, 17, 0)  # a Thursday
    assert plain.seconds_to_close(thu) == 4 * 3600 + 58 * 60  # the daily break at 21:58
    assert s.state_at(thu) is ScheduleState.OPEN and s.seconds_to_close(thu) == 3600
    assert s.state_at(_at(2026, 12, 24, 18, 0)) is ScheduleState.CLOSED
    assert s.state_at(_at(2026, 12, 25, 10, 0)) is ScheduleState.CLOSED  # a Friday, open weekly
    assert plain.state_at(_at(2026, 12, 25, 10, 0)) is ScheduleState.OPEN
    assert s.seconds_to_close(_at(2026, 12, 25, 10, 0)) is None
    # it opens again on Sunday at the closure's end, and one change is reported once
    assert s.next_transition(_at(2026, 12, 24, 18, 0)) == (
        _at(2026, 12, 27, 23, 5),
        ScheduleState.OPEN,
    )
    got = [st for _, st in s.transitions(thu, max_days=5)]
    assert got[:2] == [ScheduleState.CLOSED, ScheduleState.OPEN]
    # days without a closure are as before
    mon = _at(2026, 12, 14, 12, 0)
    assert list(s.transitions(mon, max_days=3)) == list(plain.transitions(mon, max_days=3))
    with pytest.raises(ValueError):
        Schedule(HoursConfig(), closures=(("2026-12-25T00:00", "2026-12-24T00:00"),))
