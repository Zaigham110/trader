"""Daily / monthly USD budget for bot calls (R-023; docs/LOCAL_LLM.md §4).

Budget reached → every bot call stops; execution safety, alerts and the kill command do not go
through this module and keep working (S-7). Spend is read from the `llm_calls` ledger so a restart
cannot reset it. Days and months are UTC.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol


class SpendStore(Protocol):
    def spent_since(self, since_ms: int) -> float: ...


def day_start_ms(now_ms: int) -> int:
    d = datetime.fromtimestamp(now_ms / 1000, tz=UTC)
    return int(d.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


def month_start_ms(now_ms: int) -> int:
    d = datetime.fromtimestamp(now_ms / 1000, tz=UTC)
    return int(d.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000)


# Roles whose agents share one line of the daily budget (`llm.agent_daily_usd`). Any other agent
# is its own role under its own name.
GROUPS: dict[str, tuple[str, ...]] = {
    "meeting": ("meeting_report", "coach", "head_trader_chair"),
    # an agent's assistants (`brain/assistants.py`) are paid from that agent's own line
    "head_trader": ("head_trader", "head_trader_assistant"),
}


def role_of(agent: str) -> tuple[str, tuple[str, ...]]:
    """The budget role an agent belongs to and every agent paid from that role's line."""
    for role, members in GROUPS.items():
        if agent in members:
            return role, members
    return agent, (agent,)


@dataclass(frozen=True)
class Budget:
    daily_usd: float
    monthly_usd: float
    # USD per UTC day for each role (2026-12-02); a role without a line has the shared limit only
    agent_daily: tuple[tuple[str, float], ...] = ()

    @classmethod
    def of(cls, llm: object) -> Budget:
        """The budget an `LLMConfig` describes, role lines included."""
        lines = getattr(llm, "agent_daily_usd", None) or {}
        return cls(
            float(llm.daily_budget_usd),  # type: ignore[attr-defined]
            float(llm.monthly_budget_usd),  # type: ignore[attr-defined]
            tuple(sorted((str(k), float(v)) for k, v in lines.items())),
        )

    def line(self, agent: str, store: object | None = None) -> float | None:
        """The daily line of the role `agent` belongs to, or None when it has none. A line the
        CEO set in the store's `company_settings` replaces the config value."""
        role, _ = role_of(agent)
        base = dict(self.agent_daily).get(role)
        if base is None:
            return None  # only a role the config gives a line can have one
        over = getattr(store, "role_line", None)
        if over is not None:
            try:
                got = over(role)
            except Exception:  # noqa: BLE001 - no settings table: the config value stands
                got = None
            if got is not None:
                return float(got)
        return base

    def spent_today(self, store: SpendStore, now_ms: int) -> float:
        return store.spent_since(day_start_ms(now_ms))

    def spent_month(self, store: SpendStore, now_ms: int) -> float:
        return store.spent_since(month_start_ms(now_ms))

    def role_spent_today(self, store: SpendStore, now_ms: int, agent: str) -> float:
        _, members = role_of(agent)
        return store.spent_since(day_start_ms(now_ms), members)  # type: ignore[call-arg]

    def refusal(
        self,
        store: SpendStore,
        now_ms: int,
        estimated_cost: float = 0.0,
        agent: str | None = None,
    ) -> str | None:
        """None when a call costing `estimated_cost` fits; else the reason it does not. With
        `agent`, that role's own daily line is checked first."""
        line = self.line(agent, store) if agent else None
        if agent and line is not None:
            used = self.role_spent_today(store, now_ms, agent)
            if used + estimated_cost >= line:
                role, _ = role_of(agent)
                return f"{role} budget {line:.2f} USD a day reached (spent {used:.4f})"
        today = self.spent_today(store, now_ms)
        if today + estimated_cost > self.daily_usd:
            return f"daily budget {self.daily_usd:.2f} USD reached (spent {today:.4f})"
        month = self.spent_month(store, now_ms)
        if month + estimated_cost > self.monthly_usd:
            return f"monthly budget {self.monthly_usd:.2f} USD reached (spent {month:.4f})"
        return None

    def allows(self, store: SpendStore, now_ms: int, estimated_cost: float = 0.0) -> bool:
        return self.refusal(store, now_ms, estimated_cost) is None
