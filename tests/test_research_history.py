"""Older price history for the research lab (D-091): tick files in, 1-minute bars out, and a
discovery window that grows with them."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime

import numpy as np
from typer.testing import CliRunner

from goldtrader.data.exness_csv import minute_bars_from_file
from goldtrader.data.resample import TickArrays, bars_from_arrays
from goldtrader.db import connect, migrate
from goldtrader.research import history, lab

SYM = "XAUUSDm"


def _ticks(start: datetime, minutes: int, seed: int = 1, base: float = 3600.0):
    rng = np.random.default_rng(seed)
    n = minutes * 6
    t = int(start.timestamp() * 1000) + np.sort(rng.integers(0, minutes * 60_000, n))
    bid = base + np.cumsum(rng.normal(0, 0.05, n))
    return t.astype("int64"), np.round(bid, 3), np.round(bid + 0.16, 3)


def _write(path, t, bid, ask, symbol=SYM, as_zip=True):
    lines = ['"Exness","Symbol","Timestamp","Bid","Ask"']
    for ms, b, a in zip(t, bid, ask, strict=True):
        stamp = datetime.fromtimestamp(ms / 1000, UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] + "Z"
        lines.append(f'"exness","{symbol}","{stamp}",{b},{a}')
    body = "\n".join(lines) + "\n"
    if as_zip:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(path.stem + ".csv", body)
    else:
        path.write_text(body, encoding="utf-8")
    return path


def test_a_tick_file_read_in_pieces_gives_the_same_bars_as_read_whole(tmp_path):
    t, bid, ask = _ticks(datetime(2026, 3, 2, 10, tzinfo=UTC), 40)
    want = bars_from_arrays(TickArrays.from_arrays(t, bid, ask), 60)
    for as_zip in (True, False):
        f = _write(tmp_path / ("m.zip" if as_zip else "m.csv"), t, bid, ask, as_zip=as_zip)
        rep = minute_bars_from_file(f, chunk_rows=37)  # minutes are cut by chunk borders
        got = rep.bars
        assert rep.rows_total == len(t) and rep.symbols == (SYM,) and not rep.out_of_order_chunks
        assert list(got["time"]) == list(want["time"])
        for c in ("bid_open", "bid_high", "bid_low", "bid_close", "ask_open", "ask_close", "ticks"):
            assert np.allclose(got[c].to_numpy(), want[c].to_numpy()), c


def test_bad_rows_are_counted_and_left_out(tmp_path):
    t, bid, ask = _ticks(datetime(2026, 3, 2, 10, tzinfo=UTC), 5)
    f = _write(tmp_path / "m.csv", t, bid, ask, as_zip=False)
    with f.open("a", encoding="utf-8") as fh:
        fh.write('"exness","XAUUSDm","not a time",3600.0,3600.2\n')
        fh.write('"exness","XAUUSDm","2026-03-02 10:04:59.000Z",3601.0,3600.0\n')  # bid above ask
    rep = minute_bars_from_file(f)
    assert rep.malformed == 1 and rep.crossed == 1
    assert int(rep.bars["ticks"].sum()) == len(t)


def _hist(tmp_path):
    conn = connect(tmp_path / "hist.sqlite")
    migrate(conn)
    return conn


def test_older_bars_are_added_and_stored_bars_are_never_replaced(tmp_path):
    conn = _hist(tmp_path)
    start = datetime(2026, 3, 2, 10, tzinfo=UTC)
    t, bid, ask = _ticks(start, 300)
    f = _write(tmp_path / "Exness_XAUUSDm_2026_03.zip", t, bid, ask)
    # the terminal already gave the last 250 of those minutes, with its own tick counts
    whole = bars_from_arrays(TickArrays.from_arrays(t, bid, ask), 60)
    for r in whole.iloc[-250:].itertuples(index=False):
        conn.execute(
            "INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (SYM, 60, int(r.time), r.bid_open, r.bid_high, r.bid_low, r.bid_close,
             r.ask_open, r.ask_high, r.ask_low, r.ask_close, 1, "mt5_rates"),
        )  # fmt: skip
    conn.commit()
    res = history.import_file(conn, SYM, f)
    assert "refused" not in res and res["overlap"]["median_gap"] == 0.0
    assert res["added"] == len(whole) - 250
    by = dict(conn.execute("SELECT source, COUNT(*) FROM bars GROUP BY 1").fetchall())
    assert by == {"mt5_rates": 250, "exness_csv": len(whole) - 250}
    assert history.import_file(conn, SYM, f)["added"] == 0  # a second import adds nothing
    cov = history.coverage(conn, SYM)
    assert cov["bars"] == len(whole) and cov["from"] == "2026-03-02" and cov["holes"] == []


def test_a_file_for_another_instrument_or_another_clock_is_refused(tmp_path):
    conn = _hist(tmp_path)
    start = datetime(2026, 3, 2, 10, tzinfo=UTC)
    t, bid, ask = _ticks(start, 300)
    whole = bars_from_arrays(TickArrays.from_arrays(t, bid, ask), 60)
    for r in whole.itertuples(index=False):
        conn.execute(
            "INSERT INTO bars VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (SYM, 60, int(r.time), r.bid_open, r.bid_high, r.bid_low, r.bid_close,
             r.ask_open, r.ask_high, r.ask_low, r.ask_close, 1, "mt5_rates"),
        )  # fmt: skip
    conn.commit()
    other = _write(tmp_path / "eur.zip", t, bid, ask, symbol="EURUSDm")
    assert "not XAUUSDm" in history.import_file(conn, SYM, other)["refused"]
    shifted = _write(tmp_path / "shifted.zip", t, bid + 40.0, ask + 40.0)
    r = history.import_file(conn, SYM, shifted)
    assert "prices differ" in r["refused"] and r["added"] == 0
    assert conn.execute("SELECT COUNT(*) FROM bars WHERE source='exness_csv'").fetchone()[0] == 0
    res = history.import_all(conn, SYM, [tmp_path / "missing.zip", other])
    assert all(x.get("refused") for x in res)  # a missing file does not stop the others


def test_discovery_window_grows_with_older_history_and_keeps_a_blind_quarter():
    day = 86400
    assert lab.discovery_start(lab.DISCOVERY_FROM_S) == lab.DISCOVERY_FROM_S
    assert lab.discovery_start(lab.DISCOVERY_FROM_S - 10 * day) == lab.DISCOVERY_FROM_S
    first = lab.DISCOVERY_FROM_S - 400 * day
    start = lab.discovery_start(first)
    assert start == first + 100 * day  # the oldest quarter stays out of sight
    # still older history never turns discovery data into blind data
    assert lab.discovery_start(first - 300 * day) < start


def test_rules_judged_on_the_short_window_are_tested_again_once(tmp_path):
    conn = connect(tmp_path / "live.sqlite")
    migrate(conn)
    spec = {
        "entry": {"type": "trend_flip"},
        "filters": [],
        "exit": {"stop_atr": 3, "target_atr": 6},
    }
    old, _ = lab.propose(conn, spec, source="optimiser", now_ms=1)
    spec2 = {**spec, "exit": {"stop_atr": 3, "target_atr": 9}}
    new, _ = lab.propose(conn, spec2, source="optimiser", now_ms=1)
    wide = [lab.DISCOVERY_FROM_S - 200 * 86400, lab.DISCOVERY_TO_S]
    lab.record(conn, old, {"status": "failed", "gate": 0, "failed_at": "trades"}, 5)  # no window
    lab.record(
        conn, new, {"status": "failed", "gate": 1, "failed_at": "periods", "window": wide}, 5
    )
    conn.execute("UPDATE research_ideas SET lesson='old numbers' WHERE id=?", (old,))
    assert lab.requeue_for_window(conn, [lab.DISCOVERY_FROM_S + 3600, lab.DISCOVERY_TO_S]) == 0
    assert lab.requeue_for_window(conn, wide) == 1
    rows = {r[0]: r[1:] for r in conn.execute(
        "SELECT id, status, tested_ms, lesson, results_json FROM research_ideas")}  # fmt: skip
    assert rows[old] == ("proposed", None, None, None)
    assert rows[new][0] == "failed" and json.loads(rows[new][3])["window"] == wide
    assert lab.requeue_for_window(conn, wide) == 0


def test_import_history_command_reads_a_folder(tmp_path):
    from goldtrader.cli import app

    folder = tmp_path / "ticks"
    folder.mkdir()
    t, bid, ask = _ticks(datetime(2026, 3, 2, 10, tzinfo=UTC), 120)
    _write(folder / "Exness_XAUUSDm_2026_03.zip", t, bid, ask)
    hist = tmp_path / "h.sqlite"
    args = [
        "import-history",
        str(folder),
        "--history",
        str(hist),
        "--db",
        str(tmp_path / "no.sqlite"),
    ]
    out = CliRunner().invoke(app, args)
    assert out.exit_code == 0, out.output
    assert "2026-03-02" in out.output and "the lab will search from" in out.output
    conn = connect(hist)
    assert conn.execute("SELECT COUNT(*) FROM bars WHERE source='exness_csv'").fetchone()[0] > 100
    assert CliRunner().invoke(app, ["import-history", str(tmp_path / "empty")]).exit_code == 1
