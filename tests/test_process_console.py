"""A paused console must not freeze a process: the log goes to a file, the watchdog never waits."""

from __future__ import annotations

import logging
import threading

from goldtrader.process import console
from goldtrader.process.watchdog import EXIT_CODE, Watchdog


def test_the_log_goes_to_a_file_in_the_state_folder(tmp_path):
    root = logging.getLogger()
    before = list(root.handlers), root.level
    try:
        path = console.setup("brain", tmp_path)
        logging.getLogger("x").info("hello %s", "there")
        for h in root.handlers:
            h.flush()
        assert path == tmp_path / "brain.log" and "INFO x hello there" in path.read_text("utf-8")
        assert len(root.handlers) == 1  # nothing is written to the console any more
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()
        for h in before[0]:
            root.addHandler(h)
        root.setLevel(before[1])


def test_the_watchdog_ends_the_process_even_when_the_log_is_blocked(tmp_path):
    blocked = threading.Event()

    class Stuck(logging.Handler):
        def emit(self, record):  # a console in selection mode: the write never returns
            blocked.wait(30)

    wd_log = logging.getLogger("goldtrader.process.watchdog")
    handler = Stuck()
    wd_log.addHandler(handler)
    now = [0.0]
    ended: list[int] = []
    dog = Watchdog(
        10, clock=lambda: now[0], terminate=ended.append, dump_path=tmp_path / "stuck.log"
    )
    try:
        now[0] = 11.0
        assert dog.check() is True
        assert ended == [EXIT_CODE] and "made no progress" in (tmp_path / "stuck.log").read_text()
    finally:
        blocked.set()
        wd_log.removeHandler(handler)
