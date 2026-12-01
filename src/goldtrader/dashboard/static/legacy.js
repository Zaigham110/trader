"use strict";
const $ = id => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const clear = n => { while (n.firstChild) n.removeChild(n.firstChild); };
const css = v => getComputedStyle(document.documentElement).getPropertyValue(v).trim();
const f2 = x => x == null ? "–" : Number(x).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
const f3 = x => x == null ? "–" : Number(x).toLocaleString("en-US", {minimumFractionDigits: 3, maximumFractionDigits: 3});
const signed = x => x == null ? "–" : (x >= 0 ? "+" : "") + f2(x);
const hm = ms => ms ? new Date(ms).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit"}) : "";
const dayHm = ms => ms ? new Date(ms).toLocaleString([], {weekday: "short", hour: "2-digit", minute: "2-digit"}) : "";
function ago(ms, now) {
  if (!ms) return "never";
  const s = Math.max(0, (now - ms) / 1000);
  if (s < 60) return Math.round(s) + "s ago";
  if (s < 3600) return Math.round(s / 60) + "m ago";
  if (s < 86400) return Math.round(s / 3600) + "h ago";
  return Math.round(s / 86400) + "d ago";
}

let snap = null, candles = [], minutes = 1, hoverX = null, lastOk = 0, snapFailed = false;
const liveRunning = new Set();
const calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

/* ---------- canvas helpers ---------- */
function setup(canvas) {
  const dpr = window.devicePixelRatio || 1, w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w * dpr) || canvas.height !== Math.round(h * dpr)) { canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr); }
  const g = canvas.getContext("2d"); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, w, h);
  g.font = "12px " + (css("--sans") || "sans-serif"); g.textBaseline = "middle";
  return [g, w, h];
}
function label(g, text, x, y, bg, fg) {
  const w = g.measureText(text).width + 8; g.fillStyle = bg; g.fillRect(x, y - 8, w, 16); g.fillStyle = fg; g.textAlign = "left"; g.fillText(text, x + 4, y);
}
function drawChart() {
  const [g, W, H] = setup($("chart")), padR = 66, padB = 20, padT = 6, cw = W - padR, ch = H - padB - padT;
  const dim = css("--dim"), line = css("--line"), up = css("--up"), down = css("--down"), gold = css("--gold"), bg = css("--bg");
  if (!candles.length) { g.fillStyle = dim; g.textAlign = "center"; g.fillText("No bars stored yet", W / 2, H / 2); return; }
  const levels = [];
  for (const p of (snap ? snap.positions : [])) {
    if (p.price_open) levels.push([p.price_open, "entry", css("--info")]);
    if (p.sl) levels.push([p.sl, "stop", down]);
    if (p.tp) levels.push([p.tp, "target", up]);
  }
  let lo = Infinity, hi = -Infinity;
  for (const c of candles) { if (c[3] < lo) lo = c[3]; if (c[2] > hi) hi = c[2]; }
  for (const l of levels) { if (l[0] < lo) lo = l[0]; if (l[0] > hi) hi = l[0]; }
  const pad = (hi - lo) * 0.06 || 1; lo -= pad; hi += pad;
  const n = candles.length, bw = cw / n, y = p => padT + (hi - p) / (hi - lo) * ch, x = i => (i + 0.5) * bw;
  g.strokeStyle = line; g.lineWidth = 1; g.fillStyle = dim; g.textAlign = "left";
  for (let i = 0; i <= 5; i++) { const p = lo + (hi - lo) * i / 5, yy = Math.round(y(p)) + 0.5; g.beginPath(); g.moveTo(0, yy); g.lineTo(cw, yy); g.stroke(); g.fillText(f2(p), cw + 6, yy); }
  g.textAlign = "center";
  const every = Math.max(1, Math.round(90 / bw));
  for (let i = n - 1; i >= 0; i -= every) g.fillText(hm(candles[i][0] * 1000), Math.min(Math.max(x(i), 18), cw - 18), H - 9);
  for (let i = 0; i < n; i++) {
    const [, o, h, l, c] = candles[i], col = c >= o ? up : down, xx = Math.round(x(i)) + 0.5;
    g.strokeStyle = col; g.fillStyle = col; g.beginPath(); g.moveTo(xx, y(h)); g.lineTo(xx, y(l)); g.stroke();
    const top = y(Math.max(o, c)), hgt = Math.max(1, Math.abs(y(o) - y(c))), w = Math.max(1, bw * 0.68);
    g.fillRect(xx - w / 2, top, w, hgt);
  }
  // closed trades inside the window: entry and exit markers
  // candles are drawn by index (gaps while the PC slept are skipped), so place a time on its candle
  const span = minutes * 60000, t0 = candles[0][0] * 1000, t1 = candles[n - 1][0] * 1000 + span;
  const tx = ms => { let i = 0; while (i < n - 1 && candles[i + 1][0] * 1000 <= ms) i++; return (i + Math.min(1, Math.max(0, (ms - candles[i][0] * 1000) / span))) * bw; };
  for (const t of (snap ? snap.trades.recent : [])) {
    for (const [ms, price, isEntry] of [[t.entry_ms, t.entry_price, true], [t.exit_ms, t.exit_price, false]]) {
      if (ms < t0 || ms > t1) continue;
      const xx = tx(ms), yy = y(price), d = (t.side === "long") === isEntry ? 1 : -1;
      g.fillStyle = isEntry ? css("--info") : (t.net_pnl > 0 ? up : down);
      g.beginPath(); g.moveTo(xx, yy); g.lineTo(xx - 5, yy + 9 * d); g.lineTo(xx + 5, yy + 9 * d); g.closePath(); g.fill();
    }
  }
  g.setLineDash([5, 4]);
  for (const [p, name, col] of levels) { const yy = Math.round(y(p)) + 0.5; g.strokeStyle = col; g.beginPath(); g.moveTo(0, yy); g.lineTo(cw, yy); g.stroke(); label(g, name + " " + f2(p), cw + 2, yy, col, bg); }
  const last = candles[n - 1][4], ly = Math.round(y(last)) + 0.5;
  g.strokeStyle = gold; g.beginPath(); g.moveTo(0, ly); g.lineTo(cw, ly); g.stroke(); g.setLineDash([]);
  label(g, f2(last), cw + 2, ly, gold, bg);
  if (hoverX != null && hoverX < cw) {
    const i = Math.min(n - 1, Math.max(0, Math.floor(hoverX / bw))), c = candles[i], xx = Math.round(x(i)) + 0.5;
    g.strokeStyle = dim; g.setLineDash([2, 3]); g.beginPath(); g.moveTo(xx, padT); g.lineTo(xx, padT + ch); g.stroke(); g.setLineDash([]);
    $("ohlc").textContent = `${dayHm(c[0] * 1000)}  O ${f2(c[1])}  H ${f2(c[2])}  L ${f2(c[3])}  C ${f2(c[4])}`;
  } else { const c = candles[n - 1]; $("ohlc").textContent = `O ${f2(c[1])}  H ${f2(c[2])}  L ${f2(c[3])}  C ${f2(c[4])}`; }
}
function drawEquity() { /* the overview no longer draws an equity sparkline (D-090) */ }

/* ---------- panels ---------- */
function pill(text, state) { const p = el("span", "pill"); p.appendChild(el("span", "dot " + (state || ""))); p.appendChild(el("span", null, text)); return p; }
const SESSION = {OPEN: "Market open", PRE_BREAK_BUFFER: "Daily break is close", CLOSE_ONLY: "Broker allows closes only", CLOSED: "Market closed",
  NEWS_WINDOW: "High-impact news window", FIX_WINDOW: "Gold fix window", STALE: "No fresh prices"};
