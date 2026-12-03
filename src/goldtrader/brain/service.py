"""Brain process loop (ARCHITECTURE §2.2): scheduler → decision cycle, trade review, alerts,
heartbeat. No MT5 access; the gateway is reached only through its loopback API (AGENTS §1).
"""

from __future__ import annotations

import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from goldtrader.bots.registry import BotRegistry
from goldtrader.brain.cycle import DecisionCycle
from goldtrader.brain.features import DbFeatures
from goldtrader.brain.floor import guidance_line
from goldtrader.brain.scheduler import Job, Scheduler
from goldtrader.config.schema import Config
from goldtrader.db.repo import Repo
from goldtrader.bots.common import BotContext
from goldtrader.feeds.calendar_store import CalendarRefresher, CalendarStore
from goldtrader.feeds.cot import REFRESH_HOURS, CotRefresher, CotStore
from goldtrader.feeds.news import NewsFetcher, NewsStore, news_for_research
from goldtrader.gateway.api import GatewayClient
from goldtrader.llm.provider import ModelProvider
from goldtrader.llm.store import LLMStore
from goldtrader.notify.alerts import AlertDispatcher
from goldtrader.notify.telegram import TelegramSender
from goldtrader.report import veto

log = logging.getLogger(__name__)

PAPER_EXPERIMENT = "paper"  # shadow_trades.experiment_id of owner paper candidates (D-059)
# After starting the Researcher's process, give it this long to load the history and take the
# request before another may be started for the same queue.
RESEARCHER_START_GAP_MS = 10 * 60_000
MEETING_AT_UTC = "22:30"  # inside the daily market break
MEETING_START_GAP_MS = 3 * 60_000  # a started meeting needs a moment to mark itself


def _spawn_detached(cmd: list[str]) -> object:
    """Start the nightly learning run outside this process."""
    import subprocess

    return subprocess.Popen(  # noqa: S603 - fixed argv built by this module
        cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL
    )


