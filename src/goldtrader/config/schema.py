"""Configuration schema (R-009, R-010). Loaded from YAML, validated, frozen.

Two sections:
  * everything outside `owner` may be changed by the owner through Telegram confirm flows and, via
    the learning pipeline, by promoted bundles;
  * `owner` (risk limits, permissions, safety, profile, live mode) is owner-only, hash-checked at
    startup and before every order, and never writable by bots (D-007).
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from goldtrader.config import ceilings as C

Profile = Literal["normal", "micro_live"]


class Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AccountConfig(Frozen):
    symbol: str = "XAUUSDm"  # Standard suffix -m (D-016); verified on account (KU-019)
    environment: Literal["demo", "live"] = "demo"
    account_type: Literal["standard", "standard_cent", "pro", "raw_spread", "zero"] = "standard"
    commission_per_lot_per_side_usd: float = 0.0  # Standard: 0; Raw 3.5; Zero 5.5 (Verified)
    leverage_hint: int = 500  # recommendation only; real value from account_info()
    # Full path of this instance's terminal64.exe. Needed as soon as two terminals are
    # installed (demo and live side by side, D-081); None = the only / default terminal.
    terminal_path: str | None = None


class HoursConfig(Frozen):
    """Exness XAUUSD daily schedule in server time (UTC+0). Verified 2026-11-04; shifts with US DST."""

    weekday_open: str = "00:00:00"
    weekday_close: str = "21:58:00"  # winter; summer 20:58
    close_only_start: str = "23:00:30"  # winter; summer 22:00:30
    reopen: str = "23:02:00"  # winter; summer 22:02
    sunday_open: str = "23:05:00"  # winter; summer 22:05
    friday_close: str = "21:58:00"  # winter; summer 20:58
    summer_shift_hours: int = -1  # applied when US DST is in effect


class EventWindow(Frozen):
    before_min: int
    after_min: int


class SessionConfig(Frozen):
    hours: HoursConfig = HoursConfig()
    dst_mode: Literal["auto", "winter", "summer"] = "auto"
    pre_break_buffer_min: int = 15
    stale_tick_seconds: int = 10
    news_high: EventWindow = EventWindow(before_min=30, after_min=15)
    fix_window: EventWindow = EventWindow(before_min=3, after_min=3)
    fix_times_london: tuple[str, ...] = ("10:30", "15:00")
    trade_only_hours_utc: tuple[int, int] | None = None  # e.g. (7, 17) restricts entries
    # holiday closures, each (from, to) in UTC like "2026-12-24T18:00": the market counts as
    # closed in between, so nothing is entered and the pre-break buffer runs before the start
    closures: tuple[tuple[str, str], ...] = ()


class StrategyConfig(Frozen):
    id: str
    kind: Literal["trend_atr", "breakout_session", "flat"] = "flat"
    enabled: bool = False
    mode: Literal["shadow", "demo", "live"] = "shadow"
    params: dict[str, float] = Field(default_factory=dict)
    stop_atr_min: float = 0.3
    stop_atr_max: float = 1.5
    min_reward_risk: float = 1.0
    allow_discretionary: bool = False
    fallback_mode: Literal["flat"] = "flat"


class DataConfig(Frozen):
    tick_poll_ms: int = 250
    tick_poll_closed_s: int = 5
    tick_dir: str = "data/ticks"
    bars_dir: str = "data/bars"
    db_dir: str = "state"


class LLMTier(Frozen):
    model: str
    timeout_s: int
    max_cost_usd: float
    effort: Literal["low", "medium", "high"] = "low"


class LLMConfig(Frozen):
    provider: Literal["anthropic", "local", "fake"] = "anthropic"
    tiers: dict[str, LLMTier] = Field(
        default_factory=lambda: {
            "fast": LLMTier(
                model="claude-haiku-5-5", timeout_s=20, max_cost_usd=0.02, effort="low"
            ),
            "standard": LLMTier(
                model="claude-sonnet-5-5", timeout_s=45, max_cost_usd=0.10, effort="medium"
            ),
            "deep": LLMTier(
                model="claude-opus-5-5", timeout_s=900, max_cost_usd=5.0, effort="high"
            ),
        }
    )
    daily_budget_usd: float = 3.0
    monthly_budget_usd: float = 60.0
    # 2026-12-02 (owner: "work as my CEO and CFO"): a line per role inside the daily budget, in
    # USD per UTC day. A role with no line is bound by the shared budget only. The key `meeting`
    # covers the three meeting agents together (llm/budget.py GROUPS).
    agent_daily_usd: dict[str, float] = Field(default_factory=dict)


class FeedConfig(Frozen):
    name: str
    url: str
    kind: Literal["rss", "atom", "auto"] = "auto"
    enabled: bool = True


class FeedsConfig(Frozen):
    """News and calendar sources (D-038). Defaults are official publishers only."""

    news: tuple[FeedConfig, ...] = (
        FeedConfig(name="fed_press", url="https://www.federalreserve.gov/feeds/press_all.xml"),
        FeedConfig(name="bls_latest", url="https://www.bls.gov/feed/bls_latest.rss"),
    )
    poll_minutes: int = 10
    bls_ics_url: str = "https://www.bls.gov/schedule/news_release/bls.ics"
    forexfactory_json_url: str | None = None  # owner enables after reading the terms (KU-013)
    calendar_refresh_hours: int = 12
    max_item_age_hours: int = 48


class LabConfig(Frozen):
    """The research lab (D-085): a nightly session that tests trading rules on stored history.
    It reads prices only and can send a rule to paper trading, never to the account."""

    enabled: bool = True
    # Off: rules are made by code only (free). On: a research agent also proposes rules and
    # writes lessons, paid from `daily_usd`, a budget of its own that the trading agents never use.
    use_ai: bool = False
    daily_usd: float = Field(default=1.0, ge=0.0, le=20.0)
    tier: str = "standard"
    ideas_per_session: int = Field(default=24, ge=1, le=200)
    at_utc: str = "22:10"  # inside the daily market break
    workers: int = Field(default=3, ge=1, le=8)
    # D-097: notebook rules that also trade the demo account, next to the main strategy, by code
    # only. A demo account only; each needs a matching `owner.risk.trail_by_bundle` entry.
    live_ideas: tuple[int, ...] = ()


class HeadTraderConfig(Frozen):
    """The Head trader (D-098): an agent that looks at the market with tools and decides entries,
    exits and stop moves itself, instead of answering a signal that code computed. When it is on,
    the signal cycle (code signal, Strategy agent, Risk advisor) does not run. Demo accounts only;
    every order still passes the same gates and the gateway's risk engine."""

    enabled: bool = False
    tier: str = "standard"
    check_minutes: int = Field(default=30, ge=5, le=240)  # when a run failed to say
    min_gap_s: int = Field(default=120, ge=30, le=3600)  # never woken more often than this
    # Found 2026-12-01: with its own entry levels armed it was woken about three times as often,
    # used all 60 looks by 17:21 UTC and saw nothing for the rest of the day. The AI budget
    # (llm.daily_budget_usd) is the spending limit; this only stops a runaway loop.
    max_runs_per_day: int = Field(default=90, ge=1, le=500)
    # The longest it may sleep while the market is open for entries and it holds no position
    # (found 2026-11-30: it slept 2 to 4 hours at a time and looked 4 times in a day).
    max_sleep_open_minutes: int = Field(default=45, ge=5, le=240)
    max_cost_usd: float = Field(default=0.25, ge=0.01, le=5.0)  # one run
    # Ideas the Researcher picks and tests by itself each UTC day when nobody asks (0 = none).
    own_research_per_day: int = Field(default=2, ge=0, le=6)
    timeout_s: int = Field(default=120, ge=20, le=600)
    max_alarms: int = Field(default=8, ge=1, le=50)
    # An entry must name a setup that passed on the stored prices and holds now (brain/setups.py).
    # Found 2026-12-01: 7 trades on its reading of the chart, 2 won, nothing it used ever tested.
    require_tested_setup: bool = False
    setup_tests_per_day: int = Field(default=30, ge=0, le=200)
    # 2026-12-02, the three books (owner: "Do All"). Practice: real demo orders on ideas that
    # have not passed a test, this many a day at most (0 = none), stopped for the day after
    # `practice_stop_after_losses` practice losses so the gateway's pause after 3 losses in a
    # row is not used up by practice. Paper: free calls written down and not sent.
    practice_per_day: int = Field(default=0, ge=0, le=10)
    practice_stop_after_losses: int = Field(default=2, ge=1, le=10)
    paper_book: bool = False