const sessionText = x => SESSION[x] || String(x || "Market state unknown").replace(/_/g, " ").toLowerCase();
/* the whole system in one sentence for the header, the most serious thing first (D-090) */
function systemStatus(s) {
  const gw = s.gateway, stale = s.processes.filter(p => p.stale);
  if (s.incidents.length) return ["bad", s.incidents.length + (s.incidents.length === 1 ? " open incident" : " open incidents")];
  if (!s.gateway_reachable || !gw) return ["bad", "Gateway not reachable"];
  if (stale.length) return ["bad", stale.map(p => p.process).join(", ") + " not responding"];
  if (gw.kill_switch) return ["bad", "Kill switch on: trading stopped"];
  if (gw.paused) return ["warn", "Entries paused by you"];
  if (gw.cooldown_until_ms > s.now_ms) return ["warn", "Loss pause until " + hm(gw.cooldown_until_ms)];
  if (gw.session !== "OPEN") return ["warn", sessionText(gw.session) + ": no new entries"];
  if (!gw.entries_allowed) return ["warn", "New entries blocked"];
  return ["ok", "Market open, entries allowed"];
}
function renderHeader(s) {
  const gw = s.gateway;
  $("bid").textContent = gw ? f2(gw.bid) : (candles.length ? f2(candles[candles.length - 1][4]) : "–");
  $("ask").textContent = "";
  $("spread").textContent = gw && gw.spread_pips != null ? "spread " + Number(gw.spread_pips).toFixed(1) : "";
  const [lvl, text] = systemStatus(s), st = $("status");
  st.className = "status " + lvl; st.lastChild.textContent = text;
  st.title = s.processes.map(p => p.process + (p.stale ? " not responding" : " running")).join(", ")
    + (gw ? ". Session " + gw.session + ". ATR " + (gw.atr != null ? f2(gw.atr) : "–") : "") + ". AI calls today $" + f2(s.costs.today) + ". Open Risk & health for details.";
  const b = $("banner"), msgs = [];
  if (!s.gateway_reachable) msgs.push("Gateway is not reachable. Account and price figures are the last recorded ones.");
  for (const i of s.incidents) msgs.push(i.kind === "unknown_position" ? "A trade was placed by hand, not by the system: " + i.summary + ". If it was yours, open Risk & health and press \"This was my trade\"." : "Incident: " + i.kind + ": " + i.summary);
  b.textContent = msgs.join("  "); b.classList.toggle("show", msgs.length > 0);
}
function kv(parent, k, v, cls) { parent.appendChild(el("span", "dim", k)); parent.appendChild(el("span", cls, v)); }
/* overview: the hero figures and the "Your position" card */
function renderAccount(s) {
  const gw = s.gateway, lastEq = s.equity.length ? s.equity[s.equity.length - 1][1] : null, today = s.trades.today;
  $("heroEq").textContent = gw && gw.equity != null ? f2(gw.equity) : f2(lastEq);
  $("heroEqS").textContent = gw ? "Balance " + f2(gw.balance) : "Last recorded: the gateway is not reachable";
  const day = $("heroDay"); day.textContent = gw ? signed(gw.day_pnl) : "–";
  day.className = "fig-v num " + (gw ? (gw.day_pnl > 0 ? "up" : gw.day_pnl < 0 ? "down" : "") : "");
  $("heroDayS").textContent = today.n + (today.n === 1 ? " trade closed" : " trades closed");
  if (gw && gw.bid != null && lastBid == null) $("heroBid").textContent = f2(gw.bid);
  $("heroBidS").textContent = gw && gw.spread_pips != null ? "Spread " + Number(gw.spread_pips).toFixed(1) + " pips" : "No live price";
  const box = $("positions"); clear(box);
  if (!s.positions.length) {
    const f = el("div", "flat"); f.appendChild(el("div", "pos-big", "No open position"));
    const [lvl, why] = systemStatus(s);
    f.appendChild(el("div", "dim", lvl === "ok" ? "Waiting for the rule to signal a trade." : why + "."));
    box.appendChild(f); return;
  }
  for (const p of s.positions) {
    const long = p.side === "long" || p.side === "buy", px = gw ? (long ? gw.bid : gw.ask) : null, r = el("div", "pos");
    const top = el("div", "pos-top"); top.appendChild(el("span", "tag " + (long ? "long" : "short"), long ? "Long" : "Short"));
    top.appendChild(el("span", "num", p.volume + " lot at " + f2(p.price_open))); r.appendChild(top);
    r.appendChild(el("div", "pos-big num " + (p.profit > 0 ? "up" : p.profit < 0 ? "down" : ""), p.profit != null ? signed(p.profit) + " USD" : "–"));
    const k = el("div", "kv num");
    for (const [name, lvl] of [["Stop", p.sl], ["Target", p.tp]]) {
      const v = el("span", null, lvl ? f2(lvl) : "none");
      if (lvl && px != null) { v.appendChild(el("span", "away dim", " (" + f2(Math.abs(px - lvl)) + " away)")); v.title = f2(Math.abs(px - lvl)) + " from the current price"; }
      k.appendChild(el("span", "dim", name)); k.appendChild(v);
    }
    r.appendChild(k); box.appendChild(r);
  }
}
const STEP_NAMES = {gateway_state: "Market state", context: "Context", risk_advisor: "Risk advisor", strategy: "Strategy", route: "Route", gate: "Gate", intent: "Order sent", result: "Result"};
function stepDetail(st) {
  switch (st.step) {
    case "gateway_state": return st.available === false ? "gateway unavailable" : "session " + st.session + (st.kill_switch ? ", kill switch on" : "") + (st.paused ? ", paused" : "");
    case "context": return "signal " + (st.signal_side > 0 ? "long" : st.signal_side < 0 ? "short" : "flat") + ", " + (st.news_events || 0) + " news";
    case "risk_advisor": return "budget " + st.budget + (st.hard_rules && st.hard_rules.length ? " (" + st.hard_rules.join(", ") + ")" : "");
    case "strategy": return String(st.action || st.status || "") + (st.degraded ? " (fallback)" : "");
    case "route": return st.strategy || st.bundle_id || "";
    case "gate": return st.ok ? "passed" : "stopped: " + st.reason;
    default: return Object.entries(st).filter(([k]) => !["step", "at_ms", "run_id"].includes(k)).map(([k, v]) => k + " " + (typeof v === "object" ? JSON.stringify(v) : v)).join(", ").slice(0, 120);
  }
}
function stepClass(st) {
  if (st.step === "gate") return st.ok ? "ok" : "stop";
  if (st.available === false || (st.status && st.status !== "ok" && st.status !== "executed")) return "bad";
  return "ok";
}
function renderCycle(s) {
  const c = s.cycles[0], flow = $("flow"), hist = $("hist"); clear(flow); clear(hist);
  if (!c) { $("cycleHead").textContent = "No decision cycle has run yet."; return; }
  $("cycleHead").textContent = "Outcome: " + c.status.toUpperCase() + "  ·  " + hm(c.started_ms) + " (" + ago(c.started_ms, s.now_ms) + ")" + (c.finished_ms ? "  ·  took " + ((c.finished_ms - c.started_ms) / 1000).toFixed(1) + "s" : "");
  for (const st of (c.steps || [])) { const d = el("div", "step " + stepClass(st)); d.appendChild(el("b", null, STEP_NAMES[st.step] || st.step)); d.appendChild(el("span", null, stepDetail(st))); flow.appendChild(d); }
  for (const h of s.cycles.slice().reverse()) {
    const k = h.status === "sent" ? "sent" : h.status === "wait" ? "wait" : h.status === "gated" ? "gated" : (h.status === "error" || h.status === "gateway_unavailable") ? "bad" : "warn";
    const i = el("i", k); i.title = hm(h.started_ms) + " " + h.status + (h.gate_reason ? " (" + h.gate_reason + ")" : ""); hist.appendChild(i);
  }
}
function renderAgents(s) {
  const box = $("agents"); clear(box);
  for (const a of s.agents) {
    const last = a.last, recent = last && last.finished_ms && s.now_ms - last.finished_ms < 20000;
    const liveRun = liveRunning.has(a.key);
    const working = a.kind === "llm" && (a.running || liveRun || recent);
    let state = "idle", text = "not run yet";
    if (a.kind === "code") { state = a.running ? "ok" : "bad"; text = a.running ? "running" : "down"; }
    else if (a.breaker && a.breaker !== "closed") { state = "bad"; text = "breaker " + a.breaker; }
    else if (a.running || liveRun) { state = "work"; text = "thinking…"; }
    else if (last) { state = last.status === "ok" ? "ok" : "warn"; text = last.status === "ok" ? "ok" : last.status; }
    const card = el("div", "agent " + a.kind + (working ? " active" : "") + (state === "bad" ? " bad" : "") + (state === "idle" ? " idle" : ""));
    const head = el("div", "a-head"); head.appendChild(el("div", "avatar", a.label.split(" ").map(w => w[0]).join("").slice(0, 2).toUpperCase()));
    const nm = el("div"); nm.appendChild(el("div", "a-name", a.label)); nm.appendChild(el("div", "a-role", a.role)); head.appendChild(nm);
    head.appendChild(el("span", "a-state " + state, text)); card.appendChild(head);
    let say = last ? (last.status !== "ok" && last.failure_reason ? last.failure_reason : last.summary) : "";
    card.appendChild(el("div", "a-say" + (say ? "" : " dim"), say || "Nothing to show yet."));
    const foot = el("div", "a-foot");
    if (a.model) foot.appendChild(el("span", "chip", a.model));
    if (last && last.started_ms) foot.appendChild(el("span", null, "last " + ago(last.finished_ms || last.started_ms, s.now_ms)));
    if (a.kind === "llm") { foot.appendChild(el("span", null, a.calls_today + " calls today" + (a.failed_today ? " (" + a.failed_today + " failed)" : ""))); foot.appendChild(el("span", "num", "$" + a.cost_today.toFixed(3))); }
    card.appendChild(foot); box.appendChild(card);
  }
}
function renderLists(s) {
  const feed = $("feed"); clear(feed);
  if (!s.feed.length) feed.appendChild(el("div", "empty", "No activity recorded yet"));
  for (const f of s.feed) { const r = el("div", "row " + f.level); r.appendChild(el("span", "t", hm(f.at_ms))); const x = el("span", "x"); x.appendChild(el("span", "who", f.who.replace("_", " "))); x.appendChild(document.createTextNode(f.text)); r.appendChild(x); feed.appendChild(r); }
  const tr = $("ovTrades"); clear(tr);
  const all = s.trades.all;
  const ha = $("heroAll");  // the "All trades" figure on the overview (D-090)
  if (ha) {
    ha.textContent = all.n ? signed(all.net_pnl) : "–";
    ha.className = "fig-v num " + (all.net_pnl > 0 ? "up" : all.net_pnl < 0 ? "down" : "");
    $("heroAllS").textContent = all.n ? all.n + " trades" + (all.hit_rate != null ? ", " + Math.round(all.hit_rate * 100) + "% won" : "") : "No closed trades yet";
  }
  if (!s.trades.recent.length) tr.appendChild(el("div", "empty", "No closed trades yet. The system enters only when the strategy signals."));
  for (const x of s.trades.recent.slice(0, 6)) {
    const r = el("button", "trow"), long = x.side === "long"; r.type = "button"; r.title = "Open this trade";
    r.appendChild(el("span", "tag " + (long ? "long" : "short"), long ? "Long" : "Short"));
    r.appendChild(el("span", "trow-what num", f2(x.entry_price) + " to " + f2(x.exit_price)));
    r.appendChild(el("span", "trow-why dim", typeof exitLabel === "function" ? exitLabel(x.exit_reason) : x.exit_reason));
    r.appendChild(el("span", "trow-when dim num", dayHm(x.exit_ms)));
    r.appendChild(el("span", "trow-pnl num " + (x.net_pnl > 0 ? "up" : "down"), signed(x.net_pnl)));
    r.addEventListener("click", () => { if (typeof openTrade === "function") openTrade(x.trade_id); });
    tr.appendChild(r);
  }
  const cal = $("calendar"); clear(cal);
  if (!s.calendar.length) cal.appendChild(el("div", "empty", "No upcoming events stored"));
  for (const e of s.calendar) { const r = el("div", "row " + (e.impact === "high" ? "bad" : "")); r.appendChild(el("span", "t", dayHm(e.time_ms))); const x = el("span", "x"); x.appendChild(el("span", "who", e.impact)); x.appendChild(document.createTextNode(e.title + " (" + e.country + ")")); r.appendChild(x); cal.appendChild(r); }
  const news = $("news"); clear(news);
  if (!s.news.length) news.appendChild(el("div", "empty", "No news events extracted yet"));
  for (const n of s.news) { const r = el("div", "row " + (n.direction_for_gold === "bullish" ? "good" : n.direction_for_gold === "bearish" ? "bad" : "")); r.appendChild(el("span", "t", hm(n.created_ms))); const x = el("span", "x"); x.appendChild(el("span", "who", n.direction_for_gold)); x.appendChild(document.createTextNode(n.summary)); r.appendChild(x); news.appendChild(r); }
}
function renderPaper(s) {
  const box = $("paper"); clear(box);
  if (!s.paper || !s.paper.length) { box.appendChild(el("div", "empty", "No paper candidate is running.")); return; }
  for (const c of s.paper) {
    box.appendChild(el("div", null, c.label + (c.active ? "" : " (stopped)")));
    const cards = el("div", "tm-cards");
    tmCard(cards, "Running since", dayHm(c.created_ms), "", ago(c.created_ms, s.now_ms));
    tmCard(cards, "Closed trades", String(c.closed), "", c.closed ? c.wins + " won" : "none yet");
    tmCard(cards, "Net result", signed(c.net_pnl) + " USD", c.net_pnl > 0 ? "up" : c.net_pnl < 0 ? "down" : "", "at 0.01 lot, after costs");
    tmCard(cards, "Average per trade", c.mean_r != null ? c.mean_r.toFixed(2) + " R" : "–", "", "R = multiples of the amount risked");
    tmCard(cards, "Open now", c.open.length ? c.open[0].side + " @ " + f2(c.open[0].entry_price) : "none", "", c.open.length ? "stop " + f2(c.open[0].sl) + " · target " + f2(c.open[0].tp) : "");
    box.appendChild(cards);
    if (c.recent.length) {
      const t = el("table"), h = el("tr"); for (const k of ["Closed", "Side", "Entry", "Exit", "R", "Net USD", "Why"]) h.appendChild(el("th", null, k)); t.appendChild(h);
      for (const x of c.recent.slice(0, 12)) { const r = el("tr");
        r.appendChild(el("td", "num dim", dayHm(x.exit_ms))); const sd = el("td"); sd.appendChild(el("span", "tag " + (x.side === "long" ? "long" : "short"), x.side)); r.appendChild(sd);
        r.appendChild(el("td", "num", f2(x.entry_price))); r.appendChild(el("td", "num", f2(x.exit_price))); r.appendChild(el("td", "num", x.r_multiple != null ? x.r_multiple.toFixed(2) : "–"));
        r.appendChild(el("td", "num " + (x.net_pnl > 0 ? "up" : "down"), signed(x.net_pnl))); r.appendChild(el("td", "dim", x.exit_reason)); t.appendChild(r); }
      box.appendChild(t);
    }
  }
}
function renderVeto(s) {
  const v = s.veto, cards = $("vetoCards"), cases = $("vetoCases"); clear(cards); clear(cases);
  if (!v) { $("vetoHead").textContent = "No report yet. It is refreshed every 15 minutes once decisions are being recorded."; return; }
  $("vetoHead").textContent = v.verdict + "  (" + v.decisions_recorded + " decisions recorded since " + (v.since_ms ? dayHm(v.since_ms) : "–") + ", " + v.signals + " with a signal)";
  const op = v.by_ai_opinion;
  if (op) {
    // each signal counted once, grouped by what the Strategy agent itself said (D-082)
    const sg = x => (x >= 0 ? "+" : "") + x.toFixed(2);
    for (const [k, name] of [["agree", "AI agreed"], ["low_confidence", "AI unsure"], ["wait", "AI said wait"], ["unavailable", "AI unavailable"]]) {
      const r = op.real[k], p = op.replay[k];
      if (!r.n && !p.n) continue;
      tmCard(cards, name + ": real trades", String(r.n), "", r.n ? r.wins + " won, net " + sg(r.net_usd) + " USD" : "none yet");
      tmCard(cards, name + ": every signal", p.n ? sg(p.sum_r) + " R" : "–", p.sum_r > 0 ? "up" : p.sum_r < 0 ? "down" : "", p.n + " signals replayed, " + p.wins + " won, no trailing stop");
    }
  }
  for (const [k, name] of op ? [] : [["taken", "Taken"], ["ai_veto", "Vetoed by AI"], ["code_block", "Blocked by code"], ["ai_down", "AI unavailable"]]) {
    const c = v.classes[k];
    tmCard(cards, name, String(c.n), "", c.resolved ? c.resolved + " played out, " + c.wins + " would have won" : "none played out yet");
    if (c.resolved) tmCard(cards, name + ": result", (c.sum_r >= 0 ? "+" : "") + c.sum_r.toFixed(2) + " R", c.sum_r > 0 ? "up" : c.sum_r < 0 ? "down" : "", "as code-only trades");
  }
  if (!v.cases.length) { cases.appendChild(el("div", "empty", "No signal has reached a decision since recording began.")); return; }
  const t = el("table"), h = el("tr"); for (const k of ["When", "Signal", "What happened", "Reason", "Code-only result"]) h.appendChild(el("th", null, k)); t.appendChild(h);
  const names = {taken: "taken", ai_veto: "vetoed by AI", code_block: "blocked by code", ai_down: "AI unavailable"};
  for (const x of v.cases) { const r = el("tr");
    r.appendChild(el("td", "num dim", dayHm(x.at_ms))); const sd = el("td"); sd.appendChild(el("span", "tag " + x.side, x.side)); r.appendChild(sd);
    r.appendChild(el("td", null, names[x.what] || x.what)); r.appendChild(el("td", "dim", x.reason || ""));
    r.appendChild(el("td", "num " + (x.r > 0 ? "up" : x.r < 0 ? "down" : "dim"), x.r != null ? (x.r >= 0 ? "+" : "") + x.r.toFixed(2) + " R (" + x.exit + ")" : "not finished")); t.appendChild(r); }
  cases.appendChild(t);
}
function renderSignals(s) {
  const v = s.signals, ch = $("sigChannels"), la = $("sigLatest"); clear(ch); clear(la);
  if (!v || !v.channels.length) { $("sigHead").textContent = "No channels are watched yet. Set up the reader with goldctl signals-login, signals-channels and signals-add."; return; }
  $("sigHead").textContent = v.reader_running ? "Reader is running." : "Reader is NOT running" + (v.reader_last_ms ? " (last seen " + dayHm(v.reader_last_ms) + ")." : ". Start it with goldctl signals.");
  $("sigHead").className = v.reader_running ? "" : "down";
  const t = el("table"), h = el("tr"); for (const k of ["Channel", "Messages", "Signals", "Played out", "Won", "Total R", "Mean R", "Running", "Never filled", "No stop", "Edited", "Deleted"]) h.appendChild(el("th", null, k)); t.appendChild(h);
  for (const c of v.channels) { const r = el("tr");
    r.appendChild(el("td", c.active ? null : "dim", c.name + (c.active ? "" : " (stopped)")));
    for (const n of [c.messages, c.signals, c.closed]) r.appendChild(el("td", "num", String(n)));
    r.appendChild(el("td", "num", c.closed ? c.wins + " (" + Math.round(100 * c.wins / c.closed) + "%)" : "–"));
    r.appendChild(el("td", "num " + (c.sum_r > 0 ? "up" : c.sum_r < 0 ? "down" : "dim"), c.closed ? (c.sum_r >= 0 ? "+" : "") + c.sum_r.toFixed(2) + (c.enough ? "" : " *") : "–"));
    r.appendChild(el("td", "num", c.mean_r != null ? (c.mean_r >= 0 ? "+" : "") + c.mean_r.toFixed(2) : "–"));
    for (const n of [c.running, c.expired, c.no_stop]) r.appendChild(el("td", "num dim", String(n)));
    r.appendChild(el("td", "num " + (c.edited ? "down" : "dim"), String(c.edited))); r.appendChild(el("td", "num " + (c.deleted ? "down" : "dim"), String(c.deleted)));
    t.appendChild(r); }
  ch.appendChild(t); ch.appendChild(el("div", "tm-note", "* fewer than " + v.min_for_verdict + " finished signals: too few to judge."));
  if (!v.latest.length) { la.appendChild(el("div", "empty", "No signal has been recorded yet.")); return; }
  const t2 = el("table"), h2 = el("tr"); for (const k of ["Posted", "Channel", "Side", "Entry", "Stop", "First target", "Outcome", "Message"]) h2.appendChild(el("th", null, k)); t2.appendChild(h2);
  const words = {open: "waiting for entry", filled: "running", expired: "never filled", no_stop: "no stop given", off_market: "prices not gold", late: "seen late, not scored"};
  const px = x => x == null ? "–" : (+x).toFixed(2);
  for (const x of v.latest) { const r = el("tr");
    r.appendChild(el("td", "num dim", dayHm(x.posted_ms))); r.appendChild(el("td", null, x.channel));
    const sd = el("td"); sd.appendChild(el("span", "tag " + (x.side === "buy" ? "long" : "short"), x.side)); r.appendChild(sd);
    r.appendChild(el("td", "num", x.entry_lo == null ? "market" : x.entry_lo === x.entry_hi ? px(x.entry_lo) : px(x.entry_lo) + "–" + px(x.entry_hi)));
    r.appendChild(el("td", "num", px(x.stop))); r.appendChild(el("td", "num", x.targets.length ? px(x.targets[0]) : "–"));
    const out = x.status === "closed" ? (x.r >= 0 ? "+" : "") + x.r.toFixed(2) + " R (" + x.exit_why + ")" : (words[x.status] || x.status);
    r.appendChild(el("td", "num " + (x.status === "closed" ? (x.r > 0 ? "up" : "down") : "dim"), out + (x.deleted ? " · deleted" : x.edited ? " · edited" : "")));
    const m = el("td", "dim", x.text.replace(/\s+/g, " ").slice(0, 90)); m.title = x.text; r.appendChild(m); t2.appendChild(r); }
  la.appendChild(t2);
}
function renderLearning(s) {
  const v = s.learning, cards = $("learnCards"), book = $("learnBook"), ideas = $("learnIdeas"); clear(cards); clear(book); clear(ideas);
  if (!v || !("signals_seen" in v)) { $("learnHead").textContent = "No learning data yet. It appears within five minutes of the brain starting."; $("learnRecord").textContent = ""; return; }
  const run = v.last_run;
  $("learnHead").textContent = run ? "Last nightly review: trading day " + run.night + " (" + (run.status === "done" ? "finished" : run.status === "running" ? "running now" : "finished with an error") + ")." : "No nightly review has run yet. The first one starts after the daily break (21:00 UTC).";
  tmCard(cards, "Signals graded", String(v.signals_graded), "", v.signals_seen + " seen by a decision cycle");
  tmCard(cards, "Playbook lessons", String(v.playbook.length), "", "read before every decision");
  tmCard(cards, "Ideas tested", String(v.ideas_total), "", v.ideas_held + " passed and went to paper");
  $("learnRecord").textContent = "Strategy agent's own record: " + (v.calibration || "too few graded signals yet (it needs 10).");
  if (!v.playbook.length) book.appendChild(el("div", "empty", "The playbook is empty until the first nightly review."));
  else { const t = el("table"), h = el("tr"); for (const k of ["Lesson", "Cases behind it"]) h.appendChild(el("th", null, k)); t.appendChild(h);
    for (const p of v.playbook) { const r = el("tr"); r.appendChild(el("td", null, p.text)); r.appendChild(el("td", "num dim", String(p.evidence_n))); t.appendChild(r); }
    book.appendChild(t); }
  if (!v.ideas.length) { ideas.appendChild(el("div", "empty", "No strategy idea has been tested yet.")); return; }
  const t2 = el("table"), h2 = el("tr"); for (const k of ["Night", "Idea", "Result"]) h2.appendChild(el("th", null, k)); t2.appendChild(h2);
  const words = {holds: "best of its night, passed the blind test: on paper", fails: "best of its night, failed the blind test", overfit: "best of its night, not blind-tested: the search looked overfitted", searched: "tried, not the best of its night", too_few_trades: "too few trades to judge"};
  for (const i of v.ideas) { const r = el("tr"); r.appendChild(el("td", "num dim", i.night)); r.appendChild(el("td", null, i.what));
    r.appendChild(el("td", i.status === "holds" ? "up" : "dim", words[i.status] || i.status)); t2.appendChild(r); }
  ideas.appendChild(t2);
}
function renderCot(s) {
  const p = s.positioning, [g, W, H] = setup($("cotChart")), dim = css("--dim");
  if (!p) { $("cotHead").textContent = "No positioning data stored yet."; g.fillStyle = dim; g.textAlign = "center"; g.fillText("Waiting for the first report", W / 2, H / 2); return; }
  $("cotHead").textContent = "Net " + (p.net >= 0 ? "long " : "short ") + Math.abs(p.net).toLocaleString() + " contracts as of " + p.report_date + "  ·  higher than " + p.percentile + "% of the last " + p.reports + " reports  ·  change " + (p.change >= 0 ? "+" : "") + p.change.toLocaleString();
  const h = p.history; if (h.length < 2) return;
  let lo = Infinity, hi = -Infinity; for (const x of h) { if (x[1] < lo) lo = x[1]; if (x[1] > hi) hi = x[1]; }
  const pad = (hi - lo) * 0.1 || 1; lo -= pad; hi += pad; const padR = 66, cw = W - padR, x = i => i / (h.length - 1) * cw, y = v => 6 + (hi - v) / (hi - lo) * (H - 26);
  g.beginPath(); h.forEach((q, i) => i ? g.lineTo(x(i), y(q[1])) : g.moveTo(x(i), y(q[1]))); g.strokeStyle = css("--gold"); g.lineWidth = 2; g.stroke();
  g.fillStyle = css("--gold"); g.beginPath(); g.arc(x(h.length - 1), y(h[h.length - 1][1]), 3.5, 0, 6.3); g.fill();
  g.fillStyle = dim; g.textAlign = "left"; g.fillText(Math.round((hi - pad) / 1000) + "k", cw + 6, y(hi - pad)); g.fillText(Math.round((lo + pad) / 1000) + "k", cw + 6, y(lo + pad));
  g.fillText(h[0][0], 0, H - 8); g.textAlign = "right"; g.fillText(h[h.length - 1][0], cw, H - 8);
}
function render() { if (!snap) return; renderHeader(snap); renderAccount(snap); renderCycle(snap); renderAgents(snap); renderLists(snap); renderPaper(snap); renderVeto(snap); renderCot(snap); renderSignals(snap); renderLearning(snap); drawChart(); drawEquity(); }

