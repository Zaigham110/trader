"""The Researcher (step 2 of D-098): the desk that tests the Head trader's ideas on stored history.

The Head trader asks a question in words (`ask_researcher`, a row in `research_requests`). This
agent turns it into at most four rules in the lab's rule language, runs each through the lab's
first two gates (enough trades; positive in each of three periods), and may confirm ONE rule, once,
on the years 2021 to 2023 that no rule was ever tuned on. It answers in plain words.

A test takes minutes, so this never runs inside the brain loop: `goldctl researcher-run` is its own
low-priority process, started by the brain when a request is queued (`queue_step`, `run_queue`).

Whether a rule becomes a tested skill is decided by code from the numbers of this run, never by
the model saying so. It reads prices and writes only its own tables, the lab notebook and the
floor log: it cannot place an order, change config or touch a limit.

No circuit breaker: its failures are mostly local (a long backtest, the run's own cost cap) and a
process killed in the middle of a trial would leave a breaker open for good. What bounds it
instead: the shared daily budget, its own daily cap (`DAILY_USD`), the Head trader's limit on
questions, and the brain failing a request that never starts or never finishes.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

from goldtrader.brain.floor import guidance_line
from goldtrader.contracts import Strict
from goldtrader.llm.budget import Budget, day_start_ms
from goldtrader.llm.prompts import register
from goldtrader.llm.provider import ToolSpec
from goldtrader.llm.runtime import AgentRun, AgentSpec, Tool, run_agent
from goldtrader.research import lab as lab_mod
from goldtrader.research import rules

log = logging.getLogger(__name__)

AGENT = "researcher"
UNSEEN_BEFORE_S = 1_704_067_200  # 2024-01-01 UTC: the unseen years end here
MAX_TESTS = 4
UNSEEN_MIN_TRADES = 100
DAILY_USD = 1.0  # this agent's own share of the desk's daily AI budget
STUCK_MS = 2 * 3_600_000  # running for longer than this: given up
WAITING_MS = 3 * 3_600_000  # queued for longer than this: nothing could start it
STUCK_ANSWER = "The Researcher did not finish in time."
WAITING_ANSWER = "The Researcher could not start."
BUDGET_ANSWER = "The Researcher has used its budget for today."
NO_PROVIDER_ANSWER = "The Researcher needs a model provider."
MAX_REQUESTS_PER_PROCESS = 2
OWN_GAP_MS = 6 * 3_600_000  # between two ideas of its own
OWN_QUESTION = "Own idea: the Researcher picks a setup nobody has tested yet."
LATER_GATES = ("robust", "luck", "blind")  # gates of the lab that come after the three periods

PROMPT = register(
    "researcher.system",
    3,
    "You are the Researcher of a gold (XAUUSD) trading desk. The Head trader, who decides the "
    "trades, asks you whether an idea works. You test it honestly on stored price history and "
    "report what the numbers say. You do not trade and you change nothing.\n\n"
    "How to work:\n"
    "- Call get_rule_language first. Then turn the question into concrete rules in that "
    "language: at most 4, each a real reading of the question, not small variations of one "
    "rule. If the question cannot be written in the language, say so in your answer.\n"
    "- Test each rule with test_rule. Code runs it on 1-minute bid/ask history with real "
    "spreads, one position at a time, over three separate periods. A rule counts only if it has "
    "enough trades and is positive in ALL three periods. Almost every rule fails this.\n"
    "- You have a limited number of turns. You may send several test_rule calls in one turn, "
    "and that is the best way to test more than one rule. Stop testing and write your answer "
    "as soon as you have what you need: you do not have to use all 4 tests.\n"
    "- If one rule is positive in all three periods, confirm it ONCE with confirm_on_unseen: the "
    "same rule, unchanged, on the years 2021 to 2023 that no rule was ever tuned on. You get one "
    "confirmation per question. Never change a rule after seeing its result on the unseen years "
    "and never tune a rule to them: that would spend the only honest check the desk has.\n"
    "- Report plainly. 'No, it does not work' is a good answer and the usual one. Give the "
    "numbers: trades, average R, net USD, and the period that failed. Do not dress a failure up "
    "and do not promise anything about the future.\n\n"
    "- Sometimes nobody asked and you are told to test an idea of your own. Then pick ONE idea "
    "that is different in kind from everything listed as already tested (another entry type, "
    "another time of day, another market condition), not a variation of a rule that failed. "
    "Prefer ideas that fit what the Head trader has been seeing. Say the idea in one sentence in "
    "`idea`. Everything else is the same: the same tests, the same honesty, and 'it does not "
    "work' is still the usual answer.\n\n"
    "What the numbers mean: R is a multiple of the amount risked on a trade (entry to stop), so "
    "+0.10 R means a tenth of the risk earned per trade on average. Spread and commission are "
    "already included. net is in USD at the smallest lot.\n\n"
    "Your output: `answer` is for the Head trader, in plain words, 20 to 900 characters. Offer a "
    "skill (skill_name, skill_text, skill_rule_json) only for a rule that was positive in all "
    "three periods AND held on the unseen years; otherwise leave the three skill fields null. "
    "skill_text says when it applies, the entry, the stop, the target and what cancels it. "
    "skill_rule_json is that rule exactly as you tested it. Code checks the numbers and decides "
    "whether the skill is kept.\n"
    "Output the ResearchAnswer JSON only.",
)


class ResearchAnswer(Strict):
    answer: str = Field(min_length=20, max_length=900)
    idea: str | None = Field(None, max_length=300)  # its own idea, when nobody asked
    skill_name: str | None = Field(None, max_length=80)
    skill_text: str | None = Field(None, max_length=500)
    skill_rule_json: str | None = Field(None, max_length=2000)


def _obj(props: dict[str, Any] | None = None) -> dict[str, Any]:
    props = props or {}
    return {
        "type": "object",
        "properties": props,
        "required": list(props),
        "additionalProperties": False,
    }


_ANSWER_NOW = (
    "You already have the rule language. Do not call any more tools. Reply now with the "
    "ResearchAnswer JSON: answer, and the three skill fields (null when there is no skill)."
)


def _one_line(text: Any, n: int) -> str:
    return " ".join(str(text).split())[:n]


def _refuse(why: str) -> dict[str, Any]:
    return {"status": "refused", "error": why}


_CLOSED = "this question is closed: the result was not kept"


# ------------------------------------------------------------------ the queue
def fail_queued(conn: sqlite3.Connection, now_ms: int, answer: str) -> int:
    """Mark every queued request failed with a plain reason. Returns how many."""
    try:
        cur = conn.execute(
            "UPDATE research_requests SET status='failed', finished_ms=?, answer=? "
            "WHERE status='queued'",
            (now_ms, _one_line(answer, 400)),
        )
    except sqlite3.Error:  # an older database without the table
        return 0
    return int(cur.rowcount)


def requeue_orphans(conn: sqlite3.Connection) -> int:
    """Called once when the brain starts. The Researcher runs as a child of the brain, so a
    request still 'running' then has lost its process: it goes back in the queue instead of
    blocking all research for two hours (found 2026-11-30, after a restart of the brain)."""
    try:
        return conn.execute(
            "UPDATE research_requests SET status='queued', started_ms=NULL WHERE status='running'"
        ).rowcount
    except sqlite3.Error:  # an older database without the table
        return 0


def queue_step(conn: sqlite3.Connection, now_ms: int) -> bool:
    """Called by the brain once a minute. A request left 'running' for over two hours, or left
    'queued' for over three, is marked failed, so the queue cannot jam and nothing is started for
    it for ever. Returns True when a `researcher-run` process should be started: something is
    queued and nothing is running."""
    try:
        conn.execute(
            "UPDATE research_requests SET status='failed', finished_ms=?, answer=? "
            "WHERE status='running' AND COALESCE(started_ms, 0) < ?",
            (now_ms, STUCK_ANSWER, now_ms - STUCK_MS),
        )
        conn.execute(
            "UPDATE research_requests SET status='failed', finished_ms=?, answer=? "
            "WHERE status='queued' AND created_ms < ?",
            (now_ms, WAITING_ANSWER, now_ms - WAITING_MS),
        )
        queued = conn.execute(
            "SELECT COUNT(*) FROM research_requests WHERE status='queued'"
        ).fetchone()[0]
        running = conn.execute(
            "SELECT COUNT(*) FROM research_requests WHERE status='running'"
        ).fetchone()[0]
    except sqlite3.Error:  # an older database without the table
        return False
    return bool(queued) and not running


def own_idea_step(conn: sqlite3.Connection, now_ms: int, per_day: int) -> bool:
    """Called by the brain once a minute. When nobody has asked anything, the Researcher is given
    a question of its own, at most `per_day` each UTC day and six hours apart, so the desk's
    history does not sit unused while everyone waits (found 2026-11-30: two questions in two
    days, both from the meeting). Returns True when a request was queued."""
    if per_day <= 0:
        return False
    try:
        busy = conn.execute(
            "SELECT COUNT(*) FROM research_requests WHERE status IN ('queued', 'running')"
        ).fetchone()[0]
        today, last = conn.execute(
            "SELECT COALESCE(SUM(created_ms >= ?), 0), MAX(created_ms) FROM research_requests "
            "WHERE asked_by=?",
            (day_start_ms(now_ms), AGENT),
        ).fetchone()
        if busy or int(today) >= per_day or (last is not None and now_ms - int(last) < OWN_GAP_MS):
            return False
        if spent_today(conn, now_ms) >= DAILY_USD:
            return False
        conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question) VALUES (?,?,?)",
            (now_ms, AGENT, OWN_QUESTION),
        )
    except sqlite3.Error:  # an older database without the table
        return False
    return True


def spent_today(conn: sqlite3.Connection, now_ms: int) -> float:
    """USD this agent's model calls cost since UTC midnight."""
    v = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM llm_calls WHERE agent=? AND created_ms >= ?",
        (AGENT, day_start_ms(now_ms)),
    ).fetchone()[0]
    return float(v or 0.0)