class ChatConfig(Frozen):
    """Telegram chat assistant (D-039)."""

    enabled: bool = True
    poll_seconds: int = 2
    confirm_ttl_s: int = 120
    history_turns: int = 12
    tier: str = "standard"
    deep_tier_on_request: bool = True
    quiet_hours_utc: tuple[int, int] | None = None


class RiskLimits(Frozen):
    risk_per_trade_pct: float = 0.5
    daily_loss_pct: float = 2.0
    weekly_loss_pct: float = 4.0
    max_drawdown_pct: float = 10.0
    max_positions: int = 1
    max_volume_lots: float = 0.01
    max_spread_pips: float = 60.0
    spread_median_multiple: float = 2.0
    max_orders_per_minute: int = 5
    min_reward_risk: float = 1.0
    stop_atr_min: float = 0.3
    stop_atr_max: float = 1.5
    # Trailing stop (D-076), applied by the gateway in code. Both are in units of the trade's
    # original stop distance: once the trade has been `trail_after_r` of it in profit, the
    # stop follows the best price at `trail_distance_r` of it. 0 distance = off.
    trail_after_r: float = Field(default=2.0, ge=0.0, le=20.0)
    trail_distance_r: float = Field(default=0.0, ge=0.0, le=5.0)
    # D-097: the same two numbers for the positions of one bundle (a lab rule trading the demo
    # account as `lab_<id>`), as [trail_after_r, trail_distance_r]; [0, 0] = no trailing for it.
    trail_by_bundle: dict[str, tuple[float, float]] = Field(default_factory=dict)
    consecutive_loss_pause: int = 3
    cooldown_min: int = 60
    min_margin_level_pct: float = 300.0
    min_equity_to_enter_usd: float = 0.0
    kill_on_disconnect_min: int = 5