/* ---------- data ---------- */
async function get(path) { const r = await fetch(path, {cache: "no-store"}); if (!r.ok) throw new Error(path + " " + r.status); return r.json(); }
async function loadSnap() {
  try {
    // its own time limit: a request that hangs counts as a failure, as a refused one does
    const r = await fetch("/api/snapshot", {cache: "no-store", signal: AbortSignal.timeout(20000)});
    if (!r.ok) throw new Error("snapshot " + r.status);
    snap = await r.json(); lastOk = Date.now(); snapFailed = false; render();
  }
  catch (e) { snapFailed = true; const b = $("banner"); b.textContent = "Dashboard server is not answering. Last update " + (lastOk ? hm(lastOk) : "never") + "."; b.classList.add("show"); }
  $("foot").textContent = "This page cannot open a trade or change a limit. Pause, kill switch, close and stop-to-entry each ask you to confirm. Updated " + (lastOk ? new Date(lastOk).toLocaleTimeString() : "never") + ".";
}
async function loadBars() { try { const b = await get("/api/bars?minutes=" + minutes + "&limit=600"); candles = b.candles; drawChart(); } catch (e) { /* the banner from loadSnap covers it */ } }
function buildTf() {
  const box = $("tf");
  for (const [m, name] of [[1, "1m"], [5, "5m"], [15, "15m"], [60, "1h"]]) {
    const b = el("button", m === minutes ? "on" : "", name); b.type = "button";
    b.addEventListener("click", () => { minutes = m; for (const x of box.children) x.classList.toggle("on", x === b); loadBars(); });
    box.appendChild(b);
  }
}
/* ---------- live stage: who is working right now ---------- */
const NODES = {
  market: {x: .07, y: .5, name: "Market & news", ab: "MK"},
  risk_advisor: {x: .29, y: .5, name: "Risk advisor", ab: "RA"},
  strategy: {x: .51, y: .5, name: "Strategy", ab: "ST"},
  risk_engine: {x: .72, y: .5, name: "Risk engine", ab: "RE"},
  execution: {x: .92, y: .5, name: "Execution", ab: "EX"},
  chat: {x: .29, y: .13, name: "Chat", ab: "CH"},
  daily_brief: {x: .51, y: .13, name: "Daily brief", ab: "DB"},
  health: {x: .92, y: .13, name: "Health", ab: "HE"},
  research: {x: .29, y: .87, name: "Research", ab: "RS"},
  weekly_research: {x: .51, y: .87, name: "Weekly research", ab: "WR"},
  review: {x: .76, y: .87, name: "Review", ab: "RV"},
  telegram_signals: {x: .07, y: .87, name: "Telegram signals", ab: "TG"},
};
const EDGES = [["market", "risk_advisor"], ["market", "research"], ["risk_advisor", "strategy"], ["research", "strategy"],
  ["weekly_research", "strategy"], ["telegram_signals", "strategy", 1], ["strategy", "risk_engine"], ["risk_engine", "execution"], ["execution", "review"],
  ["review", "weekly_research"], ["strategy", "daily_brief", 1], ["health", "execution", 1]];
