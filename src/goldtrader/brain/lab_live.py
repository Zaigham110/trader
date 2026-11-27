"""Lab rules trading the demo account next to the main strategy (D-097).

The owner may name rules from the research notebook in `lab.live_ideas`. Each closed 1-minute bar
the brain computes such a rule's signal on its own long frame (a daily trend needs about 44
trading days, the main strategy's frame holds 20) and, on a signal, sends an entry through the
same gate and the same gateway as every other entry. Code only: no model is asked. Demo accounts
only. The gateway keeps its limits (one position at a time unless the owner raises it, the stop
limit, the loss limits) and trails the stop at the rule's own distance (`trail_by_bundle`).

A rule is refused here when the live path could not follow it faithfully: a time exit, an exit on
the opposite signal, a move to breakeven, a missing target, a trained-score filter, or a trailing
stop the gateway has not been told about.
"""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from goldtrader.brain.gates import GateInput, gate_entry
from goldtrader.config.schema import StrategyConfig
from goldtrader.contracts import GatewayState, IntentResult, StrategyProposal
from goldtrader.data.features import add_features
from goldtrader.data.resample import bars_to_frame
from goldtrader.db.repo import Repo
from goldtrader.gateway.market import LiveFeatures
from goldtrader.research import rules
from goldtrader.types import SessionState

log = logging.getLogger(__name__)

BOT = "lab_rule"
FRAME_DAYS = 150  # calendar days of 1-minute bars the rules see


def bundle_of(idea_id: int) -> str:
    return f"lab_{idea_id}"


@dataclass
class LiveRule:
    idea_id: int
    bundle_id: str
    spec: dict[str, Any]
    strategy: Any
    what: str


def why_not(spec: dict[str, Any], bundle_id: str, risk: Any) -> str | None:
    """Why the live path cannot follow this rule, or None when it can."""
    ex = spec["exit"]
    for k, text in (
        ("max_hold_min", "a time exit"),
        ("on_opposite", "an exit on the opposite signal"),
        ("breakeven_at_r", "a move to breakeven"),
    ):
        if ex.get(k):
            return f"it has {text}, which the gateway does not do"
    if ex.get("use_target") is False:
        return "it has no target"
    if any(f["type"] == "model" for f in spec["filters"]):
        return "it uses the trained score, which the brain cannot compute"
    want = None
    if ex.get("trail_atr"):
        want = (float(ex.get("trail_after_r", 0.0)), float(ex["trail_atr"]) / float(ex["stop_atr"]))
    have = risk.trail_by_bundle.get(bundle_id)
    if want is None:
        if have is None or have[1] > 0:
            return f"it has no trailing stop: set owner.risk.trail_by_bundle.{bundle_id} to [0, 0]"
    elif have is None or abs(have[0] - want[0]) > 1e-6 or abs(have[1] - want[1]) > 1e-6:
        return (
            f"its trailing stop needs owner.risk.trail_by_bundle.{bundle_id} = "
            f"[{want[0]:g}, {want[1]:g}]"
        )
    return None