class LearningGates(Frozen):
    """Promotion gates (LEARNING_SYSTEM.md §3–§4). Owner-only, not learnable (D-045).

    Field names are shared with `goldtrader.learning.gates` (pipeline) and
    `goldtrader.learning.monitors` (production monitors). Every default is an Assumption until
    demo data exists.
    """

    # §3.1 intake
    max_proposals_per_week: int = 10
    # §3.2 offline gate
    spread_multiplier: float = 1.5
    offline_min_trades: int = 100
    offline_min_days: int = 120
    offline_min_sharpe: float = 0.8
    offline_max_pbo: float = 0.05
    offline_min_dsr: float = 0.95
    offline_min_haircut_sr: float = 0.5
    offline_max_perm_p: float = 0.05
    offline_fdr: float = 0.10
    min_sharpe_gain: float = 0.1
    # §3.3 demo and shadow
    demo_min_days: int = 60
    demo_min_trades: int = 100
    shadow_min_days: int = 30
    shadow_min_trades: int = 50
    shadow_max_slippage_ratio: float = 1.25
    # §3.4 limited live and promotion (D-047)
    live_min_days: int = 90
    live_min_trades: int = 100
    evalue_threshold: float = 20.0
    evalue_bet_cap: float = 0.5
    challenger_share: float = 0.25
    max_experiment_days: int = 180
    # §3.5 rollback
    rollback_window_days: int = 30
    # §4 production monitors
    monitor_min_trades: int = 50
    monitor_cusum_k_sigma: float = 0.5
    monitor_cusum_h_sigma: float = 4.0
    monitor_sharpe_window_trades: int = 100
    monitor_mc_pause_pctile: float = 95.0
    monitor_mc_retire_pctile: float = 99.0
    monitor_pchart_sigma: float = 3.0
    monitor_fill_drift_ratio: float = 1.5
    monitor_fill_drift_trades: int = 50
    monitor_repause_days: int = 90