class BrainService:
    def __init__(
        self,
        cfg: Config,
        repo: Repo,
        gateway: GatewayClient,
        provider: ModelProvider | None,
        *,
        sender: TelegramSender | None = None,
        owner_chat_id: int | None = None,
        clock_ms: Callable[[], int] | None = None,
        cycle_every_s: int = 300,
        chat_updates=None,
        alert_sender: TelegramSender | None = None,
        config_path=None,
        feed_fetch=None,
        cot_fetch=None,
        spawn=None,
    ) -> None:
        self.cfg = cfg
        self.repo = repo
        self.gateway = gateway
        self.config_path = config_path
        self.provider_name = (
            "anthropic" if type(provider).__name__ == "AnthropicProvider" else "none"
        )
        self.spawn = spawn or _spawn_detached
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        enabled = [s for s in cfg.strategies if s.enabled]
        if not enabled:
            raise ValueError("no enabled strategy in config")
        self.strat = enabled[0]
        self.store = LLMStore(repo.c)
        self.registry = BotRegistry(
            cfg, provider, self.store, repo.c, strat=self.strat, clock_ms=self.clock_ms
        )
        self.feats = DbFeatures(
            repo, cfg.account.symbol, self.strat, clock=lambda: self.clock_ms() / 1000.0
        )
        self._last_state = None
        # learning (Phase 6): nightly job, shadow feed and the limited-live router (D-047)
        from goldtrader.brain.learning_job import LearningJob
        from goldtrader.types import SymbolSpec

        spec = SymbolSpec(
            name=cfg.account.symbol,
            digits=2,
            point=0.01,
            trade_tick_size=0.01,
            trade_tick_value=1.0,
            trade_contract_size=100.0,
            volume_min=0.01,
            volume_max=200.0,
            volume_step=0.01,
            volume_limit=0.0,
            trade_stops_level=0,
            trade_freeze_level=0,
            trade_mode=4,
            trade_exemode=2,
            filling_mode=3,
            swap_mode=1,
            swap_long=0.0,
            swap_short=0.0,
            swap_rollover3days=3,
            margin_initial=0.0,
            margin_hedged=0.0,
            currency_base="XAU",
            currency_profit="USD",
            currency_margin="USD",
            spread=20,
            spread_float=True,
        )
        live_spec = repo.latest_spec(cfg.account.symbol)
        self.learning = LearningJob(
            cfg,
            repo,
            self.strat,
            self.clock_ms,
            spec=live_spec or spec,
            frame_fn=lambda: self.feats._frame(),
        )
        self._last_shadow_bar: int | None = None
        self.cycle = DecisionCycle(
            cfg,
            self.strat,
            self.registry,
            gateway,
            repo.c,
            features_fn=lambda: self.feats.features(self._last_state),
            signal_fn=self.feats.signal,
            news_fn=self._recent_news,
            trades_fn=self._recent_trades,
            lessons_fn=self._lessons,
            calibration_fn=self._calibration,
            clock_ms=self.clock_ms,
            event_fn=self._next_event,
            positioning_fn=lambda: self.cot_store.line(self.clock_ms()),
            signals_fn=self._channel_signals,
        )
        self.dispatcher = None
        # alerts may have a second route (email) that the chat does not use
        out = alert_sender or sender
        if out is not None and (owner_chat_id is not None or alert_sender is not None):
            self.dispatcher = AlertDispatcher(
                repo.c,
                out,
                owner_chat_id if owner_chat_id is not None else 0,
                critical_kinds={"kill_switch", "stop_missing", "spec_critical_change"},
            )
        # feeds (D-038): news -> Research bot; calendar -> events table read by the gateway
        self.news_store = NewsStore(repo.c)
        # slow positioning context (D-060): CFTC gold futures report, polled twice a day
        self.cot_store = CotStore(repo.c)
        self.cot_refresher = CotRefresher(
            self.cot_store,
            self.clock_ms,
            # a caller that injects the feed transport (tests) must not reach the network
            fetch=cot_fetch or ((lambda _url: "[]") if feed_fetch is not None else None),
        )
        self.last_cot: tuple[int, str | None] = (0, None)
        self.calendar_store = CalendarStore(repo.c)
        fetch_kw = {"fetch": feed_fetch} if feed_fetch is not None else {}
        self.news_fetcher = NewsFetcher(cfg.feeds, self.news_store, self.clock_ms, **fetch_kw)
        self.calendar_refresher = CalendarRefresher(
            cfg.feeds,
            self.calendar_store,
            self.clock_ms,
            fix_times_london=tuple(cfg.session.fix_times_london),
            **fetch_kw,
        )
        # chat (D-039): only with a sender, an updates transport and the owner chat id
        self.chat = None
        if (
            sender is not None
            and chat_updates is not None
            and owner_chat_id is not None
            and cfg.chat.enabled
        ):
            from goldtrader.chat.telegram_loop import ChatService

            self.chat = ChatService(
                cfg,
                repo.c,
                provider,
                self.store,
                gateway,
                sender,
                chat_updates,
                owner_chat_id,
                self.clock_ms,
                features_fn=lambda: self.feats.features(self._last_state),
                config_path=config_path,
            )
        # dashboard chat (D-057): questions typed into the local page; needs no Telegram
        self.dashboard_chat = None
        if cfg.chat.enabled:
            from goldtrader.chat.local import DashboardChatService

            self.dashboard_chat = DashboardChatService(
                cfg,
                repo.c,
                provider,
                self.store,
                gateway,
                self.clock_ms,
                features_fn=lambda: self.feats.features(self._last_state),
                config_path=config_path,
            )
        from goldtrader.brain.lab_live import LabLive

        self.lab_live = LabLive(cfg, repo, gateway, self.clock_ms, self.feats.features)
        from goldtrader.brain.head_trader import HeadTrader

        self.head = HeadTrader(
            cfg,
            repo,
            gateway,
            provider,
            self.store,
            self.clock_ms,
            self.feats.features,
            news_fn=self._recent_news,
            event_fn=self._next_event,
        )
        self.scheduler = Scheduler(clock=lambda: self.clock_ms() / 1000.0, on_slow=self._slow_job)
        # Real time (D-072): look at every 1-minute bar as it closes and decide at once when
        # the rule gives a signal, instead of noticing one bar in five. Registered first so a
        # triggered cycle runs in the same tick.
        self._watched_bar: int | None = None
        self._slow_said: dict[str, int] = {}
        self._researcher_started_ms = -RESEARCHER_START_GAP_MS
        self._researcher_orphans_checked = False
        self._meeting_started_ms = -MEETING_START_GAP_MS
        self.scheduler.add(Job("bar_watch", self._bar_watch_job, every_seconds=2))
        if self.head.enabled:  # D-098: the Head trader decides; the signal cycle does not run
            self.scheduler.add(Job("head_trader", self._head_job, every_seconds=2))
            # the Researcher answers its questions in a process of its own (hours of backtests)
            self.scheduler.add(Job("researcher", self._researcher_job, every_seconds=60))
            # the floor meeting (step 3): each evening in the market break, and when called
            self.scheduler.add(
                Job(
                    "floor_meeting",
                    self._meeting_job,
                    daily_at_utc=MEETING_AT_UTC,
                    only_when=self._meeting_day,
                )
            )
            self.scheduler.add(Job("meeting_watch", self._meeting_watch_job, every_seconds=60))
        else:
            self.scheduler.add(
                Job(
                    "cycle",
                    self._cycle_job,
                    every_seconds=cycle_every_s,
                    only_when=self._gateway_open,
                )
            )
        self._lab_bar: int | None = None
        if self.lab_live.rules:
            self.scheduler.add(
                Job("lab_live", self._lab_live_job, every_seconds=2, only_when=self._gateway_open)
            )
        self.scheduler.add(Job("news", self._news_job, every_seconds=cfg.feeds.poll_minutes * 60))
        self.scheduler.add(
            Job(
                "calendar",
                self._calendar_job,
                every_seconds=cfg.feeds.calendar_refresh_hours * 3600,
            )
        )
        if not self.head.enabled:
            # 2026-12-02 restructure: these three serve the signal cycle, which does not run
            # while the Head trader is on. The weekly research was a 15-minute call on the top
            # model inside this loop, the nightly pipeline has no time limit, and nobody read
            # the veto report. Their code stays; they are not scheduled.
            self.scheduler.add(
                Job(
                    "weekly_research",
                    self._weekly_research_job,
                    daily_at_utc="06:00",
                    only_when=self._is_sunday,
                )
            )
            self.scheduler.add(Job("learning", self._learning_job, daily_at_utc="23:30"))
            self.scheduler.add(Job("veto_report", self._veto_report_job, every_seconds=900))
        self.scheduler.add(Job("cot", self._cot_job, every_seconds=REFRESH_HOURS * 3600))
        self.scheduler.add(Job("golive", self._golive_job, every_seconds=900))
        # the company's daily statement: kept fresh for the page, sent to the owner once a day
        self.scheduler.add(Job("company", self._company_job, every_seconds=900))
        if self.head.enabled:
            # the CEO agent decides before the report is sent, so its note is in it
            self.scheduler.add(Job("ceo", self._ceo_job, daily_at_utc="22:45"))
        self.scheduler.add(Job("daily_report", self._daily_report_job, daily_at_utc="22:50"))
        if self.head.enabled:
            # the setup factory: thousands of setups tested by code each evening, in a process
            # of its own, done before the meeting and the daily report
            self.scheduler.add(Job("setup_factory", self._factory_job, daily_at_utc="21:00"))
            # the Researcher reads the factory's night and plans the next one (brain/direction.py)
            self.scheduler.add(Job("direction", self._direction_job, every_seconds=300))
        if self.head.enabled and self.cfg.head_trader.paper_book:
            # the owner's 10:00 New York guide, followed on paper only (D-105)
            self.scheduler.add(Job("guide_ny10", self._guide_job, every_seconds=60))
        self.scheduler.add(Job("learning_loop", self._learning_loop_job, every_seconds=300))
        self.scheduler.add(Job("shadow", self._shadow_job, every_seconds=60))
        self.scheduler.add(Job("review", self._review_job, every_seconds=60))
        self.scheduler.add(Job("alerts", self._alerts_job, every_seconds=10))
        self.scheduler.add(Job("heartbeat", self._heartbeat_job, every_seconds=10))
        self.scheduler.add(Job("gateway_watch", self._gateway_watch_job, every_seconds=60))
        if cfg.lab.enabled:
            self.scheduler.add(Job("lab", self._lab_job, daily_at_utc=cfg.lab.at_utc))
        self.scheduler.add(Job("dashboard_commands", self._dashboard_commands_job, every_seconds=1))
        if self.chat is not None:
            self.scheduler.add(
                Job("chat", self._chat_job, every_seconds=max(1, cfg.chat.poll_seconds))
            )
        if self.dashboard_chat is not None:
            self.scheduler.add(Job("dashboard_chat", self._dashboard_chat_job, every_seconds=1))
        self.last_cycle = None
        self.reviewed: set[str] = set()
        self.last_news: dict = {}
        self.last_calendar: dict = {}

    # ------------------------------------------------------------------ jobs
    def _gateway_open(self) -> bool:
        st = self.gateway.state()
        self._last_state = st
        return st is not None and st.session == "OPEN" and st.entries_allowed and not st.kill_switch

    def _bar_watch_job(self) -> None:
        t = self.feats.latest_bar_time()
        if t is None or t == self._watched_bar:
            return
        first, self._watched_bar = self._watched_bar is None, t
        if first:
            return  # the bar that was already there at start is not news
        self.feats.refresh()
        if self.clock_ms() / 1000.0 - (t + 60) > 30:
            return  # an old bar arriving late (refill after an outage) is not a signal
        if self.feats.signal() != 0:
            self.scheduler.trigger("cycle")

    def _lab_live_job(self) -> None:
        """D-097: lab rules the owner put on the demo account look at each fresh 1-minute bar.
        A job of its own, after the cycle, so the main strategy's entry never waits for it."""
        t = self.feats.latest_bar_time()
        if t is None or t == self._lab_bar:
            return
        first, self._lab_bar = self._lab_bar is None, t
        if first or self.clock_ms() / 1000.0 - (t + 60) > 30:
            return
        try:
            for bundle, outcome in self.lab_live.on_bar(t):
                log.info("lab rule %s signal: %s", bundle, outcome)
        except Exception:  # noqa: BLE001 - a lab rule must never stop the brain
            log.exception("lab rules failed")

    def _head_job(self) -> None:
        st = self.gateway.state()
        self._last_state = st
        # Whenever the market trades, not only when new entries are allowed: around news, the
        # fix and the daily break it must still see its alarms and manage an open position.
        # New entries stay blocked by the gate in those windows.
        if st is None or st.session in ("CLOSED", "STALE"):
            return
        self.head.step(st)

    def _cycle_job(self) -> None:
        self.last_cycle = self.cycle.run_once()

    def _review_job(self) -> None:
        rows = self.repo.c.execute(
            "SELECT t.* FROM trades t LEFT JOIN postmortems p ON p.trade_id = t.trade_id "
            "WHERE p.id IS NULL ORDER BY t.exit_ms LIMIT 5"
        ).fetchall()
        for r in rows:
            trade = dict(r)
            if trade["trade_id"] in self.reviewed:
                continue
            self.reviewed.add(trade["trade_id"])
            self.cycle.review_closed_trade(trade)

    def _news_job(self) -> None:
        """Fetch feeds, then run the Research bot on unprocessed items and mark them processed."""
        self.last_news = self.news_fetcher.run_once()
        items = news_for_research(self.news_store, limit=20)
        if not items:
            return
        now = self.clock_ms()
        ctx = BotContext(
            features=self.feats.features(self._last_state),
            gateway_state=self._last_state,
            signal_side=0,
            now_ms=now,
            cfg=self.cfg,
            news_items=items,
            guidance=guidance_line(self.repo.c, "research"),
        )
        self.registry.run("research", ctx)
        self.news_store.mark_processed([i["item_id"] for i in items], now)

    def _learning_job(self) -> None:
        self.learning.nightly()

    def _shadow_job(self) -> None:
        """Feed each newly closed 1-minute bar to the shadow ledger with the session state."""
        self._sync_paper_candidates()
        if not self.learning.shadow.bundles:  # a property (list of ids), not a method
            return
        df = self.feats._frame()
        if df is None or df.empty:
            return
        last = df.iloc[-1]
        t = int(last["time"])
        if self._last_shadow_bar is not None and t <= self._last_shadow_bar:
            return
        self._last_shadow_bar = t
        st = self._last_state or self.gateway.state()
        session = st.session if st is not None else "CLOSED"
        entries = bool(st.entries_allowed) if st is not None else False
        self.learning.shadow.on_bar(last, self.feats.features(st), session, entries)

    def _is_sunday(self) -> bool:
        return datetime.fromtimestamp(self.clock_ms() / 1000, UTC).weekday() == 6

    def _weekly_research_job(self) -> None:
        """Weekly hypothesis generation (LEARNING_SYSTEM §3.1); intake happens in the learning job."""
        now = self.clock_ms()
        ctx = BotContext(
            features=self.feats.features(self._last_state),
            gateway_state=self._last_state,
            signal_side=0,
            now_ms=now,
            cfg=self.cfg,
            recent_trades=self._recent_trades(),
            lessons=self.registry.lessons(10),
        )
        self.registry.run("weekly_research", ctx)

    def _calendar_job(self) -> None:
        self.last_calendar = self.calendar_refresher.run_once()

    def _chat_job(self) -> None:
        """Poll Telegram. A failed poll blocks this single-threaded loop for the whole network
        timeout, so after a failure wait a minute before trying again."""
        if self.chat is None:
            return
        now = self.clock_ms()
        if now < getattr(self, "_chat_retry_ms", 0):
            return
        if self.chat.poll_once(timeout_s=0) == ["error:get_updates"]:
            self._chat_retry_ms = now + 60_000

    def _sync_paper_candidates(self) -> None:
        """Register the owner's active paper candidates (D-059) with the shadow ledger and drop
        the ones switched off. Simulation only: the ledger has no path to an order."""
        try:
            rows = self.repo.c.execute(
                "SELECT bundle_id, kind, params_json, active FROM paper_candidates"
            ).fetchall()
        except Exception:  # noqa: BLE001 - table missing on an old database
            return
        have = set(self.learning.shadow.bundles)
        for r in rows:
            bid = r["bundle_id"]
            if r["active"] and bid not in have:
                try:
                    self.learning.shadow.register(
                        PAPER_EXPERIMENT, bid, r["kind"], json.loads(r["params_json"])
                    )
                    log.info("paper candidate registered: %s", bid)
                except Exception:  # noqa: BLE001 - a bad row must not stop the shadow feed
                    log.exception("paper candidate %s could not be registered", bid)
            elif not r["active"] and bid in have:
                self.learning.shadow.unregister(bid)

    def _cot_job(self) -> None:
        self.last_cot = self.cot_refresher.run_once()

    def _veto_report_job(self) -> None:
        """Refresh the stored "do the AI vetoes help?" report the dashboard reads (D-060)."""
        now = self.clock_ms()
        veto.store(
            self.repo.c, veto.REPORT_NAME, veto.build(self.repo.c, self.cfg, self.strat, now), now
        )

    def _guide_job(self) -> None:
        """The 10:00 New York guide on paper: no order, no AI call."""
        from goldtrader.brain import guide_ny10

        now = self.clock_ms()
        try:
            said = guide_ny10.tick(self.repo.c, self.cfg.account.symbol, now)
            if said:
                self.repo.c.execute(
                    "INSERT INTO agent_activity(at_ms, agent, kind, text) VALUES (?,?,?,?)",
                    (now, "researcher", "note", said),
                )
        except Exception:  # noqa: BLE001 - a paper record must never stop the loop
            log.exception("guide_ny10 failed")

    def _golive_job(self) -> None:
        """The go-live checklist for the dashboard's Risk & health page (D-083); the dashboard
        itself loads no trading code, so it reads the stored result."""
        now = self.clock_ms()
        try:
            from goldtrader.report.scorecard import go_live_checklist

            checks = go_live_checklist(self.repo.c, self.cfg, now)
            body = {"checks": [{"name": n, "ok": bool(ok), "detail": d} for n, ok, d in checks]}
            veto.store(self.repo.c, "golive", body, now)
        except Exception:  # noqa: BLE001 - a report must never stop the loop
            log.exception("go-live checklist failed")

    def _factory_job(self) -> None:
        """Start tonight's setup factory once (a restart after 21:00 must not start a second)."""
        from goldtrader.llm.budget import day_start_ms
        from goldtrader.report import company

        now = self.clock_ms()
        key = f"factory_started:{company.day_name(day_start_ms(now))}"
        db = self.repo.c.execute("PRAGMA database_list").fetchone()[2]
        if not db or self.config_path is None:
            return
        if company.setting(self.repo.c, key, None) is not None:
            return
        self.repo.c.execute(
            "INSERT OR REPLACE INTO company_settings(key, value_json, at_ms, by) VALUES (?,?,?,?)",
            (key, json.dumps(now), now, "brain"),
        )
        self.spawn(
            [
                sys.executable,
                "-c",
                "from goldtrader.cli import app; app()",
                "setup-factory",
                "--config",
                str(self.config_path),
                "--db",
                str(db),
            ]
        )
        log.info("setup factory started")

    def _direction_job(self) -> None:
        """The Researcher's plan for the next factory night, once per finished night."""
        from goldtrader.brain import direction

        if self.provider_name != "anthropic":
            return
        try:
            out = direction.run_nightly(
                self.repo.c, self.cfg, self.head.provider, self.store, self.clock_ms()
            )
            if out not in ("already directed", "no factory night yet"):
                log.info("research direction: %s", out)
        except Exception:  # noqa: BLE001 - the Researcher must never stop the loop
            log.exception("research direction failed")

    def _ceo_job(self) -> None:
        """The CEO agent's one run of the day (brain/ceo.py). It can move budget between roles,
        lower the practice cap, steer the factory and write notes; nothing else."""
        from goldtrader.brain import ceo

        try:
            out = ceo.run_daily(
                self.repo.c, self.cfg, self.head.provider, self.store, self.clock_ms()
            )
            log.info("ceo agent: %s", out)
        except Exception:  # noqa: BLE001 - the CEO agent must never stop the loop
            log.exception("ceo agent failed")

    def _company_job(self) -> None:
        """Keep today's statement fresh for the Company page and close yesterday's."""
        from goldtrader.llm.budget import day_start_ms
        from goldtrader.report import company

        now = self.clock_ms()
        try:
            company.store(self.repo.c, company.daily(self.repo.c, self.cfg, now), now)
            y = day_start_ms(now) - company.DAY_MS
            old = company.stored(self.repo.c, y)
            if old is not None and not old.get("final"):
                rep = company.daily(self.repo.c, self.cfg, now, y)
                self.repo.c.execute(
                    "INSERT INTO stored_reports(name, at_ms, body_json) VALUES (?,?,?) "
                    "ON CONFLICT(name) DO UPDATE SET at_ms=excluded.at_ms, "
                    "body_json=excluded.body_json",
                    (company.report_name(y), now, json.dumps(rep)),
                )
        except Exception:  # noqa: BLE001 - a report must never stop the loop
            log.exception("company statement failed")

    def _daily_report_job(self) -> None:
        """Send the owner the day's statement, once per UTC day (a restart after 22:50 must not
        send it twice)."""
        from goldtrader.llm.budget import day_start_ms
        from goldtrader.report import company

        now = self.clock_ms()
        key = f"report_sent:{company.day_name(day_start_ms(now))}"
        try:
            if company.setting(self.repo.c, key, None) is not None:
                return
            rep = company.daily(self.repo.c, self.cfg, now)
            company.store(self.repo.c, rep, now)
            self.repo.alert("info", "daily_report", company.text(rep), {"day": rep["day"]})
            self.repo.c.execute(
                "INSERT OR REPLACE INTO company_settings(key, value_json, at_ms, by) "
                "VALUES (?,?,?,?)",
                (key, json.dumps(now), now, "brain"),
            )
        except Exception:  # noqa: BLE001 - a report must never stop the loop
            log.exception("daily report failed")

    def _learning_loop_job(self) -> None:
        """Learning loop (D-064): grade new signal decisions, judge the paper candidates and,
        once per trading day, start the nightly review in its own process (it runs backtests
        and model calls that must not hold up this loop)."""
        from goldtrader.learning import loop

        now = self.clock_ms()
        loop.score_decisions(self.repo.c, self.cfg, self.strat, now)
        loop.review_paper(self.repo.c, now)
        veto.store(self.repo.c, "learning", loop.status(self.repo.c, now), now)
        night = loop.nightly_due(self.repo.c, now)
        if night is None or self.config_path is None:
            return
        db = self.repo.c.execute("PRAGMA database_list").fetchone()[2]
        if not db:
            return
        loop.mark_started(self.repo.c, night, now)
        self.spawn(
            [
                sys.executable,
                "-c",
                "from goldtrader.cli import app; app()",
                "learn-nightly",
                "--config",
                str(self.config_path),
                "--db",
                str(db),
                "--provider",
                # with the Head trader deciding, nothing reads the nightly playbook or the
                # idea desk's output: only the code steps run (scoring, paper candidates)
                "none" if self.head.enabled else self.provider_name,
                "--night",
                night,
            ]
        )
        log.info("nightly learning started for %s", night)

    def _lessons(self) -> list[str]:
        """The playbook written by the nightly review, then the newest post-mortem lessons."""
        from goldtrader.learning import loop

        try:
            book = loop.active_playbook(self.repo.c)
        except Exception:  # noqa: BLE001 - optional context must never stop a cycle
            book = []
        return (book + self.registry.lessons(5))[:8]

    def _calibration(self) -> str:
        from goldtrader.learning import loop

        try:
            return loop.calibration_line(self.repo.c, self.clock_ms())
        except Exception:  # noqa: BLE001
            return ""

    def _channel_signals(self) -> str:
        """Fresh Telegram channel signals for the Strategy agent (D-062). Numbers and the channel's
        measured record only; never a channel's own wording."""
        from goldtrader.signals.report import fresh_line

        try:
            return fresh_line(self.repo.c, self.clock_ms())
        except Exception:  # noqa: BLE001 - optional context must never stop a cycle
            return ""

    def _next_event(self) -> tuple[str, float] | None:
        """Next high-impact calendar event and the minutes to it, for the Strategy and
        Risk-advisor context (AGENTS §3.2, §3.3). Without it they always saw "none scheduled"."""
        try:
            nxt = self.calendar_store.next_high_impact(self.clock_ms())
        except Exception:  # noqa: BLE001 - a calendar problem must not stop the cycle
            log.exception("next event lookup failed")
            return None
        return (nxt[0].title, float(nxt[1])) if nxt is not None else None

    def _lab_job(self) -> None:
        """Start tonight's research-lab session in its own process (D-085). It runs backtests for
        a long time at low priority and must never hold up this loop."""
        if self.config_path is None:
            return
        db = self.repo.c.execute("PRAGMA database_list").fetchone()[2]
        if not db:
            return
        lab = self.cfg.lab
        ai = lab.use_ai and self.provider_name == "anthropic"
        self.spawn(
            [
                sys.executable,
                "-c",
                "from goldtrader.cli import app; app()",
                "lab-run",
                "--config",
                str(self.config_path),
                "--db",
                str(db),
                "--provider",
                "anthropic" if ai else "none",
                "--ideas",
                str(lab.ideas_per_session),
                "--workers",
                str(lab.workers),
                "--tier",
                lab.tier,
                "--daily-usd",
                str(lab.daily_usd),
            ]
        )
        log.info("research lab session started (agent %s)", "on" if ai else "off")

    def _researcher_job(self) -> None:
        """Start the Researcher in its own process when the Head trader has asked something and
        nothing is being worked on. One test takes minutes, so it must never run in this loop. A
        request that never starts or never finishes is marked failed (`queue_step`), so the queue
        cannot jam and nothing is started for the same question for ever."""
        from goldtrader.brain.researcher import (
            NO_PROVIDER_ANSWER,
            fail_queued,
            own_idea_step,
            queue_step,
            requeue_orphans,
        )

        now = self.clock_ms()
        if not self._researcher_orphans_checked:
            self._researcher_orphans_checked = True
            if requeue_orphans(self.repo.c):
                log.warning("researcher: a request lost its process in a restart; queued again")
        if self.provider_name == "anthropic" and self.config_path is not None:
            if own_idea_step(self.repo.c, now, int(self.cfg.head_trader.own_research_per_day)):
                log.info("researcher: nobody asked, so it tests an idea of its own")
        start = queue_step(self.repo.c, now)
        if self.provider_name != "anthropic":
            # without a real model a run can only fail, after building the whole lab for nothing
            if fail_queued(self.repo.c, now, NO_PROVIDER_ANSWER):
                log.warning("researcher: questions were asked but there is no model provider")
            return
        if not start or self.config_path is None:
            return
        if now - self._researcher_started_ms < RESEARCHER_START_GAP_MS:
            return  # the process just started is still loading the history
        db = self.repo.c.execute("PRAGMA database_list").fetchone()[2]
        if not db:
            return
        self._researcher_started_ms = now
        self.spawn(
            [
                sys.executable,
                "-c",
                "from goldtrader.cli import app; app()",
                "researcher-run",
                "--config",
                str(self.config_path),
                "--db",
                str(db),
                "--provider",
                "anthropic",
            ]
        )
        log.info("researcher started for a queued question")

    # ------------------------------------------------------------------ the floor meeting
    def _meeting_day(self) -> bool:
        """Sunday to Thursday evening. On Friday and Saturday the market is shut until Sunday."""
        return datetime.fromtimestamp(self.clock_ms() / 1000, UTC).weekday() in (0, 1, 2, 3, 6)

    def _meeting_job(self) -> None:
        """The evening meeting; on Sunday it is the weekly one, which looks at seven days. The
        scheduler remembers only in memory that this ran, so the record decides: when tonight's
        meeting is already there (the brain was restarted after it) nothing is started, and
        when it is not (the brain was down at 22:30) this run is the one that was missed."""
        now = self.clock_ms()
        hh, mm = (int(x) for x in MEETING_AT_UTC.split(":"))
        at = datetime.fromtimestamp(now / 1000, UTC).replace(
            hour=hh, minute=mm, second=0, microsecond=0
        )
        try:
            held = self.repo.c.execute(
                "SELECT 1 FROM meetings WHERE kind IN ('daily', 'weekly') AND started_ms >= ? LIMIT 1",
                (int(at.timestamp() * 1000),),
            ).fetchone()
        except Exception:  # noqa: BLE001 - an older database without the table
            return
        if held is not None:
            return
        self._start_meeting("weekly" if self._is_sunday() else "daily", "")

    def _start_meeting(self, kind: str, reason: str) -> bool:
        """Start a floor meeting in its own process (model calls must not hold up this loop).
        Never two at once; a meeting that did not finish in half an hour is marked failed."""
        from goldtrader.brain.meeting import fail_stuck

        now = self.clock_ms()
        if fail_stuck(self.repo.c, now):
            return False
        if self.provider_name != "anthropic" or self.config_path is None:
            return False
        if now - self._meeting_started_ms < MEETING_START_GAP_MS:
            return False  # the process just started has not written its meeting row yet
        db = self.repo.c.execute("PRAGMA database_list").fetchone()[2]
        if not db:
            return False
        self._meeting_started_ms = now
        cmd = [
            sys.executable,
            "-c",
            "from goldtrader.cli import app; app()",
            "floor-meeting",
            "--kind",
            kind,
            "--config",
            str(self.config_path),
            "--db",
            str(db),
            "--provider",
            "anthropic",
        ]
        if reason:
            cmd += ["--reason", reason]
        self.spawn(cmd)
        log.info("floor meeting started (%s)", kind)
        return True

    def _meeting_watch_job(self) -> None:
        """Once a minute: fail a meeting that got stuck, ask for one when the Head trader's last
        three trades all lost (once per losing streak), and start the meeting somebody asked
        for."""
        from goldtrader.brain.floor import ask_after_losses
        from goldtrader.brain.meeting import fail_stuck

        c, now = self.repo.c, self.clock_ms()
        try:
            running = fail_stuck(c, now)
            # asked for before a meeting that has since started: that meeting was the answer
            c.execute(
                "UPDATE meeting_requests SET status='taken' WHERE status='queued' "
                "AND created_ms < (SELECT COALESCE(MAX(started_ms), 0) FROM meetings)"
            )
            ask_after_losses(c, now)
            row = c.execute(
                "SELECT id, reason FROM meeting_requests WHERE status='queued' ORDER BY id LIMIT 1"
            ).fetchone()
        except Exception:  # noqa: BLE001 - an older database without these tables
            return
        if row is None or running:
            return
        if self.provider_name != "anthropic":
            # nothing can hold it: do not leave it queued for ever
            c.execute("UPDATE meeting_requests SET status='taken' WHERE status='queued'")
            return
        if self._start_meeting("called", str(row[1] or "")):
            c.execute("UPDATE meeting_requests SET status='taken' WHERE id=?", (row[0],))

    def _dashboard_commands_job(self, conn=None) -> None:
        """Owner commands confirmed on the dashboard (D-083): pause, resume, kill, close a position,
        move its stop to the entry price. Each queued row becomes one intent with source
        `owner_dashboard`; the gateway's risk engine checks it like any other and the outcome is
        written back to the row and alerted. A command older than a minute is not carried out.

        It runs as a scheduler job and, with its own connection, on a small thread of its own
        (`_command_thread`): a kill switch must not wait behind a model call in the main loop.
        Each row is claimed first, so the two never carry out the same command."""
        from goldtrader.contracts import Intent

        c = conn if conn is not None else self.repo.c
        rows = c.execute(
            "SELECT id, created_ms, kind, position_id FROM dashboard_commands "
            "WHERE status='queued' ORDER BY id LIMIT 5"
        ).fetchall()
        for cid, created_ms, kind, position_id in rows:
            now = int(time.time() * 1000)  # rows are stamped with real time by the dashboard
            claimed = c.execute(
                "UPDATE dashboard_commands SET status='working' WHERE id=? AND status='queued'",
                (cid,),
            ).rowcount
            if claimed != 1:
                continue
            status, detail = "refused", ""
            try:
                if now - int(created_ms) > 60_000:
                    status, detail = "expired", "older than a minute when the brain saw it"
                else:
                    status, detail = self._run_dashboard_command(
                        c, Intent, cid, kind, position_id, now
                    )
            except Exception as e:  # noqa: BLE001 - one bad command must not stop the loop
                status, detail = "failed", f"{type(e).__name__}: {e}"[:200]
                log.exception("dashboard command %s failed", cid)
            c.execute(
                "UPDATE dashboard_commands SET status=?, detail=?, handled_ms=? WHERE id=?",
                (status, detail, now, cid),
            )
            message = (
                f"Dashboard command '{kind}'"
                + (f" for position {position_id}" if position_id else "")
                + f": {status}"
                + (f" ({detail})" if detail else "")
            )
            c.execute(
                "INSERT INTO alerts(created_ms, severity, kind, message, details_json) "
                "VALUES (?,?,?,?,'{}')",
                (now, "critical" if kind == "kill" else "warning", "owner_command", message),
            )

    def _command_thread(self, stop: threading.Event) -> None:
        """Carry out dashboard commands twice a second whatever the main loop is doing."""
        from goldtrader.db import connect

        try:
            path = self.repo.c.execute("PRAGMA database_list").fetchone()[2]
        except Exception:  # noqa: BLE001
            path = ""
        if not path:
            return  # an in-memory database (tests): the scheduler job does the work
        conn = connect(path)
        while not stop.wait(0.5):
            try:
                self._dashboard_commands_job(conn)
            except Exception:  # noqa: BLE001 - keep serving commands
                log.exception("dashboard command thread")

    def _run_dashboard_command(self, c, intent_cls, cid: int, kind: str, position_id, now: int):
        base = {"intent_id": f"dash:{cid}", "created_ms": now, "source": "owner_dashboard"}
        if kind in ("pause", "resume", "kill"):
            if kind == "resume":
                st = self.gateway.state()
                if st is not None and st.kill_switch:
                    return "refused", "the kill switch is on; it can only be reset from Telegram"
            intent = intent_cls(kind=kind, reason="owner, from the dashboard", **base)
        elif kind == "mine" and position_id is not None:
            # Found 2026-12-01: the owner's own hand-placed trade left an 'unknown position'
            # incident open on the dashboard for a day, with no way to say "that was me".
            # Nothing goes to the broker: the incident is closed with the owner's word on it.
            n = c.execute(
                "UPDATE incidents SET closed_ms=?, acknowledged_ms=COALESCE(acknowledged_ms, ?), "
                "summary = summary || ' (the owner marked this as their own trade)' "
                "WHERE kind='unknown_position' AND closed_ms IS NULL AND summary LIKE ?",
                (now, now, f"position {int(position_id)} %"),
            ).rowcount
            return ("done", "") if n else ("refused", "no open incident for that position")
        elif kind == "close" and position_id is not None:
            intent = intent_cls(kind="exit", position_id=int(position_id), reason="manual", **base)
        elif kind == "breakeven" and position_id is not None:
            row = c.execute(
                "SELECT price_open FROM positions WHERE position_id=? AND status='open'",
                (int(position_id),),
            ).fetchone()
            if row is None:
                return "refused", "that position is not open"
            intent = intent_cls(
                kind="move_stop",
                position_id=int(position_id),
                new_stop_price=float(row[0]),
                reason="owner: stop to entry",
                **base,
            )
        else:
            return "refused", "unknown command"
        res = self.gateway.send_intent(intent)
        ok = res.status == "executed"
        return ("done" if ok else "refused" if res.status == "rejected" else "failed"), (
            res.risk_code or res.detail or ""
        )[:200]

    def _dashboard_chat_job(self) -> None:
        if self.dashboard_chat is not None:
            self.dashboard_chat.poll_once(timeout_s=0)

    def _alerts_job(self) -> None:
        if self.dispatcher is not None:
            self.dispatcher.dispatch_pending(datetime.fromtimestamp(self.clock_ms() / 1000, UTC))

    def _gateway_watch_job(self) -> None:
        """Tell the owner when the gateway stops reporting (D-065). Heartbeats are stamped
        with real time, so this compares against real time too."""
        from goldtrader.process.watchdog import watch_heartbeat

        watch_heartbeat(self.repo.c, "gateway", int(time.time() * 1000))

    def _slow_job(self, name: str, took_s: float) -> None:
        """Every job runs in one loop, one after another: a slow one delays all the rest,
        the Head trader included. Said once an hour per job, so it is seen and can be fixed."""
        now = self.clock_ms()
        last = self._slow_said.get(name, 0)
        if now - last < 3_600_000:
            return
        self._slow_said[name] = now
        self.repo.alert(
            "warning",
            "slow_job",
            f"The brain's job '{name}' took {took_s:.0f} seconds. While it ran, nothing else "
            "in the brain could run.",
            {"job": name, "seconds": round(took_s)},
        )

    def _heartbeat_job(self) -> None:
        self.repo.heartbeat(
            "brain", "ok", {"last_cycle": self.last_cycle.status if self.last_cycle else None}
        )

    # ------------------------------------------------------------------ data readers
    def _recent_news(self) -> list[dict]:
        since = self.clock_ms() - 6 * 3600 * 1000
        try:
            rows = self.repo.c.execute(
                "SELECT * FROM news_events WHERE created_ms >= ? ORDER BY created_ms DESC LIMIT 20",
                (since,),
            ).fetchall()
        except Exception:  # table absent on a very old schema
            return []
        return [dict(r) for r in rows]

    def _recent_trades(self) -> list[dict]:
        rows = self.repo.c.execute("SELECT * FROM trades ORDER BY exit_ms DESC LIMIT 10").fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------------ loop
    def tick(self) -> list[str]:
        return self.scheduler.tick()

    def run(self, stop: threading.Event, interval_s: float = 1.0, on_tick=None) -> None:
        """`on_tick` is called after every pass of the scheduler, including one that raised: the
        loop is then still turning. Only a call that never returns stops it (the watchdog, D-078)."""
        worker = getattr(self, "_command_thread", None)
        if worker is not None:
            threading.Thread(
                target=worker, args=(stop,), daemon=True, name="dashboard-commands"
            ).start()
        while not stop.is_set():
            try:
                self.tick()
            except Exception:  # the scheduler isolates jobs; this guards the loop itself
                log.exception("brain tick failed")
            if on_tick is not None:
                on_tick()
            stop.wait(interval_s)