class LabLive:
    def __init__(
        self,
        cfg: Any,
        repo: Repo,
        gateway: Any,
        clock_ms: Callable[[], int],
        features_fn: Callable[[GatewayState | None], LiveFeatures | None],
    ) -> None:
        self.cfg, self.repo, self.gateway, self.clock_ms = cfg, repo, gateway, clock_ms
        self.features_fn = features_fn
        self.c = repo.c
        self.rules: list[LiveRule] = []
        self.refused: dict[int, str] = {}
        ids = tuple(getattr(cfg.lab, "live_ideas", ()) or ())
        if not ids:
            return
        if cfg.owner.mode != "demo" or cfg.account.environment != "demo":
            self.refused = dict.fromkeys(ids, "lab rules trade demo accounts only")
        else:
            for i in ids:
                self._load(int(i))
        for i, why in self.refused.items():
            log.warning("lab rule %s is not traded: %s", i, why)
        for r in self.rules:
            log.info(
                "lab rule %s trades the demo account as %s: %s", r.idea_id, r.bundle_id, r.what
            )

    def _load(self, idea_id: int) -> None:
        row = self.c.execute(
            "SELECT spec_json, what FROM research_ideas WHERE id=?", (idea_id,)
        ).fetchone()
        if row is None:
            self.refused[idea_id] = "no such rule in the notebook"
            return
        try:
            spec = rules.validate(json.loads(row[0]), self.cfg.owner.risk.stop_atr_max)
            why = why_not(spec, bundle_of(idea_id), self.cfg.owner.risk)
            if why is None:
                self.rules.append(
                    LiveRule(idea_id, bundle_of(idea_id), spec, rules.Composed(spec), str(row[1]))
                )
                return
        except Exception as e:  # noqa: BLE001 - one bad rule must not stop the brain
            why = f"{type(e).__name__}: {e}"[:200]
        self.refused[idea_id] = why

    def frame(self, now_s: int) -> Any:
        bars = self.repo.load_bars(self.cfg.account.symbol, 60, start_s=now_s - FRAME_DAYS * 86400)
        if len(bars) < 500:
            return None
        return add_features(bars_to_frame(bars, 60))

    def on_bar(self, bar_time_s: int) -> list[tuple[str, str]]:
        """Called once for each fresh 1-minute bar. Returns (bundle, outcome) for every signal."""
        out: list[tuple[str, str]] = []
        if not self.rules:
            return out
        df = self.frame(bar_time_s + 60)
        if df is None or df.empty or int(df["time"].iloc[-1]) != bar_time_s:
            return out
        for r in self.rules:
            try:
                side = int(r.strategy.signals(df).side[-1])
                if side != 0:
                    out.append((r.bundle_id, self._enter(r, side, bar_time_s)))
            except Exception as e:  # noqa: BLE001
                log.exception("lab rule %s failed", r.idea_id)
                out.append((r.bundle_id, f"error: {type(e).__name__}"))
        return out

    def _enter(self, r: LiveRule, side: int, bar_time_s: int) -> str:
        state = self.gateway.state()
        if state is None:
            return "gateway_unavailable"
        if state.kill_switch or state.paused:
            return "blocked"
        now = self.clock_ms()
        ex = r.spec["exit"]
        p = StrategyProposal(
            action="enter",
            side="long" if side > 0 else "short",
            stop_atr=float(ex["stop_atr"]),
            target_atr=float(ex["target_atr"]),
            confidence=1.0,
            thesis=f"lab rule {r.idea_id}, code only (demo): {r.what}"[:500],
            invalidation="the stop is hit",
            horizon_minutes=240,
            agrees_with_signal=True,
        )
        pid = uuid.uuid4().hex[:16]
        self.c.execute(
            "INSERT OR REPLACE INTO proposals(proposal_id, created_ms, bot, bundle_id, action, side, "
            "stop_atr, target_atr, confidence, thesis, invalidation, agrees_with_signal, "
            "inputs_hash, raw_json, gate_status, gate_reason) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                pid,
                now,
                BOT,
                r.bundle_id,
                p.action,
                p.side,
                p.stop_atr,
                p.target_atr,
                p.confidence,
                p.thesis,
                p.invalidation,
                1,
                hashlib.sha256(f"{r.bundle_id}:{bar_time_s}".encode()).hexdigest()[:16],
                json.dumps(
                    {"final": p.model_dump(mode="json"), "why": "lab_rule", "idea": r.idea_id},
                    sort_keys=True,
                ),
                "proposed",
                None,
            ),
        )
        try:
            session = SessionState(state.session)
        except ValueError:
            session = SessionState.CLOSED
        strat = StrategyConfig(
            id=r.bundle_id,
            kind="trend_atr",  # a label the schema accepts: only the stop limits below are read
            mode="demo",
            stop_atr_max=self.cfg.owner.risk.stop_atr_max,
        )
        gate = gate_entry(
            GateInput(
                proposal=p,
                proposal_id=pid,
                proposal_age_s=0.0,
                bundle_id=r.bundle_id,
                signal_side=side,
                features=self.features_fn(state),
                session=session,
                entries_allowed=state.entries_allowed,
                open_positions=state.open_positions,
                risk_budget=100,  # the gateway's risk engine applies every loss limit itself
                bid=state.bid if state.bid is not None else 0.0,
                ask=state.ask if state.ask is not None else 0.0,
                now_ms=now,
            ),
            self.cfg,
            strat,
        )
        if not gate.ok or gate.intent is None:
            self._proposal(pid, "gated", gate.reason)
            return f"gated: {gate.reason}"
        intent = gate.intent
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
        result: IntentResult = self.gateway.send_intent(intent)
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
        self._proposal(pid, "sent", result.status)
        return f"sent: {result.status}" + (f" ({result.risk_code})" if result.risk_code else "")

    def _proposal(self, pid: str, status: str, reason: str | None) -> None:
        self.c.execute(
            "UPDATE proposals SET gate_status=?, gate_reason=? WHERE proposal_id=?",
            (status, reason, pid),
        )