class OwnerConfig(Frozen):
    """Owner-only section. Bots have no write path (R-010, R-034)."""

    profile: Profile = "normal"
    learning: LearningGates = LearningGates()
    mode: Literal["shadow", "demo", "live"] = "demo"
    # D-068: on a demo account only, take up to this many of the rule's signals a day even
    # when the Strategy agent waits or is under the confidence bar. 0 = off. Every code gate
    # and risk limit still applies. Ignored unless both mode and environment are demo.
    code_only_demo_trades_per_day: int = Field(default=0, ge=0, le=500)  # D-074: was le=5
    code_only_min_gap_minutes: int = Field(default=240, ge=0, le=1440)
    risk: RiskLimits = RiskLimits()
    prohibited_logic: tuple[str, ...] = ("martingale", "grid", "averaging_down")
    bot_permissions: dict[str, tuple[str, ...]] = Field(default_factory=dict)
    telegram_owner_chat_id: int | None = None


class Config(Frozen):
    version: int = 1
    account: AccountConfig = AccountConfig()
    session: SessionConfig = SessionConfig()
    data: DataConfig = DataConfig()
    strategies: tuple[StrategyConfig, ...] = ()
    llm: LLMConfig = LLMConfig()
    head_trader: HeadTraderConfig = HeadTraderConfig()
    feeds: FeedsConfig = FeedsConfig()
    chat: ChatConfig = ChatConfig()
    lab: LabConfig = LabConfig()
    owner: OwnerConfig = OwnerConfig()

    @model_validator(mode="after")
    def _check_ceilings(self) -> Config:
        c = C.BY_PROFILE[self.owner.profile]
        r = self.owner.risk
        errors: list[str] = []

        def over(name: str, value: float, limit: float) -> None:
            if value > limit:
                errors.append(
                    f"owner.risk.{name}={value} exceeds ceiling {limit} for profile "
                    f"{self.owner.profile}"
                )

        def under(name: str, value: float, limit: float) -> None:
            if value < limit:
                errors.append(f"{name}={value} below floor {limit}")

        over("risk_per_trade_pct", r.risk_per_trade_pct, c.risk_per_trade_pct)
        over("daily_loss_pct", r.daily_loss_pct, c.daily_loss_pct)
        over("weekly_loss_pct", r.weekly_loss_pct, c.weekly_loss_pct)
        over("max_drawdown_pct", r.max_drawdown_pct, c.max_drawdown_pct)
        over("max_positions", r.max_positions, c.max_positions)
        over("max_volume_lots", r.max_volume_lots, c.max_volume_lots)
        over("max_spread_pips", r.max_spread_pips, c.max_spread_pips)
        over("max_orders_per_minute", r.max_orders_per_minute, c.max_orders_per_minute)
        over("stop_atr_max", r.stop_atr_max, c.max_stop_atr)
        under("owner.risk.min_reward_risk", r.min_reward_risk, c.min_reward_risk)
        under("owner.risk.cooldown_min", r.cooldown_min, c.min_cooldown_min)
        under("owner.risk.min_margin_level_pct", r.min_margin_level_pct, c.min_margin_level_pct)
        under(
            "session.pre_break_buffer_min",
            self.session.pre_break_buffer_min,
            c.min_pre_break_buffer_min,
        )
        under(
            "session.news_high.before_min", self.session.news_high.before_min, c.min_news_before_min
        )
        under("session.news_high.after_min", self.session.news_high.after_min, c.min_news_after_min)
        under(
            "session.fix_window.before_min",
            self.session.fix_window.before_min,
            c.min_fix_window_min,
        )
        if r.stop_atr_min <= 0 or r.stop_atr_min > r.stop_atr_max:
            errors.append("owner.risk.stop_atr_min must be > 0 and <= stop_atr_max")
        if self.owner.mode == "live" and self.account.environment != "live":
            errors.append("owner.mode=live requires account.environment=live")
        if self.owner.profile == "micro_live" and r.max_volume_lots > 0.01:
            errors.append("micro_live profile allows at most 0.01 lot")
        for s in self.strategies:
            if s.kind in self.owner.prohibited_logic:
                errors.append(f"strategy {s.id} uses prohibited logic {s.kind}")
            if s.stop_atr_max > c.max_stop_atr:
                errors.append(f"strategy {s.id}.stop_atr_max exceeds ceiling {c.max_stop_atr}")
        if errors:
            raise ValueError("; ".join(errors))
        return self
