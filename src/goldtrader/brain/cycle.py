"""`DecisionCycle`: ARCHITECTURE.md §3.1 steps 1–6 in code (AGENTS §1 "LLMs propose; code decides";
R-020, R-021, R-030).

    gateway.state() ──None──▶ gateway_unavailable (no bot call)
        │ kill_switch / paused ──▶ blocked
        ▼
    BotContext ─▶ Risk-advisor run ─▶ hard_rules ─▶ budget
        ▼
    Strategy run ─▶ StrategyProposal ─▶ proposals row ─▶ gate_entry (brain/gates.py)
        │ ok ─▶ Intent ─▶ gateway.send_intent ─▶ intents row ─▶ proposals.gate_status = sent
        └ not ok ─▶ proposals.gate_status = gated | wait

Every step is journaled in `brain_cycles.steps_json`; `run_once()` never raises (status `error`).
The brain's only path to the broker is the gateway client: this module imports nothing from
`goldtrader.mt5`, `goldtrader.execution` or `goldtrader.gateway.state`.

Signal-only mode: when the provider is missing or the Strategy breaker is open, the cycle fails
flat (`strategy.fallback_mode`) unless the owner passed `signal_only_fallback=True`, in which case
a deterministic-signal proposal (bot `signal_only`) goes through the same gates.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import uuid
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from goldtrader.bots.common import BotContext, context_hash
from goldtrader.bots.registry import BotRegistry
from goldtrader.bots.review import attribution
from goldtrader.bots.risk_advisor import RiskBudget, hard_rules
from goldtrader.bots.strategy import atr_bounds
from goldtrader.brain.floor import guidance_line
from goldtrader.brain.gates import GateInput, gate_entry
from goldtrader.config.schema import StrategyConfig
from goldtrader.contracts import GatewayState, Intent, IntentResult, StrategyProposal
from goldtrader.gateway.market import LiveFeatures
from goldtrader.llm.runtime import AgentRun
from goldtrader.types import SessionState

log = logging.getLogger(__name__)


class GatewayLike(Protocol):
    """What the cycle needs from `goldtrader.gateway.api.GatewayClient`."""

    def state(self) -> GatewayState | None: ...

    def send_intent(self, intent: Intent) -> IntentResult: ...


@dataclass
class CycleResult:
    status: str  # sent | gated | wait | blocked | flat | gateway_unavailable | error
    proposal_id: str | None = None
    gate_reason: str | None = None
    intent_result: IntentResult | None = None
    risk_budget: int | None = None
    cycle_id: str = ""
    bundle_id: str | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)


def _stable(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _session(state: GatewayState) -> SessionState:
    try:
        return SessionState(state.session)
    except ValueError:
        return SessionState.CLOSED


class DecisionCycle:
    def __init__(
        self,
        cfg: Any,
        strat: StrategyConfig,
        registry: BotRegistry,
        gateway: GatewayLike,
        repo_conn: sqlite3.Connection,
        features_fn: Callable[[], LiveFeatures | None],
        signal_fn: Callable[[], int],
        news_fn: Callable[[], list[dict[str, Any]]],
        trades_fn: Callable[[], list[dict[str, Any]]],
        lessons_fn: Callable[[], list[str]],
        clock_ms: Callable[[], int],
        *,
        signal_only_fallback: bool = False,
        calibration_fn: Callable[[], str] | None = None,
        event_fn: Callable[[], tuple[str, float] | None] | None = None,
        router: Callable[[str], tuple[str, StrategyConfig]] | None = None,
        positioning_fn: Callable[[], str] | None = None,
        signals_fn: Callable[[], str] | None = None,
    ) -> None:
        self.cfg = cfg
        self.strat = strat
        # D-047: optional limited-live router: proposal_id -> (bundle_id, strategy variant).
        # Without it every proposal is stamped with the strategy id and gated with its config.
        self.router = router
        self.registry = registry
        self.gateway = gateway
        self.c = repo_conn
        self.features_fn = features_fn
        self.signal_fn = signal_fn
        self.news_fn = news_fn
        self.trades_fn = trades_fn
        self.lessons_fn = lessons_fn
        self.clock_ms = clock_ms
        self.signal_only_fallback = signal_only_fallback
        self.calibration_fn = calibration_fn
        self.event_fn = event_fn
        self.positioning_fn = positioning_fn
        self.signals_fn = signals_fn

    # --- the cycle ---------------------------------------------------------------------------
    def run_once(self) -> CycleResult:
        """One decision cycle. Never raises: failures are journaled and returned as `error`."""
        started = self.clock_ms()
        res = CycleResult(status="error", cycle_id=uuid.uuid4().hex[:16])
        self._live = (res.cycle_id, started)
        self._progress(res)  # visible to the dashboard while the cycle is still running
        try:
            self._run(res)
        except Exception as e:  # noqa: BLE001 - the cycle must never take the scheduler down
            log.exception("decision cycle failed")
            res.status = "error"
            res.gate_reason = f"{type(e).__name__}: {e}"[:300]
            self._step(res, "error", error=res.gate_reason)
        try:
            self._journal(res, started)
        except Exception:  # noqa: BLE001
            log.exception("decision cycle journal write failed")
        return res

    def _run(self, res: CycleResult) -> None:
        state = self.gateway.state()
        if state is None:
            res.status = "gateway_unavailable"
            self._step(res, "gateway_state", available=False)
            return
        self._step(
            res,
            "gateway_state",
            available=True,
            session=state.session,
            kill_switch=state.kill_switch,
            paused=state.paused,
        )
        if state.kill_switch or state.paused:
            res.status = "blocked"
            res.gate_reason = "kill_switch" if state.kill_switch else "paused"
            return

        ctx = self._context(state)
        self._step(res, "context", signal_side=ctx.signal_side, news_events=len(ctx.news_events))
        self._snapshot(res, ctx, state)

        # Real-time path (D-072): a code-only demo trade is sent now, on the prices just
        # read, before the agents are asked. They still answer below, for the record.
        self._entered = False  # one decision never sends two entries (D-074)
        fast = self._fast_entry(ctx, res, state)
        self._entered = fast is not None
        self._agents(res, ctx, state)
        if fast is not None:
            res.status, res.gate_reason, res.intent_result = "sent", "code_only", fast

    def _fast_entry(
        self, ctx: BotContext, res: CycleResult, state: GatewayState
    ) -> IntentResult | None:
        if ctx.signal_side == 0:
            return None
        budget, _rules = hard_rules(ctx, 100)  # code rules only: no model in this path
        gi = GateInput(
            proposal=self._signal_only_proposal(ctx),
            proposal_id="",
            proposal_age_s=0.0,
            bundle_id=self.strat.id,
            signal_side=ctx.signal_side,
            features=ctx.features,
            session=_session(state),
            entries_allowed=state.entries_allowed,
            open_positions=state.open_positions,
            risk_budget=budget,
            bid=state.bid if state.bid is not None else 0.0,
            ask=state.ask if state.ask is not None else 0.0,
            now_ms=self.clock_ms(),
        )
        probe = self._code_only(ctx, res, gi, self.strat, "realtime")
        if probe is None:
            return None
        pid, intent = probe
        self._record_intent(intent)
        result = self.gateway.send_intent(intent)
        self._finish_intent(result)
        self._step(
            res,
            "intent",
            intent_id=intent.intent_id,
            kind=intent.kind,
            status=result.status,
            risk_code=result.risk_code,
            delay_ms=self.clock_ms() - ctx.now_ms,
        )
        self._update_proposal(pid, "sent", result.status)
        return result

    def _agents(self, res: CycleResult, ctx: BotContext, state: GatewayState) -> None:
        # Risk-advisor (LLM, can only lower) → hard rules (code) → budget
        budget = self._risk_budget(ctx, res)
        ctx.risk_budget = budget
        res.risk_budget = budget

        # Strategy proposal
        proposal, proposal_id = self._proposal(ctx, res)
        if proposal is None:
            res.status = "flat"
            res.gate_reason = res.gate_reason or "strategy_unavailable"
            return
        res.proposal_id = proposal_id

        # Bundle routing (D-047): champion by default; a limited-live challenger by allocation
        bundle_id, strat = self.strat.id, self.strat
        if self.router is not None:
            try:
                bundle_id, strat = self.router(proposal_id)
            except Exception as e:  # noqa: BLE001 - routing failure must not block the champion
                self._step(res, "route", error=f"{type(e).__name__}: {e}")
        res.bundle_id = bundle_id
        self._step(res, "route", bundle_id=bundle_id, strategy=strat.id)
        self.c.execute(
            "UPDATE proposals SET bundle_id=? WHERE proposal_id=?", (bundle_id, proposal_id)
        )

        # Code gates. The agents took seconds to answer, so the prices read at the start of
        # the cycle are stale: read the gateway again and place stop and target around the
        # price as it is now (D-070). The first demo trade was priced 6 s late, 1.07 USD
        # away from its fill, which halved its stop.
        fresh = self.gateway.state()
        if fresh is None:
            res.status = "gateway_unavailable"
            self._step(res, "gateway_state", available=False, at="gate")
            self._update_proposal(proposal_id, "gated", "gateway_unavailable")
            return
        state = fresh
        now = self.clock_ms()
        gi = GateInput(
            proposal=proposal,
            proposal_id=proposal_id,
            proposal_age_s=max(0.0, (now - ctx.now_ms) / 1000.0),
            bundle_id=bundle_id,
            signal_side=ctx.signal_side,
            features=ctx.features,
            session=_session(state),
            entries_allowed=state.entries_allowed,
            open_positions=state.open_positions,
            risk_budget=budget,
            bid=state.bid if state.bid is not None else 0.0,
            ask=state.ask if state.ask is not None else 0.0,
            now_ms=now,
            position_id=(int(state.positions[0]["ticket"]) if len(state.positions) == 1 else None),
        )
        outcome = gate_entry(gi, self.cfg, strat)
        res.gate_reason = outcome.reason
        self._step(res, "gate", ok=outcome.ok, reason=outcome.reason)
        if not outcome.ok or outcome.intent is None:
            status = "wait" if outcome.reason == "wait" else "gated"
            self._update_proposal(proposal_id, status, outcome.reason)
            res.status = status
            probe = self._code_only(ctx, res, gi, strat, outcome.reason)
            if probe is None:
                return
            proposal_id, intent = probe  # the agent's own proposal stays as journaled
        elif outcome.intent.kind == "enter" and getattr(self, "_entered", False):
            # the agent also wants in, but this cycle's entry is already at the broker
            self._update_proposal(proposal_id, "gated", "already_entered")
            res.status, res.gate_reason = "gated", "already_entered"
            return
        else:
            intent = outcome.intent

        # Intent → gateway (the gateway re-runs the risk engine on every intent)
        self._record_intent(intent)
        result = self.gateway.send_intent(intent)
        self._finish_intent(result)
        res.intent_result = result
        self._step(
            res,
            "intent",
            intent_id=intent.intent_id,
            kind=intent.kind,
            status=result.status,
            risk_code=result.risk_code,
        )
        self._update_proposal(proposal_id, "sent", result.status)
        res.status = "sent"

    # --- pieces --------------------------------------------------------------------------------
    def _context(self, state: GatewayState) -> BotContext:
        now = self.clock_ms()
        event = self.event_fn() if self.event_fn else None
        positions = state.positions or []
        return BotContext(
            now_ms=now,
            cfg=self.cfg,
            features=self.features_fn(),
            gateway_state=state,
            signal_side=int(self.signal_fn()),
            recent_trades=list(self.trades_fn())[:10],
            lessons=list(self.lessons_fn())[:8],
            news_events=list(self.news_fn()),
            open_position=dict(positions[0]) if positions else None,
            calibration_line=self.calibration_fn() if self.calibration_fn else "",
            positioning_line=self.positioning_fn() if self.positioning_fn else "",
            signals_line=self.signals_fn() if self.signals_fn else "",
            next_event=event[0] if event else None,
            minutes_to_event=event[1] if event else None,
        )

    def _risk_budget(self, ctx: BotContext, res: CycleResult) -> int:
        run = self.registry.run("risk_advisor", ctx)
        out = self.registry.output_of(run)
        if isinstance(out, RiskBudget):
            budget, rules, advised = out.budget, out.hard_rules, out.advised
        else:  # breaker open / budget refused: code result only (AGENTS §3.3 escalation)
            budget, rules = hard_rules(ctx, 100)
            advised = None
        self._step(
            res,
            "risk_advisor",
            run_id=run.run_id,
            status=run.status,
            advised=advised,
            budget=budget,
            hard_rules=rules,
        )
        return budget

    def _proposal(self, ctx: BotContext, res: CycleResult) -> tuple[StrategyProposal | None, str]:
        if not self.registry.available("strategy", ctx.now_ms):
            why = "no_provider" if self.registry.provider is None else "breaker_open"
            if self.signal_only_fallback and self.strat.enabled and ctx.signal_side != 0:
                proposal = self._signal_only_proposal(ctx)
                proposal_id = uuid.uuid4().hex[:16]
                self._record_signal_only(proposal_id, proposal, ctx, why)
                self._step(res, "strategy", mode="signal_only", reason=why)
                return proposal, proposal_id
            res.gate_reason = why
            self._step(res, "strategy", mode="unavailable", reason=why, fallback="flat")
            return None, ""
        run = self.registry.run("strategy", ctx)
        out = self.registry.output_of(run)
        self._step(
            res,
            "strategy",
            run_id=run.run_id,
            status=run.status,
            degraded=run.degraded,
            action=getattr(out, "action", None),
        )
        if not isinstance(out, StrategyProposal):
            res.gate_reason = run.failure_reason or run.status
            return None, run.run_id
        return out, run.run_id

    def _code_only(
        self, ctx: BotContext, res: CycleResult, gi: GateInput, strat: StrategyConfig, why: str
    ) -> tuple[str, Intent] | None:
        """Capped code-only demo trades (D-068). When the Strategy agent declined a signal
        (it waited, or its confidence was under the bar), a demo account may still take a
        few of them a day, so the order path and the post-trade review run on real fills.
        Only an agent veto is overridden, never a code rule: the same gates run again on the
        rule's own stop and target, and the gateway's risk engine checks the intent as always."""
        o = self.cfg.owner
        cap = int(getattr(o, "code_only_demo_trades_per_day", 0) or 0)
        if cap <= 0 or o.mode != "demo" or self.cfg.account.environment != "demo":
            return None
        if why != "realtime" and getattr(self, "_entered", False):
            return None  # this cycle already sent its entry on the real-time path
        veto = why == "wait" or why.startswith("confidence_")
        if ctx.signal_side == 0 or not (veto or why == "realtime"):
            return None
        day = ctx.now_ms - ctx.now_ms % 86_400_000
        n, last = self.c.execute(
            "SELECT COUNT(*), MAX(created_ms) FROM proposals WHERE bot='code_only' "
            "AND gate_status='sent' AND created_ms >= ?",
            (day,),
        ).fetchone()
        if n >= cap:
            return None
        newest = self.c.execute(
            "SELECT MAX(created_ms) FROM proposals WHERE bot='code_only' AND gate_status='sent'"
        ).fetchone()[0]
        if newest is not None and ctx.now_ms - int(newest) < o.code_only_min_gap_minutes * 60_000:
            return None
        lo, hi, rr = atr_bounds(self.cfg, strat)
        stop = min(max(float(strat.params.get("stop_atr", 1.0)), lo), hi)
        target = max(float(strat.params.get("target_atr", 1.5)), stop * rr)
        side = "long" if ctx.signal_side > 0 else "short"
        p = StrategyProposal(
            action="enter",
            side=side,
            stop_atr=stop,
            target_atr=target,
            confidence=1.0,
            thesis=(
                f"code-only demo trade ({strat.id}): {side} on the rule's signal, "
                + (
                    "sent at once, before the agents answered. "
                    if why == "realtime"
                    else f"after the Strategy agent declined ({why}). "
                )
                + f"Demo account, code decides; {n + 1} of {cap} today."
            ),
            invalidation="the stop is hit",
            horizon_minutes=120,
            agrees_with_signal=True,
        )
        pid = uuid.uuid4().hex[:16]
        self._record_signal_only(pid, p, ctx, f"code_only:{why}", bot="code_only")
        out = gate_entry(
            replace(gi, proposal=p, proposal_id=pid, now_ms=self.clock_ms()), self.cfg, strat
        )
        self._step(res, "code_only", ok=out.ok, reason=out.reason, agent=why)
        if not out.ok or out.intent is None:
            self._update_proposal(pid, "gated", out.reason)
            return None
        res.gate_reason = "code_only"
        return pid, out.intent

    def _signal_only_proposal(self, ctx: BotContext) -> StrategyProposal:
        lo, hi, rr = atr_bounds(self.cfg, self.strat)
        stop = (lo + hi) / 2.0
        side = "long" if ctx.signal_side > 0 else "short"
        return StrategyProposal(
            action="enter",
            side=side,
            stop_atr=stop,
            target_atr=stop * max(rr, 1.0) * 1.5,
            confidence=1.0,
            thesis=f"deterministic signal only ({self.strat.id}): {side}, LLM unavailable",
            invalidation="signal flips or the stop is hit",
            horizon_minutes=120,
            agrees_with_signal=True,
        )

    # --- journal -------------------------------------------------------------------------------
    def _step(self, res: CycleResult, name: str, **data: Any) -> None:
        res.steps.append({"step": name, "at_ms": self.clock_ms(), **data})
        self._progress(res)

    def _snapshot(self, res: CycleResult, ctx: BotContext, state: GatewayState) -> None:
        """Keep what this decision knew (D-060): every bot input except the config, compressed.
        It makes any past decision inspectable and lets the veto report ask what code alone
        would have done. A failed write never affects the cycle."""
        try:
            f = ctx.features
            self.c.execute(
                "INSERT OR REPLACE INTO decision_snapshots(cycle_id, at_ms, signal_side, bid, ask, "
                "atr, inputs_z) VALUES (?,?,?,?,?,?,?)",
                (
                    res.cycle_id,
                    ctx.now_ms,
                    int(ctx.signal_side),
                    state.bid,
                    state.ask,
                    getattr(f, "atr", None) if f is not None else None,
                    zlib.compress(_stable(ctx.snapshot()).encode("utf-8")),
                ),
            )
        except Exception:  # noqa: BLE001
            log.debug("decision snapshot write failed", exc_info=True)

    def _progress(self, res: CycleResult) -> None:
        """Write the unfinished cycle (status `running`) so a viewer sees each step as it happens.
        `_journal` replaces the row at the end. A failed write here never affects the cycle."""
        live = getattr(self, "_live", None)
        if live is None or live[0] != res.cycle_id:
            return
        try:
            self.c.execute(
                "INSERT OR REPLACE INTO brain_cycles(cycle_id, started_ms, finished_ms, status, "
                "proposal_id, gate_reason, risk_budget, steps_json) VALUES (?,?,NULL,'running',"
                "?,?,?,?)",
                (
                    res.cycle_id,
                    live[1],
                    res.proposal_id,
                    res.gate_reason,
                    res.risk_budget,
                    _stable(res.steps),
                ),
            )
        except Exception:  # noqa: BLE001
            log.debug("cycle progress write failed", exc_info=True)

    def _journal(self, res: CycleResult, started: int) -> None:
        self.c.execute(
            "INSERT OR REPLACE INTO brain_cycles(cycle_id, started_ms, finished_ms, status, "
            "proposal_id, gate_reason, risk_budget, steps_json) VALUES (?,?,?,?,?,?,?,?)",
            (
                res.cycle_id,
                started,
                self.clock_ms(),
                res.status,
                res.proposal_id,
                res.gate_reason,
                res.risk_budget,
                _stable(res.steps),
            ),
        )

    def _update_proposal(self, proposal_id: str, gate_status: str, reason: str | None) -> None:
        self.c.execute(
            "UPDATE proposals SET gate_status=?, gate_reason=? WHERE proposal_id=?",
            (gate_status, reason, proposal_id),
        )

    def _record_signal_only(
        self,
        proposal_id: str,
        p: StrategyProposal,
        ctx: BotContext,
        why: str,
        bot: str = "signal_only",
    ) -> None:
        self.c.execute(
            "INSERT OR REPLACE INTO proposals(proposal_id, created_ms, bot, bundle_id, action, side, "
            "stop_atr, target_atr, confidence, thesis, invalidation, agrees_with_signal, "
            "inputs_hash, raw_json, gate_status, gate_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                proposal_id,
                ctx.now_ms,
                bot,
                self.strat.id,
                p.action,
                p.side,
                p.stop_atr,
                p.target_atr,
                p.confidence,
                p.thesis,
                p.invalidation,
                int(p.agrees_with_signal),
                context_hash(ctx),
                _stable({"final": p.model_dump(mode="json"), "why": why}),
                "proposed",
                None,
            ),
        )

    def _record_intent(self, intent: Intent) -> None:
        self.c.execute(
            "INSERT OR IGNORE INTO intents(intent_id, created_ms, proposal_id, kind, payload_json, "
            "status, source) VALUES (?,?,?,?,?,'sending',?)",
            (
                intent.intent_id,
                intent.created_ms,
                intent.proposal_id,
                intent.kind,
                intent.model_dump_json(),
                intent.source,
            ),
        )

    def _finish_intent(self, result: IntentResult) -> None:
        self.c.execute(
            "UPDATE intents SET status=?, risk_code=?, handled_ms=?, result_json=? WHERE intent_id=?",
            (
                result.status,
                result.risk_code,
                self.clock_ms(),
                result.model_dump_json(),
                result.intent_id,
            ),
        )

    # --- post-trade ----------------------------------------------------------------------------
    def review_closed_trade(
        self, trade: dict[str, Any], bars_1m: list[Any] | None = None
    ) -> AgentRun:
        """Review bot on one closed trade (ARCHITECTURE §3.3). Attribution is computed by code; the
        run records `postmortems` + deduplicated `lessons`. Callers may run this off the cycle."""
        attr = attribution(trade, bars_1m or [])
        ctx = BotContext(
            now_ms=self.clock_ms(),
            cfg=self.cfg,
            features=self.features_fn(),
            lessons=list(self.lessons_fn()),
            news_events=list(self.news_fn()),
            trade=dict(trade),
            attribution=attr,
            guidance=guidance_line(self.c, "review"),
        )
        return self.registry.run("review", ctx)
