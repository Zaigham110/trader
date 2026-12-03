"""Email as the second way to reach the owner (owner: "Yes, add one", "Email via Gmail", 2026-12-03).

Telegram is blocked on the owner's internet line: the last alert that arrived was on 30 Nov, and
the daily reports of 1 and 2 Dec never left the PC. Gmail's mail server is reachable from the same
line, so alerts and reports now go out by email when Telegram fails.

`EmailSender` mails the owner's own address from the owner's own account (an app password, stored
with `goldctl secret-set`, never the account password). `FallbackSender` tries Telegram first and
email second; after a Telegram failure it goes straight to email for a while, so a blocked line
does not cost a timeout per message. Both have the shape the alert outbox expects and report a
failure as :class:`TelegramError`, so the outbox's retries work unchanged.

`BrainWatch` closes the other gap: the brain sends the alerts, so nobody was told when the brain
itself stopped (3 Dec, 40 minutes). It runs in the gateway process and mails the owner when the
brain's heartbeat goes quiet, and once more when it is back.
"""

from __future__ import annotations

import logging
import smtplib
import sqlite3
import threading
import time
from collections.abc import Callable, Sequence
from email.message import EmailMessage
from typing import Any

from goldtrader.notify.redact import Redactor
from goldtrader.notify.telegram import Button, TelegramError, TelegramSender

log = logging.getLogger(__name__)

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 465
SUBJECT_CHARS = 110
SKIP_PRIMARY_S = 900.0  # after a Telegram failure, this long straight to email
BRAIN_QUIET_S = 600.0  # the brain's own guard restarts a stuck loop after 420 s
BUTTON_NOTE = "\n\n(This message has buttons in Telegram only. Use the dashboard instead.)"


def subject_of(text: str, label: str) -> str:
    first = next((ln.strip() for ln in text.splitlines() if ln.strip()), "message")
    if len(first) > SUBJECT_CHARS:
        first = first[: SUBJECT_CHARS - 1] + "…"
    return f"[gold {label}] {first}"


class EmailSender:
    """Mail the owner. ``smtp`` is a factory ``(host, port, timeout) -> SMTP``; tests pass a fake."""

    def __init__(
        self,
        address: str,
        password: str,
        *,
        to: str | None = None,
        label: str = "demo",
        host: str = SMTP_HOST,
        port: int = SMTP_PORT,
        timeout_s: float = 15.0,
        smtp: Callable[..., Any] | None = None,
    ):
        if not address or not password:
            raise ValueError("email address and app password are required")
        self.address = address.strip()
        self._password = password.replace(" ", "")  # Google shows it in four spaced groups
        self.to = (to or address).strip()
        self.label = label
        self.host, self.port, self.timeout_s = host, port, timeout_s
        self._smtp = smtp or smtplib.SMTP_SSL
        self._redactor = Redactor([self._password])

    def __repr__(self) -> str:  # never show the password
        return "EmailSender(***)"

    def send(
        self, chat_id: int | str, text: str, *, buttons: Sequence[Sequence[Button]] | None = None
    ) -> str:
        msg = EmailMessage()
        msg["From"] = self.address
        msg["To"] = self.to
        msg["Subject"] = subject_of(text, self.label)
        msg.set_content(text + (BUTTON_NOTE if buttons else ""))
        try:
            with self._smtp(self.host, self.port, timeout=self.timeout_s) as s:
                s.login(self.address, self._password)
                s.send_message(msg)
        except Exception as e:  # noqa: BLE001 - any mail failure is one kind of failure here
            raise TelegramError(
                self._redactor.redact(f"email failed: {type(e).__name__}: {e}")[:300]
            ) from None
        return ""

    def edit_buttons(
        self, chat_id: int | str, message_id: str, buttons: Sequence[Sequence[Button]] | None
    ) -> None:
        return None  # an email has no buttons


class FallbackSender:
    """Telegram first, email when it fails. Raises only when both fail."""

    def __init__(
        self,
        primary: TelegramSender,
        secondary: TelegramSender,
        *,
        skip_s: float = SKIP_PRIMARY_S,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.primary, self.secondary = primary, secondary
        self.skip_s = skip_s
        self._clock = clock
        self._failed_at: float | None = None
        self.last_route = ""

    def send(
        self, chat_id: int | str, text: str, *, buttons: Sequence[Sequence[Button]] | None = None
    ) -> str:
        now = self._clock()
        if self._failed_at is None or now - self._failed_at >= self.skip_s:
            try:
                mid = self.primary.send(chat_id, text, buttons=buttons)
                self._failed_at = None
                self.last_route = "telegram"
                return mid
            except TelegramError as e:
                self._failed_at = now
                log.warning("telegram failed, sending by email: %s", e)
        mid = self.secondary.send(chat_id, text, buttons=buttons)
        self.last_route = "email"
        return mid

    def edit_buttons(
        self, chat_id: int | str, message_id: str, buttons: Sequence[Sequence[Button]] | None
    ) -> None:
        self.primary.edit_buttons(chat_id, message_id, buttons)


def brain_quiet_s(conn: sqlite3.Connection, now_ms: int) -> float | None:
    """Seconds since the brain last reported; None when it never has."""
    row = conn.execute("SELECT last_ms FROM heartbeats WHERE process='brain'").fetchone()
    return None if row is None else (now_ms - int(row[0])) / 1000.0


class BrainWatch:
    """Tell the owner when the brain goes quiet and when it is back. One message each way."""

    def __init__(
        self,
        sender: TelegramSender,
        chat_id: int | str,
        *,
        quiet_s: float = BRAIN_QUIET_S,
        every_s: float = 60.0,
    ):
        self.sender, self.chat_id = sender, chat_id
        self.quiet_s, self.every_s = quiet_s, every_s
        self.down = False
        self._told = False

    def check(self, conn: sqlite3.Connection, now_ms: int) -> str | None:
        """One look. Returns the message that was sent, or None."""
        quiet = brain_quiet_s(conn, now_ms)
        if quiet is None:
            return None
        if quiet >= self.quiet_s:
            self.down = True
            if self._told:
                return None
            text = (
                f"[CRITICAL] brain_stopped: the brain has not reported for {quiet / 60:.0f} "
                "minutes. No decisions are made and no alerts are sent until it runs again. "
                "The gateway still guards an open position (stop, limits)."
            )
        elif self.down:
            self.down = False
            if not self._told:
                return None
            text = "[INFO] brain_back: the brain is reporting again."
        else:
            return None
        try:
            self.sender.send(self.chat_id, text)
        except TelegramError as e:
            log.warning("brain watch could not send: %s", e)
            return None  # tried again at the next look
        self._told = self.down
        return text

    def run(self, db_path: str, stop: threading.Event) -> None:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
        try:
            while not stop.wait(self.every_s):
                try:
                    self.check(conn, int(time.time() * 1000))
                except Exception:  # noqa: BLE001 - the watch must outlive a locked database
                    log.exception("brain watch look failed")
        finally:
            conn.close()

    def start(self, db_path: str, stop: threading.Event) -> threading.Thread:
        t = threading.Thread(target=self.run, args=(db_path, stop), name="brain-watch", daemon=True)
        t.start()
        return t


def from_secrets(get_secret: Callable[..., str | None], label: str) -> EmailSender | None:
    """The email sender when the owner has stored both values, else None."""
    address = get_secret("EMAIL_ADDRESS", required=False)
    password = get_secret("EMAIL_APP_PASSWORD", required=False)
    if not address or not password:
        return None
    return EmailSender(address, password, label=label)
