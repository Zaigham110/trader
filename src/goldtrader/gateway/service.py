"""Gateway process loop (ARCHITECTURE §2.1, §3.2, §5; RISK_POLICY §3, §5).

Owns the terminal connection, the live market, the state builder, the execution engine, the
reconciler and the loopback intents API. Safety rules enforced here, in code, every step:
  * pre-break / close-only / closed with an open position → flatten (D-020);
  * drawdown at or beyond the limit → kill switch;
  * disconnected for longer than `kill_on_disconnect_min` with an unprotected position → kill switch;
  * critical spec change → fail closed (entries blocked) and incident;
  * reconcile every 60 s; heartbeat every 10 s; account snapshot every 60 s.
"""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from goldtrader.config.loader import config_hash, owner_hash
from goldtrader.config.schema import Config
from goldtrader.contracts import GatewayState, Intent, IntentResult
from goldtrader.db.repo import Repo
from goldtrader.execution.engine import ExecutionEngine
from goldtrader.execution.intents import IntentHandler
from goldtrader.execution.journal import Journal
from goldtrader.execution.reconciler import Reconciler
from goldtrader.gateway.api import GatewayAPI
from goldtrader.gateway.market import LiveMarket
from goldtrader.gateway.state import GatewayFlags, PnLTracker, Snapshot, StateBuilder
from goldtrader.mt5 import constants as K
from goldtrader.mt5.protocol import MT5Client
from goldtrader.mt5.spec import critical_changes, diff_specs, find_gold_symbol, read_spec
from goldtrader.session.calendar import Event
from goldtrader.session.state import SessionClock
from goldtrader.types import SessionState

log = logging.getLogger(__name__)
LINK_ALERT_AFTER_MS = 120_000  # a broker link down this long is reported to the owner


@dataclass
class GatewayCounters:
    steps: int = 0
    ticks: int = 0
    bars_closed: int = 0
    flattens: int = 0
    kills: int = 0
    stop_trails: int = 0
    reconciles: int = 0
    last_reconcile_ms: int = 0
    last_heartbeat_ms: int = 0
    last_account_ms: int = 0
    last_spec_check_ms: int = 0
    disconnected_since_ms: int | None = None
    link_down_since_ms: int | None = None  # no broker connection, or no prices while open
    link_alerted: bool = False
    last_error: str | None = None
    errors: int = 0
    discrepancies: list[str] = field(default_factory=list)