for (const k in NODES) Object.assign(NODES[k], {running: false, until: 0, flashAt: 0, flashCol: null, lastEmit: 0, bad: false});
let particles = [], replaying = false, stageDirty = true;
const nowT = () => performance.now();
function emit(a, b, col, n) {
  if (calm) return;
  for (let i = 0; i < (n || 3); i++) particles.push({a, b, t0: nowT() + i * 140, dur: 900, col: col || "--gold"});
}
function emitOut(k, col) { for (const e of EDGES) if (e[0] === k) emit(e[0], e[1], col); }
function flash(k, col) { const n = NODES[k]; if (n) { n.flashAt = nowT(); n.flashCol = col || "--gold"; stageDirty = true; } }
function pulse(k, ms) { const n = NODES[k]; if (n) { n.until = nowT() + ms; stageDirty = true; } }
function drawStage() {
  const [g, W, H] = setup($("stage")), t = nowT();
  const line = css("--line"), dim = css("--dim"), text = css("--text"), panel = css("--panel"), gold = css("--gold");
  const R = Math.max(17, Math.min(25, W / 34)), P = k => [NODES[k].x * W, 8 + NODES[k].y * (H - 40)];
  g.lineWidth = 1.5;
  for (const [a, b, dashed] of EDGES) {
    const [x1, y1] = P(a), [x2, y2] = P(b); g.strokeStyle = line; g.setLineDash(dashed ? [4, 5] : []);
    g.beginPath(); g.moveTo(x1, y1); g.lineTo(x2, y2); g.stroke();
  }
  g.setLineDash([]);
  particles = particles.filter(p => t < p.t0 + p.dur);
  for (const p of particles) {
    if (t < p.t0) continue;
    const u = (t - p.t0) / p.dur, e = u * u * (3 - 2 * u), [x1, y1] = P(p.a), [x2, y2] = P(p.b), col = css(p.col);
    g.shadowBlur = 0; g.fillStyle = col; g.globalAlpha = Math.min(1, 4 * (1 - u));
    g.beginPath(); g.arc(x1 + (x2 - x1) * e, y1 + (y2 - y1) * e, 4, 0, 6.3); g.fill();
  }
  g.shadowBlur = 0; g.globalAlpha = 1;
  for (const k in NODES) {
    const n = NODES[k], [x, y] = P(k), busy = n.running || t < n.until;
    if (busy && !calm && t - n.lastEmit > 380) { n.lastEmit = t; for (const e of EDGES) if (e[1] === k && !e[2]) emit(e[0], k, "--gold", 1); }
    const fl = t - n.flashAt;
    if (n.flashAt && fl < 1400) { const u = fl / 1400; g.strokeStyle = css(n.flashCol); g.globalAlpha = 1 - u; g.lineWidth = 3; g.beginPath(); g.arc(x, y, R + 4 + u * 26, 0, 6.3); g.stroke(); g.globalAlpha = 1; }
    /* no glow around a busy node: its ring and colour say it is working */
    g.fillStyle = panel; g.beginPath(); g.arc(x, y, R, 0, 6.3); g.fill(); g.shadowBlur = 0;
    g.lineWidth = busy ? 2.5 : 1.5; g.strokeStyle = busy ? gold : (n.bad ? css("--down") : line); g.beginPath(); g.arc(x, y, R, 0, 6.3); g.stroke();
    if (busy) { const a = calm ? 0 : t / 260; g.strokeStyle = css("--gold2"); g.lineWidth = 3; g.beginPath(); g.arc(x, y, R + 6, a, a + 1.9); g.stroke(); g.beginPath(); g.arc(x, y, R + 6, a + 3.14, a + 5.04); g.stroke(); }
    g.fillStyle = busy ? gold : text; g.font = "600 12px Segoe UI, system-ui, sans-serif"; g.textAlign = "center"; g.fillText(n.ab, x, y + 1);
    g.fillStyle = busy ? text : dim; g.font = "12px Segoe UI, system-ui, sans-serif"; g.fillText(n.name, x, y + R + 13);
  }
}
function frame() {
  const t = nowT(); let moving = particles.length > 0;
  for (const k in NODES) { const n = NODES[k]; if (n.running || t < n.until || (n.flashAt && t - n.flashAt < 1500)) moving = true; }
  if ((moving || stageDirty) && !document.hidden) { drawStage(); stageDirty = moving; }
  requestAnimationFrame(frame);
}
function typeInto(node, text, done) {
  if (calm || document.hidden || text.length < 4) { node.textContent = text; if (done) done(); return; }
  let i = 0; const step = Math.max(1, Math.ceil(text.length / 70));
  const id = setInterval(() => { i += step; node.textContent = text.slice(0, i); if (i >= text.length) { clearInterval(id); if (done) done(); } }, 18);
}
function say(who, text, level, at) {
  const box = $("stream"), ln = el("div", "ln typing"); ln.appendChild(el("span", "t", new Date(at || Date.now()).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"})));
  const x = el("span", "x"), w = el("span", "who", who); if (level === "bad") w.style.color = css("--down"); if (level === "warn") w.style.color = css("--warn");
  const body = el("span"); x.appendChild(w); x.appendChild(body); ln.appendChild(x); box.insertBefore(ln, box.firstChild);
  typeInto(body, text, () => ln.classList.remove("typing"));
  while (box.children.length > 40) box.removeChild(box.lastChild);
}
function stepEvent(st, isReplay) {
  const name = STEP_NAMES[st.step] || st.step, detail = stepDetail(st), cls = stepClass(st);
  if (st.step === "gateway_state") { flash("market", "--info"); emit("market", "risk_advisor", "--info"); emit("market", "research", "--info"); }
  else if (st.step === "context") { if (st.news_events) emit("research", "strategy", "--info"); }
  else if (st.step === "risk_advisor" || st.step === "strategy") { if (isReplay) { pulse(st.step, 1300); setTimeout(() => { flash(st.step, "--up"); emitOut(st.step); }, 1300); } }
  else if (st.step === "gate") { flash("risk_engine", st.ok ? "--up" : "--warn"); if (st.ok) emit("risk_engine", "execution", "--up"); }
  else if (st.step === "intent") { flash("execution", "--up"); emit("execution", "review", "--up"); }
  else if (st.step === "error") flash("strategy", "--down");
  say(name, detail, cls === "bad" ? "bad" : cls === "stop" ? "warn" : "", isReplay ? null : st.at_ms);
}
let lastCycle = null;
function replay() {
  if (replaying || !lastCycle || !(lastCycle.steps || []).length) return;
  replaying = true; $("replay").disabled = true; setBadge();
  const steps = lastCycle.steps; say("Replay", "Decision of " + hm(lastCycle.started_ms) + ", outcome " + String(lastCycle.status).toUpperCase(), "");
  steps.forEach((st, i) => setTimeout(() => stepEvent(st, true), 700 + i * 1700));
  setTimeout(() => { replaying = false; $("replay").disabled = false; setBadge(); }, 900 + steps.length * 1700);
}
$("replay").addEventListener("click", replay);
function setBadge() {
  const busy = [...liveRunning].map(k => (NODES[k] || {}).name || k), b = $("liveBadge");
  b.className = "livebadge" + (busy.length ? " work" : replaying ? " replay" : "");
  $("liveText").textContent = busy.length ? busy.join(", ") + " working now" : replaying ? "replaying the last decision" : "live · agents idle";
}
const seenRuns = new Map(); let liveInit = false, seenCycle = null, seenSteps = 0, cycleWasRunning = false, lastBid = null, lastBeat = 0, liveFails = 0;
function onLive(L) {
  const t = L.tick;
  if (t && t.bid != null) {
    const b = $("heroBid"); $("bid").textContent = f2(t.bid); b.textContent = f2(t.bid);
    if (lastBid != null && t.bid !== lastBid) { b.classList.remove("flash-up", "flash-down"); void b.offsetWidth; b.classList.add(t.bid > lastBid ? "flash-up" : "flash-down"); b.dataset.dir = t.bid > lastBid ? "up" : "down"; if (liveInit) flash("market", t.bid > lastBid ? "--up" : "--down"); }
    lastBid = t.bid;
  }
  const beat = Math.max(0, ...L.processes.map(p => p.last_ms)), stale = L.processes.some(p => p.stale);
  if (beat !== lastBeat) { lastBeat = beat; if (liveInit) flash("health", stale ? "--down" : "--up"); }
  NODES.health.bad = stale; NODES.execution.bad = NODES.risk_engine.bad = L.processes.some(p => p.process === "gateway" && p.stale);
  liveRunning.clear();
  for (const r of L.runs) {
    const prev = seenRuns.get(r.run_id); if (r.running) liveRunning.add(r.agent);
    if (liveInit) {
      const nm = (NODES[r.agent] || {name: r.agent}).name;
      if (!prev && r.running) say(nm, "started thinking…", "", r.started_ms);
      if ((!prev || prev.running) && !r.running) {
        const ok = r.status === "ok"; flash(r.agent, ok ? "--up" : "--warn"); emitOut(r.agent, ok ? "--gold" : "--warn"); if (!prev) pulse(r.agent, 900);
        say(nm, (ok ? "" : "[" + r.status + "] ") + (r.summary || "finished") + (r.finished_ms ? "  (" + ((r.finished_ms - r.started_ms) / 1000).toFixed(1) + "s)" : ""), ok ? "" : "warn", r.finished_ms);
      }
    }
    seenRuns.set(r.run_id, {running: r.running});
  }
  let changed = false;
  for (const k in NODES) { const on = liveRunning.has(k); if (NODES[k].running !== on) { NODES[k].running = on; changed = true; } }
  if (changed) { stageDirty = true; if (snap) renderAgents(snap); }
  const c = L.cycle;
  if (c) {
    if (c.cycle_id !== seenCycle) { seenCycle = c.cycle_id; seenSteps = liveInit ? 0 : c.steps.length; cycleWasRunning = liveInit ? true : c.running; if (liveInit) say("Cycle", "New decision cycle started", "", c.started_ms); }
    for (; seenSteps < c.steps.length; seenSteps++) stepEvent(c.steps[seenSteps], false);
    if (cycleWasRunning && !c.running) { cycleWasRunning = false; say("Decision", String(c.status).toUpperCase() + (c.gate_reason && c.gate_reason !== c.status ? " (" + c.gate_reason + ")" : ""), c.status === "error" ? "bad" : "", c.finished_ms); loadSnap(); }
    if (!c.running) lastCycle = c;
    const open = t && t.session === "OPEN", due = c.started_ms + L.cycle_every_s * 1000, left = Math.round((due - L.now_ms) / 1000);
    $("nextText").textContent = c.running ? "deciding now…" : !t ? "gateway not reachable" : !open ? sessionText(t.session) + ": the agents wait for the market" : left > 0 ? "watching every 1-minute bar: a signal is acted on at once · routine check in " + Math.floor(left / 60) + ":" + String(left % 60).padStart(2, "0") : "watching every 1-minute bar · routine check due";
    $("nextBar").style.width = (c.running ? 100 : open ? Math.max(0, Math.min(100, 100 - left / L.cycle_every_s * 100)) : 0) + "%";
  } else $("nextText").textContent = "no decision cycle yet";
  setBadge();
  if (!liveInit) { liveInit = true; stageDirty = true; setTimeout(replay, 900); }
}
async function loadLive() {
  try { onLive(await get("/api/live")); liveFails = 0; }
  catch (e) { if (++liveFails > 3) { $("liveBadge").className = "livebadge"; $("liveText").textContent = "not connected"; } }
}

/* ---------- chat ---------- */
let chatLast = 0, chatInit = false, chatBusy = false, chatTimer = null;
const msgs = $("msgs");
function bubble(cls, text, animate) { const m = el("div", "msg " + cls); if (animate) typeInto(m, text, () => { msgs.scrollTop = msgs.scrollHeight; }); else m.textContent = text; msgs.appendChild(m); msgs.scrollTop = msgs.scrollHeight; return m; }
function dropTemp() { for (const n of [...msgs.querySelectorAll(".temp")]) n.remove(); }
function onChat(c) {
  dropTemp();
  if (!c.ready) { bubble("note temp", "Chat becomes available after the brain restarts with this update."); chatBusy = false; return; }
  for (const m of c.messages) { if (m.role === "owner" || m.role === "assistant") bubble(m.role, m.text, chatInit && m.role === "assistant"); chatLast = Math.max(chatLast, m.id); }
  if (!msgs.children.length) bubble("note temp", "Ask anything about the account, the trades or the agents. Answers come from the system's own data.");
  for (const w of c.waiting) bubble("owner queued temp", w.text);
  chatBusy = c.thinking || c.waiting.length > 0;
  if (chatBusy) { const m = el("div", "msg assistant temp"), d = el("span", "dots"); d.appendChild(el("i")); d.appendChild(el("i")); d.appendChild(el("i")); m.appendChild(d); msgs.appendChild(m); msgs.scrollTop = msgs.scrollHeight; }
  chatInit = true;
}
async function loadChat() {
  clearTimeout(chatTimer);
  try { onChat(await get("/api/chat?after=" + chatLast)); } catch (e) { /* the banner covers a dead server */ }
  chatTimer = setTimeout(loadChat, chatBusy ? 1000 : 5000);
}
async function ask(text) {
  text = text.trim(); if (!text) return;
  $("askSend").disabled = true;
  try {
    const r = await fetch("/api/chat", {method: "POST", headers: {"Content-Type": "application/json", "X-Dashboard": "1"}, body: JSON.stringify({text})});
    if (r.ok) { $("askText").value = ""; chatBusy = true; }
    else { const why = {429: "Please wait for the earlier questions to be answered.", 503: "Chat is not available yet: the brain must restart with this update.", 400: "That message could not be sent (empty or too long)."}[r.status] || "Could not send (" + r.status + ")."; bubble("note", why); }
  } catch (e) { bubble("note", "Could not reach the dashboard server."); }
  $("askSend").disabled = false; loadChat();
}
$("askForm").addEventListener("submit", e => { e.preventDefault(); ask($("askText").value); });
$("askText").addEventListener("keydown", e => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); ask($("askText").value); } });
for (const q of ["What is the status right now?", "Why has it not traded yet?", "What did Strategy decide last and why?", "How much have the AI calls cost today?"]) {
  const b = el("button", "btn", q); b.type = "button"; b.addEventListener("click", () => ask(q)); $("sugg").appendChild(b);
}