def budget_refusal(cfg: Any, conn: sqlite3.Connection, store: Any, now_ms: int) -> str | None:
    """A plain sentence when no run may start now (this agent's daily cap, or the desk's shared
    budget), else None."""
    if spent_today(conn, now_ms) >= DAILY_USD:
        return BUDGET_ANSWER
    if Budget(cfg.llm.daily_budget_usd, cfg.llm.monthly_budget_usd).refusal(store, now_ms):
        return "The desk's AI budget is used up: the Researcher did not start."
    return None


def load_unseen(path: str | Path, cfg: Any) -> Any:
    """The 2021 to 2023 frame from the old history database, or None when the file is missing or
    holds too little. Opened read-only, and always cut before 2024: the file also holds newer
    bars, which the lab has already used."""
    p = Path(path)
    if not p.exists():
        return None
    from goldtrader.data.features import add_features
    from goldtrader.data.resample import bars_to_frame
    from goldtrader.db.repo import Repo

    conn = sqlite3.connect(f"{p.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        bars = Repo(conn).load_bars(cfg.account.symbol, 60, end_s=UNSEEN_BEFORE_S)
    finally:
        conn.close()
    if len(bars) < 500:
        return None
    return add_features(bars_to_frame(bars, 60))


def run_queue(
    cfg: Any,
    conn: sqlite3.Connection,
    store: Any,
    *,
    build_lab: Callable[[], Any],
    build_provider: Callable[[], Any],
    build_unseen: Callable[[], Any],
    clock_ms: Callable[[], int],
    log_line: Callable[[str], None] = lambda _m: None,
    max_requests: int = MAX_REQUESTS_PER_PROCESS,
) -> list[str]:
    """What one `researcher-run` process does: answer the queued requests, at most `max_requests`,
    and return one outcome per request. Whatever goes wrong before the first request is taken
    (the budget, the history, the provider), no request is left queued: each is marked failed
    with a plain reason, so the brain does not start this again for the same question."""
    if conn.execute("SELECT 1 FROM research_requests WHERE status='queued'").fetchone() is None:
        log_line("nothing is queued")
        return []
    why = budget_refusal(cfg, conn, store, clock_ms())
    if why is not None:  # before the lab is built: that alone takes a while
        n = fail_queued(conn, clock_ms(), why)
        log_line(f"{n} request(s) not started: {why}")
        return ["failed: budget"] * n
    try:
        lab = build_lab()
        provider = build_provider()
        try:
            unseen = build_unseen()
        except Exception as e:  # noqa: BLE001 - without it rules are tested but not confirmed
            log_line(f"the older history could not be read ({type(e).__name__}: {e})")
            unseen = None
        agent = Researcher(cfg, conn, provider, store, clock_ms, lab, unseen)
    except Exception as e:  # noqa: BLE001 - nothing may stay queued behind a start that fails
        log.exception("the researcher could not start")
        why = _one_line(f"The Researcher could not start ({type(e).__name__}: {e})", 300) + "."
        n = fail_queued(conn, clock_ms(), why)
        log_line(f"{n} request(s) failed: {why}")
        return ["failed: could not start"] * n
    log_line(
        f"unseen years ready ({len(agent.unseen)} bars before 2024)"
        if agent.unseen is not None
        else "no older history in use: rules can be tested but not confirmed"
    )
    outcomes: list[str] = []
    for _ in range(max_requests):
        rid = agent.next_request()
        if rid is None:
            break
        outcomes.append(agent.run_request(rid))
        log_line(f"request {rid}: {outcomes[-1]}")
        if agent.last_status == "timeout":
            # The run was abandoned in the middle of a tool: that thread may still be working in
            # this process. The next question gets a fresh process.
            log_line("stopping after a timeout; the next question gets a new process")
            break
    return outcomes


# ------------------------------------------------------------------ the agent
class Researcher:
    """Handles one request per run. `lab` needs `.evaluate(spec, stop_after=2)`,
    `._run(df, strategy, opts)` and `.stop_max` (a `research.lab.Lab`, or a stand-in in tests)."""

    def __init__(
        self,
        cfg: Any,
        conn: sqlite3.Connection,
        provider: Any,
        store: Any,
        clock_ms: Callable[[], int],
        lab: Any,
        unseen_frame: Any = None,
    ) -> None:
        self.cfg, self.c, self.provider, self.store = cfg, conn, provider, store
        self.clock_ms, self.lab = clock_ms, lab
        self.stop_max = float(lab.stop_max)
        self.unseen = self._cut(unseen_frame)
        if self.unseen is not None and self._lab_has_seen_them():
            log.warning(
                "the lab's own history starts before 2024: the older years are not unseen, "
                "so nothing will be confirmed on them"
            )
            self.unseen = None
        self.budget = Budget(cfg.llm.daily_budget_usd, cfg.llm.monthly_budget_usd)
        self.last_status: str | None = None  # how the last agent run ended (ok, timeout, ...)
        self._reset(None, "")
        self.spec = AgentSpec(
            name=AGENT,
            tier="standard",
            system_prompt=PROMPT,
            build_messages=self._messages,
            output_model=ResearchAnswer,
            tools=self._tools(),
            timeout_s=3600.0,
            max_turns=24,
            max_cost_usd=0.60,
            effort=cfg.llm.tiers["standard"].effort,
            max_tokens=4096,
        )
        if provider is not None:
            store.record_prompt(PROMPT)

    @staticmethod
    def _cut(frame: Any) -> Any:
        """Never trust the caller with the cut: only bars before 2024 are unseen."""
        if frame is None:
            return None
        try:
            frame = frame[frame["time"] < UNSEEN_BEFORE_S]
        except (KeyError, TypeError):
            return None
        return frame if len(frame) >= 500 else None

    def _lab_has_seen_them(self) -> bool:
        full = getattr(self.lab, "full", None)
        if full is None:
            return False
        try:
            return len(full) > 0 and int(full["time"].iloc[0]) < UNSEEN_BEFORE_S
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            return False

    def _window(self) -> list[int] | None:
        cuts = getattr(self.lab, "cuts", None)
        try:
            return [int(cuts[0]), int(cuts[3])] if cuts else None
        except (TypeError, ValueError, IndexError):
            return None

    def _reset(self, request_id: int | None, question: str) -> None:
        self._request_id, self._question = request_id, question
        self._tests: dict[str, dict[str, Any]] = {}  # rule key -> what test_rule returned
        self._specs: dict[str, dict[str, Any]] = {}  # rule key -> the rule in canonical form
        self._confirmed: dict[str, dict[str, Any]] = {}  # rule key -> the unseen result
        self._confirm_used = False
        self._language_calls = 0

    # ------------------------------------------------------------------ the queue
    def next_request(self) -> int | None:
        row = self.c.execute(
            "SELECT id FROM research_requests WHERE status='queued' ORDER BY id LIMIT 1"
        ).fetchone()
        return int(row[0]) if row else None

    def run_request(self, request_id: int) -> str:
        """Take one queued request, run the agent, write the answer. Returns a short outcome.
        Never raises, and never leaves the request 'running'."""
        try:
            row = self.c.execute(
                "SELECT question, asked_by FROM research_requests WHERE id=?",
                (int(request_id),),
            ).fetchone()
            if row is None:
                return "not found"
            now = self.clock_ms()
            took = self.c.execute(
                "UPDATE research_requests SET status='running', started_ms=? "
                "WHERE id=? AND status='queued'",
                (now, int(request_id)),
            )
            if not took.rowcount:
                return "not queued"  # another process has it, or it is finished
        except Exception:  # noqa: BLE001
            log.exception("researcher could not take request %s", request_id)
            return "failed: error"
        self.last_status = None
        try:
            return self._work(int(request_id), str(row[0]), now, own=str(row[1]) == AGENT)
        except Exception as e:  # noqa: BLE001 - also a database error while saving the answer
            log.exception("researcher run crashed")
            self.last_status = self.last_status or "error"
            try:
                self.c.execute(
                    "UPDATE research_requests SET status='failed', finished_ms=?, answer=? "
                    "WHERE id=? AND status='running'",
                    (
                        self.clock_ms(),
                        f"The Researcher could not finish (error: {type(e).__name__}).",
                        int(request_id),
                    ),
                )
            except Exception:  # noqa: BLE001 - the brain fails it after two hours
                log.exception("researcher could not mark request %s failed", request_id)
            return "failed: error"
        finally:
            # closed: a tool thread the runtime abandoned must not write into what comes next
            self._request_id = None

    def _work(self, request_id: int, question: str, now: int, own: bool = False) -> str:
        self._reset(request_id, question)
        if own:
            self.say("wake", "Nobody asked: the Researcher is testing an idea of its own")
        else:
            self.say("wake", f"Researcher took the question: {question}")
        if spent_today(self.c, now) >= DAILY_USD:
            self.last_status = "budget"
            self._finish("failed", BUDGET_ANSWER, None, failure="daily cap of this agent")
            self.say("decision", BUDGET_ANSWER)
            return "failed: budget"
        run: AgentRun = run_agent(
            self.spec,
            {"question": question, "now_ms": now, "own": own},
            self.provider,
            self.store,
            now_ms=now,
            breaker=None,
            budget=self.budget,
        )
        self.last_status = run.status
        out = run.output
        if run.status != "ok" or not isinstance(out, ResearchAnswer):
            return self._no_answer(run)
        skill, why_not = self._decide_skill(out)
        answer = out.answer
        idea = _one_line(out.idea, 300) if own and out.idea else ""
        if idea:  # the question on record becomes what it chose to test
            self.c.execute(
                "UPDATE research_requests SET question=? WHERE id=?",
                (f"Own idea: {idea}", request_id),
            )
        skill_id = same_as = None
        if skill is not None:
            spec_json = json.dumps(skill["spec"], sort_keys=True)
            dup = self.c.execute(
                "SELECT id FROM skills WHERE status='tested' AND spec_json=? LIMIT 1", (spec_json,)
            ).fetchone()
            if dup is not None:
                same_as = int(dup[0])
                answer += f" This rule is already kept as tested skill #{same_as}."
            else:
                cur = self.c.execute(
                    "INSERT INTO skills(created_ms, request_id, name, text, spec_json, "
                    "evidence_json) VALUES (?,?,?,?,?,?)",
                    (
                        self.clock_ms(),
                        request_id,
                        skill["name"],
                        skill["text"],
                        spec_json,
                        json.dumps(skill["evidence"]),
                    ),
                )
                skill_id = int(cur.lastrowid)
        elif why_not:
            answer += f" The skill it offered was not accepted: {why_not}."
        self._finish(
            "done", answer, run, skill_id=skill_id, skill_refused=why_not, same_as_skill=same_as
        )
        tail = f" Kept as tested skill #{skill_id}: {skill['name']}." if skill_id else ""
        lead = f"Researcher tested its own idea ({idea}):" if idea else "Researcher answered:"
        self.say("decision", f"{lead} {out.answer}{tail}")
        return f"done: skill #{skill_id} saved" if skill_id else "done"

    def _no_answer(self, run: AgentRun) -> str:
        """The agent run ended without a valid answer. What it had tested is not thrown away:
        code writes the answer from the recorded numbers. No skill is ever saved from here."""
        reason = run.failure_reason or ""
        log.warning("researcher run %s: %s", run.status, reason)
        if "max_turns" in reason:
            lead = "ran out of turns before writing its answer"
        elif run.status == "timeout":
            lead = "ran out of time before writing its answer"
        elif run.status == "budget":
            lead = "ran out of budget before writing its answer"
        else:
            lead = f"did not write its answer ({run.status})"
        tested = {k: t for k, t in self._tests.items() if t.get("status") == "tested"}
        if not tested:
            answer = f"The Researcher {lead} and had tested nothing."
            self._finish("failed", answer, run, failure=_one_line(reason, 300))
            self.say("decision", answer)
            return f"failed: {run.status}"
        answer = self._in_code_words(lead, tested)
        self._finish("done", answer, run, failure=_one_line(reason, 300), answered_by="code")
        self.say("decision", answer)
        return f"done: no answer from the model ({run.status}); written from the results"

    def _in_code_words(self, lead: str, tested: dict[str, dict[str, Any]]) -> str:
        def nums(t: dict[str, Any]) -> str:
            return f"{float(t['mean_r']):+.2f} R on {int(t['n']):,} trades"

        n = len(tested)
        text = f"The Researcher {lead}. What it found: {n} rule{'s' if n != 1 else ''} tested; "
        good = [(k, t) for k, t in tested.items() if t.get("positive_in_all_periods")]
        if not good:
            best = max(tested.values(), key=lambda t: float(t["mean_r"]))
            text += (
                f"none was positive in all three periods. The best was: "
                f"{best['what'].rstrip('.')}: {nums(best)} ({best.get('why') or 'failed'})."
            )
            return text if len(text) <= 900 else text[:899] + "…"
        text += f"{len(good)} {'was' if len(good) == 1 else 'were'} positive in all three periods"
        parts = []
        for k, t in good[:2]:
            part = f" ({t['what'].rstrip('.')}): {nums(t)}"
            u = self._confirmed.get(k)
            if u is None:
                part += "; it was not confirmed on the unseen years"
            elif u.get("holds"):
                part += f"; on the unseen years 2021 to 2023 it held ({nums(u)})"
            elif float(u["mean_r"]) <= 0:
                part += (
                    f"; on the unseen years 2021 to 2023 it lost ({nums(u)}), so it does not hold"
                )
            else:
                part += (
                    f"; on the unseen years 2021 to 2023 it did not hold ({nums(u)}: "
                    f"{u.get('why') or 'not enough'})"
                )
            parts.append(part)
        text += ";".join(parts) + ". No skill was kept: the run did not finish."
        return text if len(text) <= 900 else text[:899] + "…"

    def _finish(self, status: str, answer: str, run: AgentRun | None, **extra: Any) -> None:
        results = {
            "tests": [
                {"key": k, "spec": self._specs.get(k), **t} for k, t in self._tests.items()
            ],
            "unseen": next(
                ({"key": k, **u} for k, u in self._confirmed.items()), None
            ),
            "run": {
                "status": run.status if run else "not run",
                "turns": run.turns if run else 0,
                "cost_usd": round(run.cost_usd, 4) if run else 0.0,
            },
            **extra,
        }  # fmt: skip
        self.c.execute(
            "UPDATE research_requests SET status=?, finished_ms=?, run_id=?, answer=?, "
            "results_json=? WHERE id=?",
            (
                status,
                self.clock_ms(),
                run.run_id if run else None,
                answer,
                json.dumps(results, default=str),
                self._request_id,
            ),
        )

    def _decide_skill(self, out: ResearchAnswer) -> tuple[dict[str, Any] | None, str | None]:
        """(the skill to save, None) when the numbers of this run support it; (None, why) when
        the model offered one that they do not; (None, None) when it offered none."""
        if not (out.skill_rule_json or out.skill_name or out.skill_text):
            return None, None
        if not out.skill_rule_json:
            return None, "it came without its rule"
        canon, problem = self._parse({"rule_json": out.skill_rule_json})
        if canon is None:
            return None, f"its rule is not valid ({_one_line(problem, 120)})"
        k = rules.key(canon)
        test = self._tests.get(k)
        if test is None:
            return None, "its rule is not one that was tested for this question"
        if test.get("rejected_by_lab"):
            return None, f"the lab had already rejected its rule at the {test['failed_at']} gate"
        if not test.get("positive_in_all_periods"):
            return None, "its rule was not positive in all three periods"
        unseen = self._confirmed.get(k)
        if unseen is None:
            return None, "its rule was not confirmed on the unseen years"
        if not unseen.get("holds"):
            return None, "its rule did not hold on the unseen years"
        what = rules.describe(canon)  # what was tested, in code's words: the model adds notes
        notes = _one_line(out.skill_text or "", 500)
        return {
            "name": _one_line(out.skill_name or what, 80),
            "text": what + (f" Notes: {notes}" if notes else ""),
            "spec": canon,
            "evidence": {
                "discovery": test,
                "unseen": unseen,
                "unseen_uses_before": unseen.get("unseen_uses_before"),
            },
        }, None

    # ------------------------------------------------------------------ what it is told
    def _messages(self, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        w = self._window()
        days = f"{round((w[1] - w[0]) / 86400)} days of" if w else "the stored"
        try:
            used = self.c.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0]
        except sqlite3.Error:
            used = 0
        if self.unseen is not None:
            unseen = (
                "The unseen years (2021 to 2023) are available for one confirmation. They have "
                f"been used {used} time(s) so far by all questions together; every use makes "
                "them a little less unseen."
            )
        else:
            unseen = (
                "The unseen years (2021 to 2023) are NOT available on this machine: "
                "confirm_on_unseen will refuse, no skill can be kept, and your answer should say "
                "that a rule that passed is not yet confirmed."
            )
        guide = guidance_line(self.c, AGENT)
        guide = f"{guide}\n\n" if guide else ""
        if ctx.get("own"):
            ask = (
                "Nobody has asked you anything, so test ONE idea of your own.\n\n"
                f"Already tested (do not repeat these or small variations of them):\n"
                f"{self._tested_lines()}\n\n"
                f"What the Head trader has been seeing:\n{self._head_lines()}\n\n"
                "Put the idea in one sentence in `idea`."
            )
        else:
            ask = f"The Head trader asks:\n{ctx['question']}"
        text = (
            f"{ask}\n\n"
            f"What you test on: {days} 1-minute gold history, split into three periods A, B, C. "
            f"{unseen}\n\n"
            f"{guide}"
            f"You may test at most {MAX_TESTS} rules. Call get_rule_language, test (several "
            "test_rule calls in one turn are fine), confirm at most one rule that was positive in "
            "all three periods, then return the ResearchAnswer JSON."
        )
        return [{"role": "user", "content": text}]

    def _tested_lines(self) -> str:
        rows = self.c.execute(
            "SELECT question, answer FROM research_requests WHERE status='done' "
            "ORDER BY id DESC LIMIT 15"
        ).fetchall()
        return (
            "\n".join(f"- {_one_line(r[0], 200)} -> {_one_line(r[1], 220)}" for r in rows)
            or "- nothing yet"
        )

    def _head_lines(self) -> str:
        try:
            rows = self.c.execute(
                "SELECT action, side, thesis FROM proposals WHERE bot='head_trader' "
                "ORDER BY created_ms DESC LIMIT 5"
            ).fetchall()
        except sqlite3.Error:
            rows = []
        return (
            "\n".join(f"- {r[0]}{' ' + r[1] if r[1] else ''}: {_one_line(r[2], 200)}" for r in rows)
            or "- no decisions on record yet"
        )

    # ------------------------------------------------------------------ tools
    def _tools(self) -> list[Tool]:
        rule = {"rule_json": {"type": "string", "minLength": 10, "maxLength": 2000}}
        specs = [
            (
                "get_rule_language",
                "The rule language: the allowed entry, filter and exit blocks with their "
                "[low, high] ranges, the owner's stop limit, and one worked example.",
                _obj(),
                self.get_rule_language,
            ),
            (
                "test_rule",
                "Test one rule on the stored history. rule_json is the rule as a JSON string. "
                f"Takes a few minutes. At most {MAX_TESTS} tests per question; a rule that is "
                "not valid is returned with the reason and does not count. Several calls in one "
                "turn are allowed.",
                _obj(rule),
                self.test_rule,
            ),
            (
                "confirm_on_unseen",
                "Run one rule, unchanged, on the unseen years 2021 to 2023. Only for a rule "
                "that test_rule found positive in all three periods, and only once per question.",
                _obj(rule),
                self.confirm_on_unseen,
            ),
        ]
        return [Tool(ToolSpec(n, d, schema), h) for n, d, schema, h in specs]

    def get_rule_language(self, _: dict[str, Any]) -> dict[str, Any]:
        # Two real runs ended at the turn limit without an answer: with its tests used up the
        # model called this tool again and again instead of answering. Told plainly that the
        # tools are closed, it answers at once (checked against the real model).
        self._language_calls = getattr(self, "_language_calls", 0) + 1
        if self._language_calls > 1:
            return {"status": "closed", "note": _ANSWER_NOW}
        stop = min(4.0, self.stop_max)
        example = {
            "entry": {"type": "pullback", "minutes": 15, "trend_minutes": 60},
            "filters": [{"type": "hours", "from": 7, "to": 17}],
            "exit": {"stop_atr": stop, "target_atr": round(stop * 2, 2)},
        }
        grammar = rules.grammar()
        grammar["filters"].pop("model", None)  # the trained score is not for the Head trader
        return {
            "blocks_and_ranges": grammar,
            "stop_atr_at_most": self.stop_max,
            "how_to_write": (
                "A rule is one JSON object with one entry, a list of up to three filters (may be "
                "empty) and one exit. Settings are plain keys of their block. Leave an entry "
                "setting out to take its default; a filter needs every setting listed for it. "
                "Entries are decided on completed bars and filled on the next 1-minute bar. Stops "
                "and targets are multiples of the 1-minute ATR; the target must be at least the "
                "stop. Filters only remove signals. Hours are UTC."
            ),
            "example": example,
            "example_in_words": rules.describe(rules.validate(example, self.stop_max)),
        }

    def _parse(self, a: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        try:
            canon = rules.validate(json.loads(a["rule_json"]), self.stop_max)
        except rules.RuleError as e:
            return None, str(e)
        except (ValueError, TypeError) as e:
            return None, f"rule_json is not valid JSON: {_one_line(e, 120)}"
        if any(f["type"] == "model" for f in canon["filters"]):
            return (
                None,
                "the trained score cannot be used by the Head trader: drop the model filter",
            )
        return canon, ""

    def test_rule(self, a: dict[str, Any]) -> dict[str, Any]:
        rid = self._request_id  # a thread the runtime abandoned may return after this changed
        canon, problem = self._parse(a)
        if canon is None:
            return {
                "status": "invalid",
                "error": problem,
                "note": "not counted as a test: fix the rule and send it again",
            }
        k = rules.key(canon)
        if k in self._tests:
            return {**self._tests[k], "note": "you already tested this rule for this question"}
        if len(self._tests) >= MAX_TESTS:
            return _refuse(
                f"you have used all {MAX_TESTS} tests for this question: answer with what you have"
            )
        idea_id, _why = lab_mod.propose(
            self.c,
            canon,
            source="researcher",
            rationale=_one_line(self._question, 600),
            expectation="",
            now_ms=self.clock_ms(),
            stop_atr_max=self.stop_max,
        )
        res: dict[str, Any] | None = None
        old = on_paper = False
        if idea_id is None:  # the same rule is in the lab notebook already
            row = self.c.execute(
                "SELECT id, results_json, paper_bundle FROM research_ideas WHERE key=?", (k,)
            ).fetchone()
            if row is not None:
                idea_id, on_paper = int(row[0]), row[2] is not None
                try:
                    was = json.loads(row[1]) if row[1] else None
                except ValueError:
                    was = None
                now_window = self._window()
                if (
                    isinstance(was, dict)
                    and was.get("periods")
                    # judged on another stretch of history: not the same test, so run it again
                    and (now_window is None or was.get("window") == now_window)
                ):
                    res, old = was, True
        if res is None:
            self.say("look", f"Testing: {rules.describe(canon)}")
            try:
                res = self.lab.evaluate(canon, stop_after=2)
            except Exception as e:  # noqa: BLE001 - one bad rule must not end the run
                res = {
                    "gate": 0,
                    "status": "error",
                    "failed_at": "error",
                    "why": f"{type(e).__name__}: {e}"[:200],
                }
            if self._request_id != rid:
                return _refuse(_CLOSED)
            if idea_id is not None and not on_paper:
                self._to_notebook(idea_id, res)
        out = self._summary(canon, res)
        if old:
            out["note"] = "this rule was tested before: this is the result on record"
        self._tests[k], self._specs[k] = out, canon
        left = MAX_TESTS - len(self._tests)
        if out["status"] == "error":
            self.say("look", f"The test could not run: {out['why']}")
        else:
            verdict = (
                "positive in all three periods"
                if out["positive_in_all_periods"]
                else out.get("why") or "not positive in all three periods"
            )
            self.say(
                "look", f"Result: {out['n']:,} trades, {out['mean_r']:+.2f} R per trade; {verdict}"
            )
        return {**out, "tests_left": left}

    def _to_notebook(self, idea_id: int, res: dict[str, Any]) -> None:
        """Record a test the way a lab session does. A rule that passed the three periods is left
        open (no `tested_ms`), so the lab's costly gates can still be run on it later; anything
        else is a finished result."""
        if int(res.get("gate") or 0) >= 2 and res.get("status") == "pending":
            self.c.execute(
                "UPDATE research_ideas SET gate=2, results_json=?, status='proposed', "
                "failed_at=NULL, lesson=NULL, tested_ms=NULL WHERE id=?",
                (json.dumps(res), idea_id),
            )
        else:
            lab_mod.record(self.c, idea_id, res, self.clock_ms())

    @staticmethod
    def _summary(canon: dict[str, Any], res: dict[str, Any]) -> dict[str, Any]:
        rejected = res.get("failed_at") in LATER_GATES
        out: dict[str, Any] = {
            "status": "error" if res.get("status") == "error" else "tested",
            "what": rules.describe(canon),
            "n": int(res.get("n") or 0),
            "mean_r": float(res.get("mean_r") or 0.0),
            "net_usd": float(res.get("net") or 0.0),
            "periods": [[p["n"], p["mean_r"], p["net"]] for p in res.get("periods") or []],
            # a rule the lab threw out at a later gate is not usable, whatever its periods say
            "positive_in_all_periods": int(res.get("gate") or 0) >= 2 and not rejected,
        }
        w = res.get("window")
        if isinstance(w, list) and len(w) == 2:
            out["days"] = round((w[1] - w[0]) / 86400)
        p = (res.get("entry") or {}).get("p_adjusted")
        if p is not None:
            out["entry_p"] = p
        if rejected:
            out["rejected_by_lab"], out["failed_at"] = True, res["failed_at"]
            out["why"] = (
                "this rule passed the three periods but the lab later rejected it: "
                f"{res.get('why') or 'failed the ' + str(res['failed_at']) + ' gate'}"
            )
        elif not out["positive_in_all_periods"] or out["status"] == "error":
            out["why"] = str(res.get("why") or "not positive in all three periods")
        return out

    def confirm_on_unseen(self, a: dict[str, Any]) -> dict[str, Any]:
        rid = self._request_id
        canon, problem = self._parse(a)
        if canon is None:
            return {"status": "invalid", "error": problem}
        if self.unseen is None:
            return _refuse(
                "the older history (2021 to 2023) is not available on this machine: say in your "
                "answer that the rule is not confirmed"
            )
        if self._confirm_used:
            return _refuse(
                "the unseen years were already used once for this question: one confirmation only"
            )
        k = rules.key(canon)
        test = self._tests.get(k)
        if test is None:
            return _refuse(
                "this rule was not tested for this question: test_rule first, and confirm the "
                "rule exactly as tested"
            )
        if test.get("rejected_by_lab"):
            return _refuse(
                f"the lab already rejected this rule ({test['why']}): nothing to confirm"
            )
        if not test.get("positive_in_all_periods"):
            return _refuse("this rule was not positive in all three periods: nothing to confirm")
        self.say("look", f"Confirming on the unseen years 2021 to 2023: {test['what']}")
        strat, opts = rules.compile_rule(canon)
        df = rules.prepare(self.unseen, canon)
        res = self.lab._run(df, strat, opts)
        if self._request_id != rid:
            return _refuse(_CLOSED)
        self._confirm_used = True  # spent, whatever the result: the years have been looked at
        rs = [float(x) for x in res.get("rs") or []]
        days = [int(x) for x in res.get("days") or []]
        by: dict[int, list[float]] = {}
        for r, d in zip(rs, days, strict=False):
            by.setdefault(datetime.fromtimestamp(d * 86400, UTC).year, []).append(r)
        n, mean_r, net = int(res.get("n") or 0), float(res.get("mean_r") or 0.0), res.get("net")
        net = float(net or 0.0)
        lower = lab_mod.day_bootstrap_lower(rs, days) if rs and len(rs) == len(days) else 0.0
        lower = round(float(lower), 4)
        try:
            before = int(self.c.execute("SELECT COUNT(*) FROM unseen_uses").fetchone()[0])
        except sqlite3.Error:
            before = 0
        out = {
            "status": "run",
            "n": n,
            "mean_r": mean_r,
            "net_usd": net,
            "win_rate": float(res.get("win") or 0.0),
            "by_year": [[y, len(v), round(sum(v) / len(v), 4)] for y, v in sorted(by.items())],
            "by_day_lower_r": lower,
            "unseen_uses_before": before,
            "holds": n >= UNSEEN_MIN_TRADES and mean_r > 0 and net > 0 and lower > 0,
        }
        if not out["holds"]:
            if n < UNSEEN_MIN_TRADES:
                out["why"] = f"only {n} trades on the unseen years; needs {UNSEEN_MIN_TRADES}"
            elif mean_r <= 0 or net <= 0:
                out["why"] = "it lost on the years it had never seen"
            else:
                out["why"] = (
                    f"resampling whole trading days, the average per trade can be {lower:+.2f} R "
                    "or worse: not reliably above zero"
                )
        self._confirmed[k] = out
        try:
            self.c.execute(
                "INSERT INTO unseen_uses(at_ms, request_id, rule_key, result_json) VALUES (?,?,?,?)",
                (self.clock_ms(), self._request_id, k, json.dumps(out)),
            )
        except sqlite3.Error:
            log.exception("could not count a use of the unseen years")
        self.say(
            "look",
            f"Unseen years: {n:,} trades, {mean_r:+.2f} R per trade, "
            f"{'it holds' if out['holds'] else 'it does not hold'}",
        )
        return out

    def say(self, kind: str, text: str) -> None:
        """One line for the Trading floor page. A failed write here must never cost a run."""
        try:
            self.c.execute(
                "INSERT INTO agent_activity(at_ms, agent, run_id, kind, text, value) "
                "VALUES (?,?,?,?,?,?)",
                (self.clock_ms(), AGENT, None, kind, _one_line(text, 500), None),
            )
        except Exception:  # noqa: BLE001
            log.exception("floor log write failed")