class GatewayService:
    def __init__(
        self,
        client: MT5Client,
        cfg: Config,
        repo: Repo,
        *,
        clock_ms: Callable[[], int] | None = None,
        token: str | None = None,
        port: int = 8750,
        events_fn: Callable[[], list[Event]] | None = None,
        start_api: bool = True,
        allow_live: bool = False,
    ) -> None:
        self.client = client
        self.allow_live = allow_live
        self.cfg = cfg
        self.repo = repo
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.token = token or secrets.token_hex(24)
        self.port = port
        self.events_fn = events_fn or (lambda: [])
        self.start_api = start_api
        self.flags = GatewayFlags()
        self.pnl = PnLTracker()
        self.counters = GatewayCounters()
        self._flatten_wait_until_ms = 0  # no flatten request before this (see `_safety`)
        self._flatten_refused = 0
        self._flatten_session: SessionState | None = None
        self._lock = threading.RLock()
        self.on_step = None  # called after every loop step (the watchdog's heartbeat, D-065)
        self._snapshot: Snapshot | None = None
        self._trail_state: dict[int, dict] = {}  # per open position: best price, back-off
        self._trades_seen = 0  # rowid of the last closed trade counted for the loss pause
        self.api: GatewayAPI | None = None
        self.started = False

    # ----------------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if not self.client.initialize():
            raise RuntimeError("MT5 initialize() failed")
        self._check_account()
        self.symbol = find_gold_symbol(self.client, preferred=self.cfg.account.symbol)
        self.client.symbol_select(self.symbol, True)
        self.spec = read_spec(self.client, self.symbol)
        prev = self.repo.latest_spec(self.symbol)
        changed = diff_specs(prev, self.spec) if prev else []
        crit = critical_changes(prev, self.spec) if prev else []
        self.repo.record_spec(self.spec, changed, bool(crit))
        self.repo.record_config(
            config_hash(self.cfg), owner_hash(self.cfg), "gateway", self.cfg.model_dump(mode="json")
        )
        self.market = LiveMarket(self.symbol, self.repo)
        self.market.preload(self.repo.load_bars(self.symbol, 60)[-30000:])
        self.clock = SessionClock(self.cfg.session)
        self.state = StateBuilder(
            self.client, self.spec, self.cfg, self.market, self.clock, self.flags, self.pnl
        )
        self.journal = Journal(
            self.repo.c,
            clock=self.clock_ms,
            point=self.spec.point,
            digits=self.spec.digits,
            contract_size=self.spec.trade_contract_size,
        )
        self.engine = ExecutionEngine(
            self.client, self.spec, self.cfg, self.journal, clock=self.clock_ms
        )
        self.handler = IntentHandler(self.engine, self._state_provider)
        self.reconciler = Reconciler(self.client, self.spec, self.journal, self.engine)
        if crit:
            self.flags.spec_ok = False
            self.journal.record_incident("spec_critical_change", "critical", ",".join(crit))
        if self.engine.killed:
            self.flags.kill_switch = True
        if self.start_api:
            self.api = GatewayAPI(
                self.token, self.view, self.handle_intent, self.health, port=self.port
            )
            self.api.start()
        self._seed_pnl()
        self.started = True
        self.step()

    def _check_account(self) -> None:
        """Refuse to run on the wrong kind of account (D-080). Real money needs three things that
        agree: a real account in the terminal, a live config (environment and mode), and the
        owner's ALLOW_LIVE secret. A demo config never runs on a real account, and a live config
        never runs on a demo account, whichever account the terminal happens to be logged in to."""
        acct = self.client.account_info()
        if acct is None:
            raise RuntimeError("account_info unavailable: cannot tell a demo from a real account")
        real = acct.trade_mode == K.ACCOUNT_TRADE_MODE_REAL
        live_cfg = self.cfg.account.environment == "live"
        if real and not (live_cfg and self.cfg.owner.mode == "live"):
            raise RuntimeError(
                "the terminal is logged in to a REAL account but this config is not a live one "
                "(account.environment and owner.mode must both be live); refusing to start"
            )
        if real and not self.allow_live:
            raise RuntimeError("real account: the ALLOW_LIVE secret is missing; refusing to start")
        if live_cfg and not real:
            raise RuntimeError(
                "this config is for a live account but the terminal is logged in to a demo "
                "account; refusing to start"
            )
        self.account_login = acct.login

    def _seed_pnl(self) -> None:
        """Day and week P&L (and so the daily and weekly loss limits) count from the start of the
        day and week, not from the last restart (D-077): take both baselines from the stored
        account snapshots. Never raises; without history `roll` uses the current equity."""
        try:
            acct = self.client.account_info()
            if acct is None:
                return
            now_s = self.clock_ms() // 1000
            day, week = PnLTracker.keys(now_s)
            self.pnl.seed(
                now_s,
                self.repo.equity_at(acct.login, day * 86_400_000),
                self.repo.equity_at(acct.login, (week * 7 - 3) * 86_400_000),
            )
            # The drawdown limit is measured from the equity high (RISK_POLICY §1), not from the
            # high since the last restart (D-079). An owner reset of the kill switch starts a new high.
            row = self.repo.c.execute(
                "SELECT MAX(closed_ms) FROM incidents WHERE kind='kill_switch' "
                "AND closed_ms IS NOT NULL"
            ).fetchone()
            since = int(row[0]) if row and row[0] else 0
            peak = self.repo.equity_peak_since(acct.login, since)
            if peak:
                self.pnl.equity_peak = max(self.pnl.equity_peak, peak)
        except Exception:  # noqa: BLE001
            log.exception("could not restore the day/week P&L baselines and the equity high")
        try:  # the loss pause: replay the latest closed trades so a restart keeps count and pause
            rows = self.repo.c.execute(
                "SELECT rowid, exit_ms, net_pnl FROM trades ORDER BY exit_ms DESC, rowid DESC LIMIT 50"
            ).fetchall()
            for _rowid, exit_ms, net in reversed(rows):
                self.pnl.note_trade_result(float(net), int(exit_ms), self.cfg)
            self._trades_seen = int(
                self.repo.c.execute("SELECT COALESCE(MAX(rowid), 0) FROM trades").fetchone()[0]
            )
        except Exception:  # noqa: BLE001
            log.exception("could not restore the consecutive-loss count")

    def _count_closed_trades(self) -> None:
        """Feed every newly booked trade to the consecutive-loss counter (RISK_POLICY §1: three
        losses in a row pause entries). Until D-079 nothing called it, so the pause never happened."""
        rows = self.repo.c.execute(
            "SELECT rowid, exit_ms, net_pnl FROM trades WHERE rowid > ? ORDER BY rowid",
            (self._trades_seen,),
        ).fetchall()
        for rowid, exit_ms, net in rows:
            self.pnl.note_trade_result(float(net), int(exit_ms), self.cfg)
            self._trades_seen = int(rowid)

    def stop(self) -> None:
        if self.api is not None:
            self.api.stop()
        self.client.shutdown()

    # ----------------------------------------------------------------------- API callbacks
    def view(self) -> GatewayState | None:
        with self._lock:
            return self._snapshot.view if self._snapshot else None

    def health(self) -> dict:
        c = self.counters
        return {
            "started": self.started,
            "steps": c.steps,
            "ticks": c.ticks,
            "bars_closed": c.bars_closed,
            "flattens": c.flattens,
            "kills": c.kills,
            "stop_trails": c.stop_trails,
            "reconciles": c.reconciles,
            "errors": c.errors,
            "last_error": c.last_error,
            "kill_switch": self.flags.kill_switch,
            "paused": self.flags.paused,
            "spec_ok": self.flags.spec_ok,
            "incident_open": self.flags.incident_open,
            "discrepancies": c.discrepancies[-10:],
            "config_hash": config_hash(self.cfg),
            "owner_hash": owner_hash(self.cfg),
        }

    def _state_provider(self):
        with self._lock:
            snap = self._snapshot or self._refresh()
        return snap.account, snap.market, snap.ctx

    def handle_intent(self, intent: Intent) -> IntentResult:
        with self._lock:
            self._refresh()
            result = self.handler.handle(intent)
            if intent.kind == "kill" and result.status == "executed":
                self.flags.kill_switch = True
                self.counters.kills += 1
            if intent.kind == "resume" and result.status == "executed":
                # owner-confirmed resume also clears the kill switch (RISK_POLICY §3 reset rule)
                was_killed = self.engine.killed
                self.engine.reset_kill(
                    owner_token_ok=intent.source in ("owner_confirmed", "system")
                )
                if was_killed and not self.engine.killed:
                    self.pnl.equity_peak = 0.0  # the owner's reset starts a new equity high
                self.flags.kill_switch = self.engine.killed
                self.counters.disconnected_since_ms = None
            if intent.kind in ("pause", "resume"):
                self.flags.paused = self.handler.paused
            if intent.kind == "enter" and result.status == "executed":
                self.pnl.note_order(self.clock_ms())
            return result

    # ----------------------------------------------------------------------- loop
    def _refresh(self) -> Snapshot:
        now = self.clock_ms()
        self.flags.incident_open = (
            self.journal.open_incident("kill_switch") is not None
            or self.journal.open_incident("spec_critical_change") is not None
            or self.journal.open_incident("stop_missing") is not None
        )
        acct = self.client.account_info()
        if acct is not None and acct.login != self.account_login:
            # someone switched account in the terminal: touch nothing; the watchdog ends
            # the process and the next start checks the new account from scratch
            raise RuntimeError(
                f"terminal account changed from {self.account_login} to {acct.login}"
            )
        snap = self.state.snapshot(now, self.events_fn())
        if snap is None:
            raise RuntimeError("account_info/terminal_info unavailable")
        self._snapshot = snap
        return snap

    def step(self) -> Snapshot | None:
        """One poll cycle. Never raises; errors are counted and the previous snapshot kept."""
        now = self.clock_ms()
        c = self.counters
        c.steps += 1
        try:
            with self._lock:
                tick = self.client.symbol_info_tick(self.symbol)
                if tick is not None:
                    c.ticks += 1
                    if self.market.on_tick(tick, now) is not None:
                        c.bars_closed += 1
                if self.market.flush_if_stale(now) is not None:
                    c.bars_closed += 1
                self._count_closed_trades()
                snap = self._refresh()
                if self._safety(snap, now):
                    snap = self._refresh()
                if self._trail(snap, now):
                    snap = self._refresh()
                if now - c.last_heartbeat_ms >= 10_000:
                    self.repo.heartbeat(
                        "gateway",
                        "ok" if snap.view.connected else "disconnected",
                        {"session": snap.session.value, "kill": self.flags.kill_switch},
                    )
                    c.last_heartbeat_ms = now
                if now - c.last_account_ms >= 60_000:
                    acct = self.client.account_info()
                    if acct is not None:
                        self.repo.record_account(acct)
                    c.last_account_ms = now
                if now - c.last_reconcile_ms >= 60_000:
                    rep = self.reconciler.run_once(now, atr=snap.market.atr)
                    c.reconciles += 1
                    c.last_reconcile_ms = now
                    if rep.discrepancies:
                        c.discrepancies.extend(rep.discrepancies)
                if now - c.last_spec_check_ms >= 86_400_000:
                    self._recheck_spec()
                    c.last_spec_check_ms = now
                return snap
        except Exception as e:  # the loop must survive anything
            c.errors += 1
            c.last_error = f"{type(e).__name__}: {e}"
            log.exception("gateway step failed")
            return None

    def _safety(self, snap: Snapshot, now: int) -> bool:
        """Apply the code safety rules; returns True when an action changed state."""
        r = self.cfg.owner.risk
        c = self.counters
        acted = False
        has_pos = len(snap.positions) > 0
        # 1. intraday flatten
        if (
            has_pos
            and snap.session
            in (SessionState.PRE_BREAK_BUFFER, SessionState.CLOSE_ONLY, SessionState.CLOSED)
            and not self.flags.kill_switch
        ):
            if snap.session is not self._flatten_session:  # a new state: ask at once
                self._flatten_session = snap.session
                self._flatten_wait_until_ms = 0
                self._flatten_refused = 0
            if (
                snap.market.trade_mode != K.SYMBOL_TRADE_MODE_DISABLED
                and now >= self._flatten_wait_until_ms
            ):
                results = self.engine.close_all("session_flatten")
                c.flattens += 1
                acted = True
                if results and not any(x.status == "executed" for x in results):
                    # The broker refuses (market closed). Found 2026-11-30: a short left open by
                    # an early holiday close was asked to close every 5 seconds all weekend,
                    # 27,380 refused requests. Wait longer after each refusal: up to 1 minute
                    # while closes are still expected, 15 minutes once the market is closed.
                    self._flatten_refused += 1
                    cap = 900_000 if snap.session is SessionState.CLOSED else 60_000
                    wait = min(cap, 5_000 * 2 ** min(self._flatten_refused, 8))
                    self._flatten_wait_until_ms = now + wait
                else:
                    self._flatten_wait_until_ms = 0
                    self._flatten_refused = 0
        # 2. drawdown kill
        base = (
            snap.account.live_start_equity
            if self.cfg.owner.profile == "micro_live"
            else snap.account.equity_peak
        )
        if (
            base > 0
            and (base - snap.account.equity) / base * 100.0 >= r.max_drawdown_pct
            and not self.flags.kill_switch
        ):
            self.engine.kill(f"drawdown {((base - snap.account.equity) / base * 100.0):.1f}%")
            self.flags.kill_switch = True
            c.kills += 1
            acted = True
        # 3. disconnect with unprotected position
        if not snap.view.connected:
            if c.disconnected_since_ms is None:
                c.disconnected_since_ms = now
            unprotected = any(p.sl == 0 for p in snap.positions)
            if (
                unprotected
                and now - c.disconnected_since_ms >= r.kill_on_disconnect_min * 60_000
                and not self.flags.kill_switch
            ):
                self.engine.kill("disconnected with unprotected position")
                self.flags.kill_switch = True
                c.kills += 1
                acted = True
        else:
            c.disconnected_since_ms = None
        self._link_alert(snap, now)
        return acted

    def _link_alert(self, snap: Snapshot, now: int) -> None:
        """Tell the owner when the broker link is down (D-088). On 2026-11-24 the PC lost its
        Wi-Fi for ten minutes with a position open and nobody was told: the gateway process was
        alive, so the "gateway has not reported" alert had no reason to fire. One alert per
        outage, and one when it ends. With the internet down the alert is delivered on return."""
        c = self.counters
        down = not snap.view.connected or snap.session is SessionState.STALE
        if down:
            if c.link_down_since_ms is None:
                c.link_down_since_ms = now
            if not c.link_alerted and now - c.link_down_since_ms >= LINK_ALERT_AFTER_MS:
                what = (
                    "The MT5 terminal has lost its connection to the broker"
                    if not snap.view.connected
                    else "No prices have arrived from the broker"
                )
                n = len(snap.positions)
                held = (
                    "No position is open."
                    if n == 0
                    else f"{n} open position(s): "
                    + (
                        "the stop is held at the broker."
                        if all(p.sl != 0 for p in snap.positions)
                        else "AT LEAST ONE HAS NO STOP."
                    )
                )
                self.journal.alert(
                    "critical",
                    "broker_link_lost",
                    f"{what} for {LINK_ALERT_AFTER_MS // 60_000} minutes. No new trades can be "
                    f"opened and stops cannot be moved until it is back. {held}",
                )
                c.link_alerted = True
            return
        if c.link_alerted and c.link_down_since_ms is not None:
            mins = (now - c.link_down_since_ms) / 60_000
            self.journal.alert(
                "info",
                "broker_link_restored",
                f"The broker link is back after {mins:.0f} minutes. Trading decisions resume.",
            )
        c.link_down_since_ms, c.link_alerted = None, False

    def _trail(self, snap: Snapshot, now: int) -> bool:
        """Trailing stop (D-076): once a trade has been `trail_after_r` x its original stop distance
        in profit, keep the broker's stop `trail_distance_r` x that distance behind the best price
        seen. Every move goes through `check_stop_move`, so a stop only ever moves toward profit.
        Returns True when a stop was moved. Never raises: a trailing fault must not stop the loop."""
        r = self.cfg.owner.risk
        state = self._trail_state
        if (r.trail_distance_r <= 0 and not r.trail_by_bundle) or not snap.positions:
            state.clear()
            return False
        acted = False
        try:
            for pid in [k for k in state if k not in {p.ticket for p in snap.positions}]:
                del state[pid]
            for p in snap.positions:
                st = state.get(p.ticket)
                if st is None:
                    row = self.repo.c.execute(
                        "SELECT initial_stop, bundle_id FROM positions WHERE position_id=?",
                        (p.ticket,),
                    ).fetchone()
                    initial = float(row[0]) if row and row[0] else 0.0
                    # a lab rule's positions trail at the rule's own distance (D-097)
                    after_r, dist_r = r.trail_by_bundle.get(
                        row[1] if row else None, (r.trail_after_r, r.trail_distance_r)
                    )
                    st = state[p.ticket] = {
                        "dist0": abs(p.price_open - initial) if initial > 0 else 0.0,
                        "best": p.price_open,
                        "wait_until": 0,
                        "after": after_r * 1.0,
                        "dist": dist_r * 1.0,
                    }
                long = p.side == "long"
                px = snap.market.bid if long else snap.market.ask
                if st["dist0"] <= 0 or st["dist"] <= 0 or p.sl <= 0 or not px or px <= 0:
                    continue
                st["best"] = max(st["best"], px) if long else min(st["best"], px)
                gain = st["best"] - p.price_open if long else p.price_open - st["best"]
                if gain < st["after"] * st["dist0"] or now < st["wait_until"]:
                    continue
                trail = st["dist"] * st["dist0"]
                new = round(st["best"] - trail if long else st["best"] + trail, self.spec.digits)
                better = new - p.sl if long else p.sl - new
                if better < max(0.1 * trail, 10 * self.spec.point):
                    continue  # not worth a broker request yet
                res = self.engine.move_stop(
                    p.ticket, new, snap.market, snap.ctx, intent_id=f"trail:{p.ticket}:{now}"
                )
                if res.status == "executed":
                    self.counters.stop_trails += 1
                    acted = True
                else:
                    st["wait_until"] = now + 60_000  # refused or failed: do not hammer the broker
        except Exception as e:  # noqa: BLE001
            self.counters.errors += 1
            self.counters.last_error = f"trail: {type(e).__name__}: {e}"
            log.exception("trailing stop failed")
        return acted

    def _recheck_spec(self) -> None:
        live = read_spec(self.client, self.symbol)
        crit = critical_changes(self.spec, live)
        changed = diff_specs(self.spec, live)
        if changed:
            self.repo.record_spec(live, changed, bool(crit))
        if crit:
            self.flags.spec_ok = False
            self.journal.record_incident("spec_critical_change", "critical", ",".join(crit))
            self.journal.alert("critical", "spec_critical_change", f"symbol spec changed: {crit}")

    def run(self, stop: threading.Event) -> None:
        d = self.cfg.data
        while not stop.is_set():
            snap = self.step()
            # Only a step that worked counts as progress (D-075). A step that fails returns None;
            # when every step fails (the terminal link is gone) the watchdog must see a stuck loop.
            if self.on_step is not None and snap is not None:
                self.on_step()
            closed = snap is None or snap.session in (SessionState.CLOSED, SessionState.STALE)
            stop.wait((d.tick_poll_closed_s * 1000 if closed else d.tick_poll_ms) / 1000.0)