/* ---------- time machine: replay stored history through the strategy, risk rules and costs ---------- */
let tmRun = null, tmProg = 1, tmPlaying = false, tmBusy = false, tmSeen = 0, tmTimer = null, tmInit = false;
const TM_LABELS = {days: {0: "All stored", 7: "Last 7 days", 14: "Last 14 days", 30: "Last 30 days", 60: "Last 60 days"},
  timing: {every_bar: "Checks every minute", live_5min: "Checks every 5 minutes"}, spread: {1: "Spread as recorded", 1.5: "Spread ×1.5 (stress)", 2: "Spread ×2 (stress)"}};
const dayStr = s => new Date(s * 1000).toLocaleDateString([], {day: "numeric", month: "short"});
function fillSelect(id, values, labels, keep) {
  const sel = $(id), cur = keep ? sel.value : null; clear(sel);
  for (const v of values) { const o = el("option", null, labels && labels[v] != null ? labels[v] : String(v)); o.value = String(v); sel.appendChild(o); }
  if (cur != null && [...sel.options].some(o => o.value === cur)) sel.value = cur;
}
function tmParamsText(p) { return (TM_LABELS.days[p.days] || p.days + " days") + " · " + (TM_LABELS.timing[p.timing] || p.timing) + (p.spread_mult && p.spread_mult !== 1 ? " · spread ×" + p.spread_mult : ""); }
function tmCard(box, k, v, cls, sub) { const c = el("div", "tmc"); c.appendChild(el("div", "k", k)); c.appendChild(el("div", "v num " + (cls || ""), v)); if (sub) c.appendChild(el("div", "s", sub)); box.appendChild(c); }
function tmIndex(c, s) { let lo = 0, hi = c.length - 1; while (lo < hi) { const m = (lo + hi + 1) >> 1; if (c[m][0] <= s) lo = m; else hi = m - 1; } return lo; }
function drawTm() {
  const [g, W, H] = setup($("tmChart")), dim = css("--dim"), line = css("--line"), up = css("--up"), down = css("--down"), gold = css("--gold"), info = css("--info");
  const [g2, W2, H2] = setup($("tmEquity"));
  const r = tmRun && tmRun.result;
  if (!r) { g.fillStyle = dim; g.textAlign = "center"; g.fillText("Run the time machine to see how the strategy would have traded", W / 2, H / 2); return; }
  const c = r.candles, n = c.length, padR = 66, padB = 20, cw = W - padR, ch = H - padB - 6, span = r.candle_minutes * 60;
  const t0 = r.range.start_s, t1 = r.range.end_s, tc = t0 + (t1 - t0) * tmProg, shown = Math.max(1, tmIndex(c, tc) + 1);
  let lo = Infinity, hi = -Infinity; for (const k of c) { if (k[3] < lo) lo = k[3]; if (k[2] > hi) hi = k[2]; }
  const pad = (hi - lo) * 0.05 || 1; lo -= pad; hi += pad;
  const bw = cw / n, y = p => 6 + (hi - p) / (hi - lo) * ch, x = i => (i + 0.5) * bw;
  const tx = s => { const i = tmIndex(c, s); return (i + Math.min(1, Math.max(0, (s - c[i][0]) / span))) * bw; };
  g.strokeStyle = line; g.fillStyle = dim; g.textAlign = "left"; g.lineWidth = 1;
  for (let i = 0; i <= 4; i++) { const p = lo + (hi - lo) * i / 4, yy = Math.round(y(p)) + 0.5; g.beginPath(); g.moveTo(0, yy); g.lineTo(cw, yy); g.stroke(); g.fillText(f2(p), cw + 6, yy); }
  g.textAlign = "center"; const every = Math.max(1, Math.round(110 / bw));
  for (let i = n - 1; i >= 0; i -= every) g.fillText(dayStr(c[i][0]), Math.min(Math.max(x(i), 22), cw - 22), H - 9);
  if (bw >= 3) for (let i = 0; i < shown; i++) { const [, o, h, l, cl] = c[i], col = cl >= o ? up : down, xx = Math.round(x(i)) + 0.5; g.strokeStyle = col; g.fillStyle = col; g.beginPath(); g.moveTo(xx, y(h)); g.lineTo(xx, y(l)); g.stroke(); g.fillRect(xx - bw * 0.34, y(Math.max(o, cl)), Math.max(1, bw * 0.68), Math.max(1, Math.abs(y(o) - y(cl)))); }
  else { g.strokeStyle = gold; g.lineWidth = 1.5; g.beginPath(); for (let i = 0; i < shown; i++) i ? g.lineTo(x(i), y(c[i][4])) : g.moveTo(x(i), y(c[i][4])); g.stroke(); g.lineWidth = 1; }
  let wins = 0, losses = 0, net = 0; const many = r.trades.length > 250;
  for (const t of r.trades) {
    if (t.entry_s > tc) break;
    const x1 = tx(t.entry_s), y1 = y(t.entry_price), done = t.exit_s <= tc, col = t.net_pnl > 0 ? up : down;
    if (done) { net += t.net_pnl; t.net_pnl > 0 ? wins++ : losses++; g.strokeStyle = col; g.globalAlpha = many ? 0.55 : 0.9; g.lineWidth = many ? 1 : 2; g.beginPath(); g.moveTo(x1, y1); g.lineTo(tx(t.exit_s), y(t.exit_price)); g.stroke(); g.globalAlpha = 1; g.lineWidth = 1; }
    if (!many || !done) { const d = t.side === "long" ? 1 : -1; g.fillStyle = done ? col : info; g.beginPath(); g.moveTo(x1, y1); g.lineTo(x1 - 4, y1 + 8 * d); g.lineTo(x1 + 4, y1 + 8 * d); g.closePath(); g.fill(); }
  }
  if (tmProg < 1) { const xx = Math.round(tx(tc)) + 0.5; g.strokeStyle = gold; g.setLineDash([4, 3]); g.beginPath(); g.moveTo(xx, 6); g.lineTo(xx, 6 + ch); g.stroke(); g.setLineDash([]); }
  // equity
  const eq = r.equity, e0 = r.params.equity; let elo = e0, ehi = e0; for (const p of eq) { if (p[1] < elo) elo = p[1]; if (p[1] > ehi) ehi = p[1]; }
  const ep = (ehi - elo) * 0.12 || 1; elo -= ep; ehi += ep; const cw2 = W2 - padR, ey = v => 6 + (ehi - v) / (ehi - elo) * (H2 - 12), ex = s => (s - t0) / ((t1 - t0) || 1) * cw2;
  g2.strokeStyle = line; g2.setLineDash([3, 4]); g2.beginPath(); g2.moveTo(0, ey(e0)); g2.lineTo(cw2, ey(e0)); g2.stroke(); g2.setLineDash([]);
  let last = e0, started = false; g2.beginPath();
  for (const p of eq) { if (p[0] > tc) break; started ? g2.lineTo(ex(p[0]), ey(p[1])) : g2.moveTo(ex(p[0]), ey(p[1])); started = true; last = p[1]; }
  g2.strokeStyle = last >= e0 ? up : down; g2.lineWidth = 2; g2.stroke();
  g2.fillStyle = dim; g2.textAlign = "left"; g2.fillText(f2(ehi - ep), cw2 + 6, ey(ehi - ep)); g2.fillText(f2(elo + ep), cw2 + 6, ey(elo + ep));
  $("tmNow").textContent = dayStr(tc) + " " + hm(tc * 1000) + "  ·  " + (wins + losses) + " trades (" + wins + " won, " + losses + " lost)  ·  net " + signed(net) + " USD  ·  equity " + f2(last);
}
function renderTm() {
  const cards = $("tmCards"), tb = $("tmTrades"); clear(cards); clear(tb);
  const run = tmRun, r = run && run.result;
  if (!run) { $("tmHead").textContent = "No run yet."; drawTm(); return; }
  if (run.status === "error") { $("tmHead").textContent = "Run " + run.id + " failed: " + (run.error || "unknown error"); drawTm(); return; }
  if (!r) { $("tmHead").textContent = "Run " + run.id + " is still working…"; drawTm(); return; }
  const m = r.metrics, pos = v => v > 0 ? "up" : v < 0 ? "down" : "";
  $("tmHead").textContent = "Run " + run.id + ": " + r.params.strategy_id + ", " + dayStr(r.range.start_s) + " to " + dayStr(r.range.end_s) + " (" + r.range.bars.toLocaleString() + " one-minute bars), " + tmParamsText(r.params);
  tmCard(cards, "Net result", signed(m.net_pnl) + " USD", pos(m.net_pnl), signed(m.net_return_pct) + "% on " + f2(r.params.equity));
  tmCard(cards, "Gold itself", signed(r.buy_and_hold_pct) + "%", pos(r.buy_and_hold_pct), "price change over the period");
  tmCard(cards, "Trades", String(m.n_trades), "", r.signals_seen + " signals seen");
  tmCard(cards, "Win rate", m.hit_rate != null ? Math.round(m.hit_rate * 100) + "%" : "–", "", m.expectancy_r != null ? "average " + m.expectancy_r.toFixed(2) + " R per trade" : "");
  tmCard(cards, "Profit factor", m.profit_factor != null ? m.profit_factor.toFixed(2) : "–", m.profit_factor >= 1 ? "up" : "down", "above 1.00 means profitable");
  tmCard(cards, "Worst drop", m.max_drawdown_pct != null ? "-" + m.max_drawdown_pct.toFixed(2) + "%" : "–", "down", m.killed ? "drawdown limit stopped the run" : "largest fall from a peak");
  tmCard(cards, "Costs paid", m.total_costs_usd != null ? f2(m.total_costs_usd) + " USD" : "–", "", m.cost_share_of_gross != null ? Math.round(m.cost_share_of_gross * 100) + "% of gross moves" : "spread and slippage");
  const failed = Object.entries(r.gate.checks).filter(([, v]) => !v.ok).map(([k]) => k.replace(/_/g, " "));
  tmCard(cards, "Quality gate", r.gate.passed ? "PASS" : "FAIL", r.gate.passed ? "up" : "down", r.gate.passed ? "all checks passed" : "failed: " + failed.join(", "));
  if (!r.trades.length) tb.appendChild(el("div", "empty", "No trades in this period."));
  else {
    const t = el("table"), h = el("tr"); for (const k of ["Entry", "Side", "Entry price", "Exit price", "R", "Net USD", "Why closed"]) h.appendChild(el("th", null, k)); t.appendChild(h);
    for (const x of r.trades.slice(-150).reverse()) { const row = el("tr");
      row.appendChild(el("td", "num dim", dayStr(x.entry_s) + " " + hm(x.entry_s * 1000))); const sd = el("td"); sd.appendChild(el("span", "tag " + (x.side === "long" ? "long" : "short"), x.side)); row.appendChild(sd);
      row.appendChild(el("td", "num", f2(x.entry_price))); row.appendChild(el("td", "num", f2(x.exit_price))); row.appendChild(el("td", "num", x.r_multiple.toFixed(2)));
      row.appendChild(el("td", "num " + (x.net_pnl > 0 ? "up" : "down"), signed(x.net_pnl))); row.appendChild(el("td", "dim", x.exit_reason)); t.appendChild(row); }
    tb.appendChild(t); if (r.trades.length > 150) tb.appendChild(el("div", "empty", "Showing the last 150 of " + r.trades.length + " trades."));
  }
  drawTm();
}
function tmPlay() {
  if (!tmRun || !tmRun.result || tmPlaying) return;
  tmPlaying = true; $("tmPlay").disabled = true; const t0 = nowT(), dur = calm ? 1 : 14000;
  const step = () => { tmProg = Math.min(1, (nowT() - t0) / dur); drawTm(); if (tmProg < 1) requestAnimationFrame(step); else { tmPlaying = false; $("tmPlay").disabled = false; } };
  tmProg = 0; requestAnimationFrame(step);
}
async function tmOpen(id, play) { try { tmRun = await get("/api/timemachine?id=" + id); tmProg = 1; renderTm(); if (play) tmPlay(); } catch (e) { /* keep the previous run on screen */ } }
async function loadTm() {
  clearTimeout(tmTimer);
  try {
    const L = await get("/api/timemachine");
    if (!tmInit) { fillSelect("tmDays", L.choices.days, TM_LABELS.days); $("tmDays").value = "60"; fillSelect("tmStrategy", L.strategies); fillSelect("tmTiming", L.choices.timing, TM_LABELS.timing); fillSelect("tmSpread", L.choices.spread, TM_LABELS.spread); tmInit = true; }
    const wasBusy = tmBusy; tmBusy = L.busy || L.runs.some(r => r.status === "running");
    $("tmRun").disabled = tmBusy || !L.available; $("tmState").textContent = tmBusy ? "replaying history… (about 20 seconds)" : L.available ? "" : "not available in this mode";
    const hist = $("tmHist"); clear(hist);
    for (const r of L.runs.filter(r => r.status === "done").slice(0, 8)) {
      const b = el("button", "btn" + (tmRun && tmRun.id === r.id ? " on" : ""), "#" + r.id + "  " + (TM_LABELS.days[r.params.days] || "") + ", " + (r.params.timing === "live_5min" ? "5 min" : "1 min") + ": " + signed(r.net_pnl) + " (" + r.n_trades + " trades)");
      b.type = "button"; b.addEventListener("click", () => tmOpen(r.id, false)); hist.appendChild(b);
    }
    const newest = L.runs.find(r => r.status !== "running");
    if (newest && newest.id > tmSeen) { const fresh = tmSeen > 0 && wasBusy; tmSeen = newest.id; if (fresh || !tmRun) tmOpen(newest.id, fresh); }
    else if (!L.runs.length && !tmRun) renderTm();
  } catch (e) { /* the banner covers a dead server */ }
  tmTimer = setTimeout(loadTm, tmBusy ? 1500 : 20000);
}
$("tmRun").addEventListener("click", async () => {
  $("tmRun").disabled = true;
  const body = {days: Number($("tmDays").value), strategy_id: $("tmStrategy").value || null, timing: $("tmTiming").value, spread_mult: Number($("tmSpread").value)};
  try {
    const r = await fetch("/api/timemachine", {method: "POST", headers: {"Content-Type": "application/json", "X-Dashboard": "1"}, body: JSON.stringify(body)});
    $("tmState").textContent = r.ok ? "starting…" : r.status === 429 ? "a run is already in progress" : "could not start (" + r.status + ")";
    if (r.ok) { tmBusy = true; if (!tmSeen) tmSeen = 0.5; }
  } catch (e) { $("tmState").textContent = "could not reach the dashboard server"; }
  loadTm();
});
$("tmPlay").addEventListener("click", tmPlay);

const chart = $("chart");
chart.addEventListener("mousemove", e => { hoverX = e.offsetX; drawChart(); });
chart.addEventListener("mouseleave", () => { hoverX = null; drawChart(); });
window.addEventListener("resize", () => { drawChart(); drawEquity(); stageDirty = true; drawTm(); });
buildTf(); loadSnap(); loadBars(); loadLive(); loadChat(); loadTm(); requestAnimationFrame(frame);
setInterval(loadSnap, 5000); setInterval(loadBars, 15000); setInterval(loadLive, 1000);
