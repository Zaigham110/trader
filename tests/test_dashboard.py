"""Read-only dashboard (D-056): read model, loopback server, and import isolation."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from goldtrader.dashboard import data
from goldtrader.dashboard.server import (
    DashboardServer,
    _host_ok,
    connect_inbox,
    connect_readonly,
)
from goldtrader.db import connect, migrate
from tests.test_gateway_api import _state

NOW = 1_794_886_000_000
SRC = Path(__file__).resolve().parents[1] / "src"


class Gateway:
    def __init__(self, up: bool = True) -> None:
        self.up = up

    def state(self):
        if not self.up:
            raise OSError("refused")
        return _state()


def _db(tmp_path: Path) -> Path:
    path = tmp_path / "d.sqlite"
    c = connect(path)
    migrate(c)
    c.execute("INSERT INTO heartbeats VALUES ('gateway', ?, 'ok', '{}')", (NOW - 2_000,))
    c.execute("INSERT INTO heartbeats VALUES ('brain', ?, 'ok', '{}')", (NOW - 120_000,))
    for i in range(12):  # 12 one-minute bars starting on a 5-minute boundary
        t = 1_794_885_000 + 60 * i
        c.execute(
            "INSERT INTO bars VALUES ('XAUUSDm', 60, ?, ?, ?, ?, ?, ?, ?, ?, ?, 5, 'live')",
            (t, 4000 + i, 4002 + i, 3999 + i, 4001 + i, 4000.2 + i, 4002.2 + i, 3999.2, 4001.2 + i),
        )
    out = {"action": "wait", "side": None, "confidence": 0.8, "thesis": "Signal is flat."}
    c.execute(
        "INSERT INTO agent_runs (run_id, agent, started_ms, finished_ms, status, output_json) "
        "VALUES ('r1', 'strategy', ?, ?, 'ok', ?)",
        (NOW - 9_000, NOW - 6_000, json.dumps(out)),
    )
    c.execute(
        "INSERT INTO agent_runs (run_id, agent, started_ms, status) "
        "VALUES ('r2', 'risk_advisor', ?, 'ok')",
        (NOW - 1_000,),
    )
    c.execute(
        "INSERT INTO llm_calls (created_ms, agent, run_id, model_id, prompt_hash, schema_version, "
        "cost_usd, status) VALUES (?, 'strategy', 'r1', 'claude-sonnet-5-5', 'h', 1, 0.01, 'ok')",
        (NOW - 7_000,),
    )
    c.execute(
        "INSERT INTO breaker_state VALUES ('strategy', 'open', 3, ?, ?, ?)", (NOW, NOW + 1, NOW)
    )
    steps = [{"step": "gate", "ok": False, "reason": "wait", "at_ms": NOW}]
    c.execute(
        "INSERT INTO brain_cycles VALUES ('c1', ?, ?, 'wait', NULL, 'wait', 70, ?)",
        (NOW - 9_000, NOW - 5_000, json.dumps(steps)),
    )
    c.execute(
        "INSERT INTO trades (trade_id, side, volume, entry_ms, exit_ms, entry_price, exit_price, "
        "gross_pnl, spread_cost, slippage_cost, commission, swap, net_pnl, r_multiple, exit_reason) "
        "VALUES ('t1', 'long', 0.01, ?, ?, 4000, 4010, 10, 0.2, 0, 0, 0, 9.8, 1.4, 'target')",
        (NOW - 600_000, NOW - 300_000),
    )
    c.execute(
        "INSERT INTO account_snapshots (read_ms, login, equity) VALUES (?, 1, 5000), (?, 1, 5009.8)",
        (NOW - 900_000, NOW - 100_000),
    )
    c.execute(
        "INSERT INTO chat_messages (created_ms, chat_id, role, text) VALUES (?, 1, 'owner', ?)",
        (NOW - 1_000, "a private question"),
    )
    c.commit()
    c.close()
    return path


def test_snapshot_shape_and_agent_cards(tmp_path):
    conn = connect_readonly(_db(tmp_path))
    snap = data.snapshot(conn, Gateway(), NOW)
    json.dumps(snap)  # everything is JSON-ready
    assert snap["gateway_reachable"] and snap["gateway"]["session"] == "OPEN"
    assert "owner_hash" not in snap["gateway"]
    procs = {p["process"]: p for p in snap["processes"]}
    assert not procs["gateway"]["stale"] and procs["brain"]["stale"]
    cards = {a["key"]: a for a in snap["agents"]}
    expected = {k for k, _, _ in data.LLM_AGENTS + data.CODE_AGENTS} | {data.LAB_AGENT[0]}
    assert set(cards) == expected
    assert cards["lab_research"]["last"] is None and cards["lab_research"]["page"] == "lab"
    s = cards["strategy"]
    assert s["last"]["summary"].startswith("WAIT (confidence 0.8): Signal is flat")
    assert s["breaker"] == "open" and s["model"] == "claude-sonnet-5-5" and s["calls_today"] == 1
    assert cards["risk_advisor"]["running"] and not s["running"]
    assert cards["research"]["last"] is None
    assert cards["health"]["last"]["status"] == "down"  # the brain heartbeat is stale
    assert snap["cycles"][0]["steps"][0]["step"] == "gate"
    assert snap["trades"]["all"] == {"n": 1, "net_pnl": 9.8, "hit_rate": 1.0}
    assert snap["equity"] == [[NOW - 900_000, 5000], [NOW - 100_000, 5009.8]]
    assert snap["chat"]["messages_today"] == 1
    assert "a private question" not in json.dumps(snap)  # chat text never leaves the table
    assert {f["kind"] for f in snap["feed"]} >= {"agent", "cycle", "trade"}
    assert snap["feed"] == sorted(snap["feed"], key=lambda f: f["at_ms"], reverse=True)


def test_snapshot_without_gateway_falls_back_to_the_database(tmp_path):
    conn = connect_readonly(_db(tmp_path))
    for gw in (None, Gateway(up=False)):
        snap = data.snapshot(conn, gw, NOW)
        assert snap["gateway"] is None and not snap["gateway_reachable"]
        assert snap["positions"] == []


def test_bars_are_aggregated_from_one_minute_bars(tmp_path):
    conn = connect_readonly(_db(tmp_path))
    one = data.bars(conn, "XAUUSDm", 1, 240)["candles"]
    assert len(one) == 12 and one[0] == [1_794_885_000, 4000, 4002, 3999, 4001]
    five = data.bars(conn, "XAUUSDm", 5, 240)
    assert [c[0] for c in five["candles"]] == [1_794_885_000, 1_794_885_300, 1_794_885_600]
    assert five["candles"][0] == [1_794_885_000, 4000, 4006, 3999, 4005]  # o first, h max, c last
    assert data.bars(conn, "XAUUSDm", 7, 240)["minutes"] == 1  # unknown timeframe → 1 minute
    assert data.bars(conn, "OTHER", 1, 240)["candles"] == []


def _get(port: int, path: str, host: str | None = None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}")
    if host:
        req.add_header("Host", host)
    with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
        return r.status, r.headers, r.read()


def test_server_serves_page_and_api_and_is_read_only(tmp_path):
    path = _db(tmp_path)
    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: NOW)
    srv.start()
    try:
        code, headers, body = _get(srv.port, "/")
        assert code == 200 and b"<title>Goldtrader</title>" in body
        assert "default-src 'none'" in headers["Content-Security-Policy"]
        assert b"http://" not in body and b"https://" not in body  # nothing loaded from outside
        csp = headers["Content-Security-Policy"]
        assert "script-src 'self';" in csp  # no inline script may run
        assert b"<script>" not in body and b"onclick=" not in body
        # our own files, by exact name only (D-083); none of them points outside this PC
        for asset, ctype in (
            ("/app.css", "text/css"),
            ("/app.js", "javascript"),
            ("/legacy.js", "javascript"),
            ("/tools.js", "javascript"),
        ):
            code, h, raw = _get(srv.port, asset)
            assert code == 200 and ctype in h["Content-Type"] and len(raw) > 500
            assert b"http://" not in raw and b"https://" not in raw
        for bad_asset in ("/server.py", "/vendor/../index.html", "/app.css/", "/static/app.css"):
            with pytest.raises(urllib.error.HTTPError) as e:
                _get(srv.port, bad_asset)
            assert e.value.code == 404
        snap = json.loads(_get(srv.port, "/api/snapshot")[2])
        assert snap["now_ms"] == NOW and snap["symbol"] == "XAUUSDm"
        bars = json.loads(_get(srv.port, "/api/bars?minutes=5&limit=abc")[2])
        assert bars["minutes"] == 5 and len(bars["candles"]) == 3
        for bad_path, want in (("/api/nope", 404), ("/../state/gateway.token", 404)):
            with pytest.raises(urllib.error.HTTPError) as e:
                _get(srv.port, bad_path)
            assert e.value.code == want
        with pytest.raises(urllib.error.HTTPError) as e:  # another site resolving to this PC
            _get(srv.port, "/api/snapshot", host="evil.example")
        assert e.value.code == 403
        for method in ("POST", "PUT", "DELETE", "PATCH"):
            req = urllib.request.Request(
                f"http://127.0.0.1:{srv.port}/api/snapshot", data=b"{}", method=method
            )
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=5)  # noqa: S310
            assert e.value.code == 405
    finally:
        srv.stop()
    # the connection the server uses cannot write
    conn = connect_readonly(path)
    with pytest.raises(Exception, match="readonly"):
        conn.execute("DELETE FROM trades")


def test_server_refuses_non_loopback_and_checks_host_header(tmp_path):
    with pytest.raises(ValueError):
        DashboardServer(tmp_path / "x.sqlite", host="0.0.0.0", port=0)
    assert _host_ok("127.0.0.1:8760") and _host_ok("localhost") and _host_ok("[::1]:8760")
    assert not _host_ok(None) and not _host_ok("192.168.1.5:8760") and not _host_ok("evil.example")


def test_dashboard_cannot_reach_mt5_or_execution():
    code = (
        "import json, sys\n"
        "import goldtrader.dashboard.server\n"
        "print(json.dumps(sorted(m for m in sys.modules if m.startswith('goldtrader'))))\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=str(SRC)
    )
    loaded = json.loads(out.stdout.strip().splitlines()[-1])
    forbidden = ("goldtrader.mt5", "goldtrader.execution", "goldtrader.gateway", "goldtrader.risk")
    assert not [m for m in loaded if m.startswith(forbidden)]
    assert "goldtrader.secrets" not in loaded and "goldtrader.llm" not in loaded


# --- live view and chat (D-057) -------------------------------------------------------------------
def test_live_shows_running_agent_cycle_steps_and_countdown(tmp_path):
    path = _db(tmp_path)
    c = connect(path)
    c.execute(
        "INSERT INTO brain_cycles VALUES ('c2', ?, NULL, 'running', NULL, NULL, NULL, ?)",
        (NOW - 9_000 + 300_000, json.dumps([{"step": "gateway_state", "available": True}])),
    )
    c.close()
    live = data.live(connect_readonly(path), Gateway(), NOW + 300_000)
    json.dumps(live)
    assert live["tick"]["session"] == "OPEN" and live["cycle_every_s"] == 300
    assert live["cycle"]["cycle_id"] == "c2" and live["cycle"]["running"]
    assert live["cycle"]["steps"][0]["step"] == "gateway_state"
    earlier = data.live(connect_readonly(path), None, NOW)
    runs = {r["run_id"]: r for r in earlier["runs"]}
    assert earlier["tick"] is None
    assert runs["r2"]["running"] and runs["r2"]["summary"] == ""
    assert not runs["r1"]["running"] and runs["r1"]["summary"].startswith("WAIT")


def _post(port: int, body: bytes, **headers: str):
    h = {"Content-Type": "application/json", "X-Dashboard": "1"} | headers
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/chat", data=body, method="POST", headers=h
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_chat_question_is_queued_and_only_the_dashboard_conversation_is_shown(tmp_path):
    path = _db(tmp_path)
    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: NOW)
    srv.start()
    try:
        ok = json.dumps({"text": "  why no trade?  "}).encode()
        assert _post(srv.port, ok, **{"X-Dashboard": "0"})[0] == 403  # a plain form cannot set it
        assert _post(srv.port, ok, Origin="http://evil.example")[0] == 403
        assert _post(srv.port, ok, Host="evil.example")[0] == 403
        assert _post(srv.port, b"not json")[0] == 400
        assert _post(srv.port, json.dumps({"text": "   "}).encode())[0] == 400
        assert _post(srv.port, json.dumps({"text": "x" * 2001}).encode())[0] == 400
        code, out = _post(srv.port, ok, Origin=f"http://127.0.0.1:{srv.port}")
        assert code == 200 and out["id"] == 1
        chat = json.loads(_get(srv.port, "/api/chat")[2])
        assert chat["ready"] and chat["messages"] == [] and not chat["thinking"]
        assert [w["text"] for w in chat["waiting"]] == ["why no trade?"]
        assert "a private question" not in json.dumps(chat)  # Telegram chat stays out
        assert _post(srv.port, ok)[0] == 200 and _post(srv.port, ok)[0] == 200
        assert _post(srv.port, ok) == (429, {"error": "too_many_waiting"})
        # the brain picks the first one up, then answers it
        c = connect(path)
        c.execute(
            "INSERT INTO chat_messages (created_ms, chat_id, role, text, update_id) "
            "VALUES (?, 0, 'owner', 'why no trade?', 1)",
            (NOW,),
        )
        chat = json.loads(_get(srv.port, "/api/chat")[2])
        assert chat["thinking"] and len(chat["waiting"]) == 2 and len(chat["messages"]) == 1
        c.execute(
            "INSERT INTO chat_messages (created_ms, chat_id, role, text) "
            "VALUES (?, 0, 'assistant', 'Signal is flat.')",
            (NOW,),
        )
        c.execute("INSERT INTO notify_cursors VALUES ('dashboard_chat_offset', 2, ?)", (NOW,))
        c.close()
        last = chat["messages"][-1]["id"]
        chat = json.loads(_get(srv.port, f"/api/chat?after={last}")[2])
        assert [m["text"] for m in chat["messages"]] == ["Signal is flat."]
        assert not chat["thinking"] and len(chat["waiting"]) == 2
    finally:
        srv.stop()


def _post_to(port: int, path: str, body: dict, **headers: str):
    h = {"Content-Type": "application/json", "X-Dashboard": "1"} | headers
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(body).encode(), method="POST", headers=h
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_time_machine_starts_one_whitelisted_process_and_serves_stored_runs(tmp_path):
    path = _db(tmp_path)
    c = connect(path)
    result = {"metrics": {"n_trades": 3, "net_pnl": -4.5, "net_return_pct": -0.09}, "trades": []}
    c.execute(
        "INSERT INTO timemachine_runs (created_ms, finished_ms, status, params_json, result_json) "
        "VALUES (?, ?, 'done', ?, ?)",
        (NOW - 5_000, NOW - 1_000, json.dumps({"days": 7}), json.dumps(result)),
    )
    c.execute(
        "INSERT INTO timemachine_runs (created_ms, status, params_json) VALUES (?, 'running', '{}')",
        (NOW - 3_600_000,),
    )
    c.close()

    class Proc:
        def __init__(self):
            self.done = False

        def poll(self):
            return 0 if self.done else None

    spawned: list[tuple[list[str], Proc]] = []

    def spawn(cmd):
        spawned.append((cmd, Proc()))
        return spawned[-1][1]

    srv = DashboardServer(
        path,
        Gateway(),
        port=0,
        clock_ms=lambda: NOW,
        config_path="config/demo.yaml",
        strategies=("trend_atr_v1",),
        spawn=spawn,
    )
    srv.start()
    try:
        listing = json.loads(_get(srv.port, "/api/timemachine")[2])
        assert listing["available"] and not listing["busy"]
        assert listing["strategies"] == ["trend_atr_v1"]
        runs = {r["id"]: r for r in listing["runs"]}
        assert runs[1]["n_trades"] == 3 and runs[1]["net_pnl"] == -4.5
        assert runs[2]["status"] == "error"  # "running" for an hour: its process is gone
        one = json.loads(_get(srv.port, "/api/timemachine?id=1")[2])
        assert one["result"]["metrics"]["n_trades"] == 3 and one["params"] == {"days": 7}
        with pytest.raises(urllib.error.HTTPError) as e:
            _get(srv.port, "/api/timemachine?id=99")
        assert e.value.code == 404

        good = {"days": 30, "timing": "live_5min", "spread_mult": 1.5, "strategy_id": None}
        url = "/api/timemachine"
        for bad in (
            good | {"days": 31},
            good | {"days": True},
            good | {"timing": "every_bar; rm -rf"},
            good | {"spread_mult": 9},
            good | {"strategy_id": "other"},
            good | {"strategy_id": "--db"},
        ):
            assert _post_to(srv.port, url, bad) == (400, {"error": "bad_parameters"})
        assert _post_to(srv.port, url, good, Origin="http://evil.example")[0] == 403
        assert _post_to(srv.port, url, good, **{"X-Dashboard": "0"})[0] == 403
        assert spawned == []
        assert _post_to(srv.port, url, good | {"strategy_id": "trend_atr_v1"})[0] == 202
        cmd = spawned[0][0]
        assert cmd[3] == "timemachine" and cmd[cmd.index("--days") + 1] == "30"
        assert cmd[cmd.index("--timing") + 1] == "live_5min"
        assert cmd[cmd.index("--strategy-id") + 1] == "trend_atr_v1"
        assert _post_to(srv.port, url, good) == (429, {"error": "already_running"})
        assert json.loads(_get(srv.port, "/api/timemachine")[2])["busy"]
        spawned[0][1].done = True
        assert _post_to(srv.port, url, good)[0] == 202 and len(spawned) == 2
    finally:
        srv.stop()
    plain = DashboardServer(path, Gateway(), port=0)
    assert plain.timemachine_start({"days": 7})[0] == 503  # no config: nothing to run


def test_inbox_connection_can_do_nothing_but_queue_a_question(tmp_path):
    path = _db(tmp_path)
    conn = connect_inbox(path)
    conn.execute("INSERT INTO dashboard_chat_inbox(created_ms, text) VALUES (1, 'q')")
    for sql in (
        "DELETE FROM trades",
        "UPDATE account_snapshots SET equity = 1",
        "INSERT INTO chat_messages (created_ms, chat_id, role, text) VALUES (1, 0, 'owner', 'x')",
        "SELECT * FROM chat_messages",
        "DELETE FROM dashboard_chat_inbox",
        "DROP TABLE dashboard_chat_inbox",
        "PRAGMA journal_mode=DELETE",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql)
    conn.close()
    assert connect(path).execute("SELECT COUNT(*) FROM trades").fetchone()[0] == 1


def _trade_story(path: Path) -> None:
    """A second trade with everything the detail view joins: the code-only proposal, the agent's
    own answer, the cycle, the position, the entry order and one trailing stop move."""
    c = connect(path)
    t0 = (1_794_885_000 + 60 * 2) * 1000  # on the third stored bar
    c.execute(
        "INSERT INTO proposals(proposal_id, created_ms, bot, action, side, thesis, raw_json, "
        "gate_status, gate_reason) VALUES ('co', ?, 'code_only', 'enter', 'long', 'rule signal', "
        "'{}', 'sent', 'executed')",
        (t0,),
    )
    c.execute(
        "INSERT INTO proposals(proposal_id, created_ms, bot, action, confidence, thesis, "
        "invalidation, raw_json, gate_status, gate_reason) VALUES ('st', ?, 'strategy', 'wait', "
        "0.4, 'weak evidence', 'a breakout', '{}', 'wait', 'wait')",
        (t0,),
    )
    steps = [{"step": "code_only", "ok": True, "reason": "enter", "at_ms": t0}]
    c.execute(
        "INSERT INTO brain_cycles VALUES ('c2', ?, ?, 'sent', 'st', 'code_only', 70, ?)",
        (t0, t0 + 4_000, json.dumps(steps)),
    )
    c.execute(
        "INSERT INTO positions(position_id, symbol, side, volume, price_open, sl, tp, opened_ms, "
        "status, intent_id, initial_stop, risk_pct, risk_usd, source) VALUES (77, 'XAUUSDm', "
        "'long', 0.01, 4002.2, 4004.0, 4030.0, ?, 'closed', 'i77', 3992.2, 0.2, 10.0, 'engine')",
        (t0,),
    )
    for kind, sent, iid, req, asked, got, slip in (
        ("entry", t0, "i77", {"sl": 3992.2}, 4002.0, 4002.2, 200.0),
        ("sltp", t0 + 240_000, "trail:77:1", {"sl": 4004.0}, None, None, None),
    ):
        c.execute(
            "INSERT INTO order_attempts(sent_ms, kind, stage, attempt, intent_id, position_id, "
            "request_json, result_json, retcode, requested_price, filled_price, slippage_points, "
            "volume) VALUES (?, ?, 'send', 1, ?, 77, ?, '{}', 10009, ?, ?, ?, 0.01)",
            (sent, kind, iid, json.dumps(req), asked, got, slip),
        )
    c.execute(
        "INSERT INTO trades (trade_id, position_id, proposal_id, side, volume, entry_ms, exit_ms, "
        "entry_price, exit_price, gross_pnl, spread_cost, slippage_cost, commission, swap, net_pnl, "
        "r_multiple, exit_reason) VALUES ('t2', 77, 'co', 'long', 0.01, ?, ?, 4002.2, 3997.2, -5, "
        "0.2, 0.1, 0, 0, -5.0, -0.5, 'trail')",
        (t0, t0 + 480_000),
    )
    c.commit()
    c.close()


def test_trades_page_statistics_and_trade_detail(tmp_path):
    path = _db(tmp_path)
    _trade_story(path)
    conn = connect_readonly(path)
    page = data.trades_page(conn, NOW, "all")
    json.dumps(page)
    s = page["stats"]
    assert [t["trade_id"] for t in page["trades"]] == ["t1", "t2"]  # newest first
    assert (s["n"], s["wins"], s["losses"], s["hit_rate"]) == (2, 1, 1, 0.5)
    assert s["net"] == 4.8 and s["profit_factor"] == 1.96 and s["expectancy_r"] == 0.45
    assert s["max_drawdown_usd"] == 5.0 and s["curve"][-1][1] == 4.8  # the loss came first
    assert s["costs"] == {
        "spread": 0.4,
        "slippage": 0.1,
        "commission": 0.0,
        "swap": 0.0,
        "total": 0.5,
    }
    assert s["by"]["exit_reason"]["trail"] == {"n": 1, "wins": 0, "net": -5.0, "sum_r": -0.5}
    assert s["by"]["ai"]["wait"]["n"] == 1 and s["by"]["ai"]["unavailable"]["n"] == 1
    assert dict(s["r_hist"])["-0.5 to 0"] == 1 and dict(s["r_hist"])["1 to 2"] == 1
    assert data.trades_page(conn, NOW, "nonsense")["period"] == "all"
    assert data.trades_page(conn, NOW + 40 * 86_400_000, "month")["stats"]["n"] == 0

    d = data.trade_detail(conn, "XAUUSDm", "t2")
    json.dumps(d)
    assert d["ai"] == "wait" and d["opened_by"]["bot"] == "code_only"
    assert d["agent"]["thesis"] == "weak evidence" and d["cycle"]["steps"][0]["step"] == "code_only"
    assert [o["kind"] for o in d["orders"]] == ["entry", "sltp"] and d["orders"][1]["trail"]
    assert [s_[1] for s_ in d["stops"]] == [3992.2, 4004.0]  # the original stop, then the trail
    assert d["candle_minutes"] == 1 and len(d["candles"]) == 12
    x = d["excursion"]
    assert x["stop_distance"] == 10.0 and x["mfe"] > 0 and x["mfe_r"] == round(x["mfe"] / 10, 2)
    assert data.trade_detail(conn, "XAUUSDm", "nope") is None

    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: NOW)
    srv.start()
    try:
        assert json.loads(_get(srv.port, "/api/trades?period=week")[2])["period"] == "week"
        assert json.loads(_get(srv.port, "/api/trade?id=t2")[2])["trade"]["net_pnl"] == -5.0
        with pytest.raises(urllib.error.HTTPError) as e:
            _get(srv.port, "/api/trade?id=missing")
        assert e.value.code == 404
        code, h, raw = _get(srv.port, "/vendor/lightweight-charts.js")
        assert code == 200 and b"LightweightCharts" in raw and "javascript" in h["Content-Type"]
        assert _get(srv.port, "/pages.js")[0] == 200
        info = json.loads(_get(srv.port, "/api/strategies")[2])
        assert (
            "trend_atr" in info["docs"] and info["configured"] == [] and info["instance"] == "demo"
        )
        assert info["results"]["unknown"]["n"] == 2 and "trailing" in info["common"]
        meta = json.loads(_get(srv.port, "/api/meta")[2])
        assert meta == {"instance": "demo", "symbol": "XAUUSDm", "commands": False}
    finally:
        srv.stop()


def test_risk_and_health_pages(tmp_path):
    path = _db(tmp_path)
    c = connect(path)
    c.execute(
        "INSERT INTO intents(intent_id, created_ms, kind, payload_json, status, risk_code) "
        "VALUES ('i1', ?, 'enter', '{}', 'rejected', 'cooldown')",
        (NOW - 1000,),
    )
    for pid, reason in (
        ("g1", "confidence_0.50"),
        ("g2", "confidence_0.55"),
        ("g3", "max_positions"),
    ):
        c.execute(
            "INSERT INTO proposals(proposal_id, created_ms, bot, action, raw_json, gate_status, "
            "gate_reason) VALUES (?, ?, 'strategy', 'enter', '{}', 'gated', ?)",
            (pid, NOW - 1000, reason),
        )
    c.execute(
        "INSERT INTO stored_reports VALUES ('golive', ?, ?)",
        (NOW, json.dumps({"checks": [{"name": "days", "ok": False, "detail": "6 of 28"}]})),
    )
    c.execute(
        "INSERT INTO alerts(created_ms, severity, kind, message) VALUES (?, 'critical', "
        "'gateway_stale', 'down'), (?, 'info', 'channel_signal', 'BUY gold')",
        (NOW, NOW),
    )
    c.commit()
    c.close()
    conn = connect_readonly(path)
    limits = {
        "daily_loss_pct": 2.0, "weekly_loss_pct": 4.0, "max_drawdown_pct": 10.0, "max_positions": 1,
        "max_spread_pips": 60.0, "consecutive_loss_pause": 3, "cooldown_min": 60,
        "risk_per_trade_pct": 0.5,
    }  # fmt: skip
    state = {
        "equity": 4950.0, "day_pnl": -50.0, "week_pnl": 10.0, "start_equity_day": 5000.0,
        "start_equity_week": 4940.0, "equity_peak": 5500.0, "open_positions": 1,
        "spread_pips": 24.0, "consecutive_losses": 2, "cooldown_until_ms": NOW + 60_000,
        "kill_switch": False, "paused": False, "entries_allowed": True, "session": "OPEN",
    }  # fmt: skip
    r = data.risk_page(conn, NOW, state, limits)
    json.dumps(r)
    m = {x["key"]: x for x in r["meters"]}
    assert m["day"]["used"] == 50.0 and m["day"]["limit"] == 100.0 and m["day"]["pct"] == 0.5
    assert (
        m["week"]["used"] == 0.0 and m["drawdown"]["used"] == 10.0 and m["drawdown"]["pct"] == 1.0
    )
    assert m["positions"]["pct"] == 1.0 and m["spread"]["pct"] == 0.4 and m["losses"]["used"] == 2
    assert r["cooldown_until_ms"] == NOW + 60_000 and r["reachable"]
    assert dict(r["refused"]) == {"confidence": 2, "cooldown": 1, "max_positions": 1}
    down = data.risk_page(conn, NOW, None, limits)
    assert not down["reachable"] and down["meters"][0]["used"] is None
    assert data.risk_page(conn, NOW, state, {})["meters"] == []

    h = data.health_page(conn, NOW)
    json.dumps(h)
    assert h["golive"]["checks"][0]["name"] == "days"
    assert [a["kind"] for a in h["alerts"]] == ["gateway_stale"]  # channel signals are not alerts
    assert h["ai_cost"][0]["calls"] == 1 and h["ai_cost"][0]["agents"][0]["agent"] == "strategy"
    assert {p["process"] for p in h["processes"]} == {"gateway", "brain"}

    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: NOW, risk=limits)
    srv.start()
    try:
        assert len(json.loads(_get(srv.port, "/api/risk")[2])["meters"]) == 7
        assert "processes" in json.loads(_get(srv.port, "/api/health")[2])
    finally:
        srv.stop()


def test_glossary_route_and_plain_data(tmp_path):
    from goldtrader import glossary

    assert all(v.strip() and "http" not in v for v in glossary.TERMS.values())
    srv = DashboardServer(_db(tmp_path), Gateway(), port=0, clock_ms=lambda: NOW)
    srv.start()
    try:
        g = json.loads(_get(srv.port, "/api/glossary")[2])
        assert "R" in g["terms"] and "Trailing stop" in g["terms"] and len(g["walkthrough"]) == 7
    finally:
        srv.stop()


def _cmd(port: int, path: str, body: dict, headers: dict | None = None):
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json", "X-Dashboard": "1", **(headers or {})},
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as r:  # noqa: S310
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_owner_commands_need_a_fresh_token_and_only_queue_a_row(tmp_path):
    path = _db(tmp_path)
    c = connect(path)
    c.execute(
        "INSERT INTO positions(position_id, symbol, side, volume, price_open, sl, tp, opened_ms, "
        "status) VALUES (77, 'XAUUSDm', 'long', 0.01, 4000.2, 3990.0, 4030.0, ?, 'open')",
        (NOW,),
    )
    c.commit()
    c.close()
    clock = {"ms": NOW}
    off = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: clock["ms"])
    off.start()
    try:  # off unless the CLI turns them on
        assert _cmd(off.port, "/api/command", {"step": "prepare", "kind": "pause"})[0] == 503
    finally:
        off.stop()
    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: clock["ms"], commands=True)
    srv.start()
    try:
        p, pause = srv.port, {"step": "prepare", "kind": "pause"}
        # the same request checks as the chat: custom header, own origin
        assert _cmd(p, "/api/command", pause, {"X-Dashboard": "0"})[0] == 403
        assert _cmd(p, "/api/command", pause, {"Origin": "http://evil.example"})[0] == 403
        # nothing that opens a trade or changes a limit can even be asked for
        for bad in ("enter", "buy", "set_limit", "", None):
            got = _cmd(p, "/api/command", {"step": "prepare", "kind": bad})
            assert got == (400, {"error": "bad_command"})
        assert _cmd(p, "/api/command", {"step": "prepare", "kind": "close"})[0] == 400
        missing = {"step": "prepare", "kind": "close", "position_id": 5}
        assert _cmd(p, "/api/command", missing)[0] == 404
        bad_token = _cmd(p, "/api/command", {"step": "confirm", "token": "nope"})
        assert bad_token == (403, {"error": "bad_token"})

        close = {"step": "prepare", "kind": "close", "position_id": 77}
        code, prep = _cmd(p, "/api/command", close)
        assert code == 200 and prep["position"]["price_open"] == 4000.2
        assert prep["instance"] == "demo"
        confirm = {"step": "confirm", "token": prep["token"]}
        code, done = _cmd(p, "/api/command", confirm)
        assert code == 200 and done["id"] == 1
        assert _cmd(p, "/api/command", confirm)[0] == 403  # a token works once

        _, kill = _cmd(p, "/api/command", {"step": "prepare", "kind": "kill"})
        untyped = _cmd(p, "/api/command", {"step": "confirm", "token": kill["token"]})
        assert untyped == (400, {"error": "type_KILL"})
        _, kill = _cmd(p, "/api/command", {"step": "prepare", "kind": "kill"})
        typed = {"step": "confirm", "token": kill["token"], "typed": "KILL"}
        assert _cmd(p, "/api/command", typed)[0] == 200

        _, late = _cmd(p, "/api/command", pause)
        clock["ms"] += 31_000
        expired = _cmd(p, "/api/command", {"step": "confirm", "token": late["token"]})
        assert expired[0] == 403
        _, third = _cmd(p, "/api/command", pause)
        full = _cmd(p, "/api/command", {"step": "confirm", "token": third["token"]})
        assert full[0] == 429  # two are already waiting for the brain
        rows_ = json.loads(_get(p, "/api/commands")[2])
        assert [(r["kind"], r["position_id"], r["status"]) for r in rows_] == [
            ("kill", None, "queued"),
            ("close", 77, "queued"),
        ]
        assert json.loads(_get(p, "/api/meta")[2])["commands"] is True
    finally:
        srv.stop()
    # the connection used for the write can insert that one row and nothing else
    conn = connect_inbox(path, "dashboard_commands")
    conn.execute("INSERT INTO dashboard_commands(created_ms, kind) VALUES (1, 'pause')")
    for sql in (
        "UPDATE dashboard_commands SET status='done'",
        "DELETE FROM dashboard_commands",
        "INSERT INTO dashboard_chat_inbox(created_ms, text) VALUES (1, 'x')",
        "UPDATE positions SET sl=0",
        "SELECT * FROM trades",
    ):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql)


def test_the_trading_floor_page_and_its_live_data(tmp_path):
    """D-099: a page of its own that shows the team at work; everything on it is read-only."""
    path = _db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO agent_runs(run_id, agent, started_ms, finished_ms, status, output_json) "
        "VALUES ('h1', 'head_trader', ?, ?, 'ok', '{}')",
        (NOW - 60_000, NOW - 50_000),
    )
    conn.execute(
        "INSERT INTO proposals(proposal_id, created_ms, bot, bundle_id, action, confidence, thesis, "
        "invalidation, agrees_with_signal, inputs_hash, raw_json, gate_status, gate_reason) VALUES "
        "('h1', ?, 'head_trader', 'head_trader', 'wait', 0.5, 'Nothing worth the spread right now.', "
        "'A clean break of the range.', 1, 'x', '{}', 'gated', 'wait')",
        (NOW - 50_000,),
    )
    for kind, text, value in (
        ("wake", "Woken: start of your shift", None),
        ("look", "Reading the market on five timeframes", None),
        ("sleep", "Next look in 30 minutes", NOW + 29 * 60_000),
    ):
        conn.execute(
            "INSERT INTO agent_activity(at_ms, agent, kind, text, value) VALUES (?,?,?,?,?)",
            (NOW - 55_000, "head_trader", kind, text, value),
        )
    conn.execute(
        "INSERT INTO agent_alarms(agent, created_ms, kind, value, reason) VALUES "
        "('head_trader', ?, 'price_above', 4010.0, 'near the stop')",
        (NOW,),
    )
    conn.execute(
        "INSERT INTO agent_notes(agent, created_ms, kind, text) VALUES "
        "('head_trader', ?, 'plan', 'Wait for the range to break.')",
        (NOW,),
    )
    conn.commit()
    conn.close()
    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: NOW)
    srv.start()
    try:
        for asset, ctype, mark in (
            ("/floor", "text/html", b"<title>Trading floor</title>"),
            ("/floor.css", "text/css", b".floor"),
            ("/floor.js", "javascript", b"/api/floor"),
        ):
            code, h, raw = _get(srv.port, asset)
            assert code == 200 and ctype in h["Content-Type"] and mark in raw
            assert b"http://" not in raw and b"https://" not in raw  # nothing from outside
            assert b"<script>" not in raw and b"onclick=" not in raw and b"innerHTML" not in raw
        code, _h, raw = _get(srv.port, "/api/floor")
        d = json.loads(raw)
        assert code == 200 and d["now_ms"] == NOW and d["tick"]["bid"] is not None
        head = d["head"]
        assert head["on"] and not head["working"] and head["next_wake_ms"] == NOW + 29 * 60_000
        assert head["decision"]["action"] == "wait" and head["record"]["trades"] == 0
        assert [a["value"] for a in head["alarms"]] == [4010.0]
        assert [n["kind"] for n in head["notes"]] == ["plan"]
        assert [a["kind"] for a in d["activity"]] == ["wake", "look", "sleep"]
        assert {x["key"] for x in d["desks"]} >= {"research", "review", "chat", "researcher"}
        assert d["next_hires"] == []  # everyone planned has been hired
        assert d["skills"] == [] and d["research"] == []
        assert [x["key"] for x in d["stood_down"]] == [
            "strategy",
            "risk_advisor",
            "nightly_review",
            "strategy_ideas",
        ]
        assert not {"nightly_review", "strategy_ideas"} & {x["key"] for x in d["desks"]}
        # only what is new since the last line the page has
        last = d["activity"][-1]["id"]
        assert json.loads(_get(srv.port, f"/api/floor?after={last}")[2])["activity"] == []
        newer = json.loads(_get(srv.port, f"/api/floor?after={last - 1}")[2])["activity"]
        assert [a["kind"] for a in newer] == ["sleep"]
    finally:
        srv.stop()


def test_the_floor_shows_the_researcher_its_answers_and_the_tested_skills(tmp_path):
    """Step 2 of D-098: the Researcher has a desk; tested skills come with their numbers."""
    path = _db(tmp_path)
    conn = connect(path)
    evidence = {
        "discovery": {"n": 1077, "mean_r": 0.12, "net_usd": 812.4, "days": 820, "periods": []},
        "unseen": {"n": 640, "mean_r": 0.05, "net_usd": 310.0, "holds": True},
    }
    for name, status in (("Pullback with the 1-hour trend", "tested"), ("Old", "retired")):
        conn.execute(
            "INSERT INTO skills(created_ms, request_id, name, text, spec_json, evidence_json, "
            "status) VALUES (?, 1, ?, 'Buy the pullback; stop 4 x ATR.', '{}', ?, ?)",
            (NOW, name, json.dumps(evidence), status),
        )
    for i in range(6):
        conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question, status, started_ms, "
            "finished_ms, answer) VALUES (?, 'head_trader', ?, 'done', ?, ?, ?)",
            (NOW - 9_000_000 + i, f"Question {i}?", NOW - 8_000_000, NOW - 7_000_000, f"No {i}."),
        )
    conn.execute(
        "INSERT INTO agent_activity(at_ms, agent, kind, text) VALUES (?, 'researcher', 'wake', ?)",
        (NOW - 1000, "Researcher took the question: Question 5?"),
    )
    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: NOW)
    srv.start()
    try:
        d = json.loads(_get(srv.port, "/api/floor")[2])
        (skill,) = d["skills"]
        assert skill["id"] == 1 and skill["name"] == "Pullback with the 1-hour trend"
        assert skill["text"].startswith("Buy the pullback") and skill["created_ms"] == NOW
        assert skill["discovery"] == {"n": 1077, "mean_r": 0.12, "net": 812.4, "days": 820}
        assert skill["unseen"] == {"n": 640, "mean_r": 0.05, "net": 310.0, "days": None}
        assert "evidence_json" not in skill
        assert [r["id"] for r in d["research"]] == [6, 5, 4, 3, 2]  # the last five, newest first
        first = d["research"][0]
        assert (first["question"], first["status"], first["answer"]) == (
            "Question 5?",
            "done",
            "No 5.",
        )
        assert (
            first["finished_ms"] == NOW - 7_000_000 and first["created_ms"] == NOW - 9_000_000 + 5
        )
        assert d["activity"][-1]["agent"] == "researcher"
        desk = next(x for x in d["desks"] if x["key"] == "researcher")
        assert desk["name"] == "Researcher" and not desk["working"] and desk["text"] == "No 5."
        # while a question is being worked on, the desk is at work for all of it (up to two hours)
        conn.execute(
            "INSERT INTO research_requests(created_ms, asked_by, question, status, started_ms) "
            "VALUES (?, 'head_trader', 'Does a London breakout work?', 'running', ?)",
            (NOW - 50 * 60_000, NOW - 45 * 60_000),
        )
        desk = next(
            x
            for x in json.loads(_get(srv.port, "/api/floor")[2])["desks"]
            if x["key"] == "researcher"
        )
        assert desk["working"] and desk["text"] == "Testing: Does a London breakout work?"
        conn.execute(
            "UPDATE research_requests SET started_ms=? WHERE status='running'",
            (NOW - 3 * 3_600_000,),
        )
        desk = next(
            x
            for x in json.loads(_get(srv.port, "/api/floor")[2])["desks"]
            if x["key"] == "researcher"
        )
        assert not desk["working"]
        # its one run lasts up to an hour: after 30 minutes it is still at work on the agents
        # page, where any other agent's unfinished run of that age counts as abandoned
        for run_id, agent in (("rs1", "researcher"), ("rv1", "review")):
            conn.execute(
                "INSERT INTO agent_runs(run_id, agent, started_ms, status) VALUES (?, ?, ?, 'running')",
                (run_id, agent, NOW - 30 * 60_000),
            )
        cards = {a["key"]: a for a in json.loads(_get(srv.port, "/api/snapshot")[2])["agents"]}
        assert cards["researcher"]["running"] and not cards["review"]["running"]
        live = {r["run_id"]: r for r in json.loads(_get(srv.port, "/api/live")[2])["runs"]}
        assert live["rs1"]["running"] and "rv1" not in live
        conn.execute(
            "UPDATE agent_runs SET started_ms=? WHERE run_id='rs1'", (NOW - 3 * 3_600_000,)
        )
        cards = {a["key"]: a for a in json.loads(_get(srv.port, "/api/snapshot")[2])["agents"]}
        assert not cards["researcher"]["running"]
        assert "rs1" not in {
            r["run_id"] for r in json.loads(_get(srv.port, "/api/live")[2])["runs"]
        }
        # an older database without the Researcher's tables still gives the page its data
        conn.execute("DROP TABLE skills")
        conn.execute("DROP TABLE research_requests")
        d = json.loads(_get(srv.port, "/api/floor")[2])
        assert d["skills"] == [] and d["research"] == []
    finally:
        srv.stop()
        conn.close()


def test_the_floor_shows_the_meeting_in_progress_the_last_meetings_and_the_guidance(tmp_path):
    """Step 3 of D-098: the Coach has a desk; meetings, scores and guidance are on the page."""
    path = _db(tmp_path)
    conn = connect(path)
    minutes = {
        "pack": {"agents": {"head_trader": {"runs": 2}}},
        "reports": [
            {"agent": "researcher", "said": "Took two questions.", "suggestion": "One at a time."}
        ],
        "scores": [{"agent": "head_trader", "score": 3, "why": "Too few trades to judge."}],
        "decisions": {
            "plan": "Trade the London session only.",
            "guidance": [
                {"agent": "researcher", "text": "Stop early."},
                {"agent": "chat", "text": "Cannot be guided."},
            ],
            "questions": ["Does the first pullback after the London open work?", "And a second?"],
            "retire_notes": [4],
            "summary": "Quiet day.",
        },
        "applied": {
            "guidance": ["researcher"],
            "ignored_guidance": ["chat"],
            "questions": [
                {"status": "asked", "id": 3},
                {"status": "refused", "error": "2 questions are still waiting"},
            ],
            "notes_retired": 1,
            "skills_retired": 0,
        },
    }
    for i in range(6):
        conn.execute(
            "INSERT INTO meetings(started_ms, finished_ms, kind, reason, status, summary, "
            "minutes_json, cost_usd) VALUES (?, ?, 'daily', '', 'done', ?, ?, 0.12)",
            (NOW - (10 - i) * 3_600_000, NOW - (10 - i) * 3_600_000 + 60_000, f"Summary {i}.",
             json.dumps(minutes)),
        )  # fmt: skip
    conn.execute(
        "INSERT INTO meetings(started_ms, finished_ms, kind, reason, status, summary) VALUES "
        "(?, ?, 'called', 'three losses in a row', 'failed', 'The meeting did not finish.')",
        (NOW - 3_600_000, NOW - 1_800_000),
    )
    conn.execute(  # decided, but the decisions could not be written: nothing was applied
        "UPDATE meetings SET minutes_json=? WHERE id=7",
        (json.dumps({"reports": [], "decisions": minutes["decisions"]}),),
    )
    for agent, text, active in (("researcher", "Old.", 0), ("researcher", "Stop early.", 1)):
        conn.execute(
            "INSERT INTO agent_guidance(created_ms, meeting_id, agent, text, active) "
            "VALUES (?, 6, ?, ?, ?)",
            (NOW, agent, text, active),
        )
    for score in (2, 3):
        conn.execute(
            "INSERT INTO agent_scores(meeting_id, at_ms, agent, score, why) VALUES "
            "(6, ?, 'head_trader', ?, 'Too few trades to judge.')",
            (NOW, score),
        )
    conn.execute(
        "INSERT INTO agent_activity(at_ms, agent, kind, text) VALUES (?, 'coach', 'meeting', ?)",
        (NOW - 1000, "A quiet day."),
    )
    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: NOW)
    srv.start()
    try:
        d = json.loads(_get(srv.port, "/api/floor")[2])
        assert d["meeting"] == {"running": False, "id": None, "kind": None, "started_ms": None}
        assert [m["id"] for m in d["meetings"]] == [7, 6, 5, 4, 3]  # the last five, newest first
        failed, last = d["meetings"][0], d["meetings"][1]
        assert (failed["status"], failed["kind"], failed["reason"]) == (
            "failed",
            "called",
            "three losses in a row",
        )
        assert failed["reports"] == [] and failed["scores"] == []
        assert failed["summary"] == "The meeting did not finish." and d["meetings_held"] == 7
        assert failed["decisions"]["plan"] and not failed["decisions"]["applied"]
        assert not any(g["applied"] for g in failed["decisions"]["guidance"])
        assert not any(q["asked"] for q in failed["decisions"]["questions"])
        assert (last["summary"], last["cost_usd"], last["status"]) == ("Summary 5.", 0.12, "done")
        assert last["finished_ms"] == last["started_ms"] + 60_000
        assert last["reports"] == minutes["reports"] and last["scores"] == minutes["scores"]
        assert last["decisions"] == {
            "plan": "Trade the London session only.",
            "applied": True,
            "guidance": [
                {"agent": "researcher", "text": "Stop early.", "applied": True},
                {"agent": "chat", "text": "Cannot be guided.", "applied": False},
            ],
            "questions": [
                {
                    "text": "Does the first pullback after the London open work?",
                    "asked": True,
                    "why": None,
                },
                {"text": "And a second?", "asked": False, "why": "2 questions are still waiting"},
            ],
            "notes_retired": 1,
            "skills_retired": 0,
        }
        assert "minutes_json" not in last and "pack" not in last  # the page gets the small part
        assert d["guidance"] == {"researcher": {"text": "Stop early.", "created_ms": NOW}}
        assert d["scores"]["head_trader"]["score"] == 3  # the latest score of each agent
        assert d["next_hires"] == []
        desk = next(x for x in d["desks"] if x["key"] == "coach")
        assert desk["name"] == "Coach" and not desk["working"]
        assert d["activity"][-1]["agent"] == "coach" and d["activity"][-1]["kind"] == "meeting"
        assert "coach" in {
            a["key"] for a in json.loads(_get(srv.port, "/api/snapshot")[2])["agents"]
        }
        # a meeting in progress; one that has been 'running' for over half an hour is not
        conn.execute(
            "INSERT INTO meetings(started_ms, kind) VALUES (?, 'weekly')", (NOW - 120_000,)
        )
        d = json.loads(_get(srv.port, "/api/floor")[2])
        assert d["meeting"] == {
            "running": True,
            "id": 8,
            "kind": "weekly",
            "started_ms": NOW - 120_000,
        }
        assert [m["id"] for m in d["meetings"]][0] == 7  # a running one is not among the finished
        conn.execute("UPDATE meetings SET started_ms=? WHERE id=8", (NOW - 31 * 60_000,))
        assert not json.loads(_get(srv.port, "/api/floor")[2])["meeting"]["running"]
        # the page has what it needs to show them
        js = _get(srv.port, "/floor.js")[2]
        assert b'"coach", 1125, 198' in js and b"next-Coach" not in js and b"d.meeting" in js
        html = _get(srv.port, "/floor")[2]
        assert b'id="meetings"' in html and b'id="who-score"' in html and b'id="mt-sub"' in html
        # an older database without the meeting tables still gives the page its data
        for table in ("meetings", "agent_guidance", "agent_scores"):
            conn.execute(f"DROP TABLE {table}")
        d = json.loads(_get(srv.port, "/api/floor")[2])
        assert d["meetings"] == [] and d["guidance"] == {} and not d["meeting"]["running"]
    finally:
        srv.stop()
        conn.close()


def test_the_owner_can_mark_a_hand_placed_trade_as_their_own(tmp_path):
    path = _db(tmp_path)
    c = connect(path)
    c.execute(
        "INSERT INTO incidents(opened_ms, severity, kind, summary) VALUES "
        "(?, 'warning', 'unknown_position', 'position 555 (long 0.01 @ 3652.0) not in journal')",
        (NOW,),
    )
    c.commit()
    c.close()
    srv = DashboardServer(path, Gateway(), port=0, clock_ms=lambda: NOW, commands=True)
    srv.start()
    try:
        p = srv.port
        ask = {"step": "prepare", "kind": "mine"}
        assert _cmd(p, "/api/command", ask)[0] == 400  # which trade?
        assert _cmd(p, "/api/command", {**ask, "position_id": 556})[0] == 404  # no such incident
        code, prep = _cmd(p, "/api/command", {**ask, "position_id": 555})
        assert code == 200 and prep["kind"] == "mine"
        code, done = _cmd(p, "/api/command", {"step": "confirm", "token": prep["token"]})
        assert code == 200
        c = connect(path)
        row = c.execute("SELECT kind, position_id, status FROM dashboard_commands").fetchone()
        c.close()
        assert tuple(row) == ("mine", 555, "queued")
    finally:
        srv.stop()
