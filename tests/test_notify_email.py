"""Email as the second route to the owner, and the watch on the brain's heartbeat."""

import sqlite3

import pytest

from goldtrader.notify.email import (
    BrainWatch,
    EmailSender,
    FallbackSender,
    from_secrets,
    subject_of,
)
from goldtrader.notify.telegram import Button, FakeTelegramSender, TelegramError


class FakeSmtp:
    log: list = []
    fail: Exception | None = None

    def __init__(self, host, port, timeout=None):
        self.host, self.port = host, port

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def login(self, user, password):
        if FakeSmtp.fail:
            raise FakeSmtp.fail
        FakeSmtp.log.append(("login", user, password))

    def send_message(self, msg):
        FakeSmtp.log.append(("send", msg))


@pytest.fixture(autouse=True)
def _clean():
    FakeSmtp.log = []
    FakeSmtp.fail = None


def test_the_mail_goes_from_the_owner_to_the_owner_with_the_first_line_as_subject():
    s = EmailSender("me@example.com", "abcd efgh ijkl mnop", label="demo", smtp=FakeSmtp)
    s.send(0, "[INFO] daily_report: Thursday\nline two")
    assert FakeSmtp.log[0] == ("login", "me@example.com", "abcdefghijklmnop")
    msg = FakeSmtp.log[1][1]
    assert msg["From"] == msg["To"] == "me@example.com"
    assert msg["Subject"] == "[gold demo] [INFO] daily_report: Thursday"
    assert "line two" in msg.get_content()


def test_a_long_first_line_is_cut_and_buttons_get_a_note():
    assert len(subject_of("x" * 500, "demo")) < 130
    s = EmailSender("me@example.com", "pw", smtp=FakeSmtp)
    s.send(0, "Confirm?", buttons=[[Button("Yes", "y")]])
    assert "dashboard" in FakeSmtp.log[1][1].get_content()


def test_a_mail_failure_is_reported_without_the_password():
    FakeSmtp.fail = RuntimeError("bad login for secretpw")
    s = EmailSender("me@example.com", "secretpw", smtp=FakeSmtp)
    with pytest.raises(TelegramError) as e:
        s.send(0, "hello")
    assert "secretpw" not in str(e.value) and "email failed" in str(e.value)
    assert "secretpw" not in repr(s)


def test_telegram_first_then_email_and_a_failed_telegram_is_skipped_for_a_while():
    now = [0.0]
    tg, mail = FakeTelegramSender(), FakeTelegramSender()
    f = FallbackSender(tg, mail, skip_s=900, clock=lambda: now[0])
    f.send(1, "a")
    assert (len(tg.sent), len(mail.sent), f.last_route) == (1, 0, "telegram")
    tg.fail_next = 5
    f.send(1, "b")
    assert (len(mail.sent), f.last_route, tg.fail_next) == (1, "email", 4)
    now[0] = 100.0
    f.send(1, "c")  # straight to email: Telegram is not tried again yet
    assert (len(mail.sent), tg.fail_next) == (2, 4)
    now[0] = 1000.0
    tg.fail_next = 0
    f.send(1, "d")
    assert (len(tg.sent), f.last_route) == (2, "telegram")


def test_both_routes_failing_raises_so_the_outbox_retries():
    tg, mail = FakeTelegramSender(fail_next=1), FakeTelegramSender(fail_next=1)
    with pytest.raises(TelegramError):
        FallbackSender(tg, mail).send(1, "a")


def _hb(last_ms: int | None) -> sqlite3.Connection:
    c = sqlite3.connect(":memory:")
    c.execute("CREATE TABLE heartbeats(process TEXT PRIMARY KEY, last_ms INTEGER)")
    if last_ms is not None:
        c.execute("INSERT INTO heartbeats VALUES ('brain', ?)", (last_ms,))
    return c


def test_the_owner_is_told_once_when_the_brain_goes_quiet_and_once_when_it_is_back():
    out = FakeTelegramSender()
    w = BrainWatch(out, 1, quiet_s=600)
    c = _hb(0)
    assert w.check(c, 300_000) is None  # 5 minutes: the brain's own guard still has time
    assert "brain_stopped" in (w.check(c, 700_000) or "")
    assert w.check(c, 800_000) is None  # not repeated
    c.execute("UPDATE heartbeats SET last_ms=900000")
    assert "brain_back" in (w.check(c, 905_000) or "")
    assert w.check(c, 910_000) is None
    assert len(out.sent) == 2


def test_a_failed_warning_is_tried_again_and_a_brain_never_seen_is_not_reported():
    out = FakeTelegramSender(fail_next=1)
    w = BrainWatch(out, 1, quiet_s=600)
    assert w.check(_hb(None), 10**9) is None
    c = _hb(0)
    assert w.check(c, 700_000) is None  # the send failed
    assert "brain_stopped" in (w.check(c, 760_000) or "")


def test_no_stored_values_means_no_email_sender():
    assert from_secrets(lambda name, required=True: None, "demo") is None
    got = from_secrets(lambda name, required=True: "x@example.com", "demo")
    assert isinstance(got, EmailSender)
