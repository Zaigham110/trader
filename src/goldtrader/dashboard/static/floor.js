// Trading floor (D-099, D-100): the team as an office you can watch, live. Reads /api/floor every
// second and a half and /api/bars every few seconds. Read-only: this page sends only GET requests.
// What a figure does in the picture is what that member of the team is doing in fact.
"use strict";
(function () {
  const $ = id => document.getElementById(id);
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const f2 = x => x == null ? "–" : Number(x).toLocaleString("en-US", {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const signed = x => (x > 0 ? "+" : x < 0 ? "−" : "") + f2(Math.abs(x));
  const TZ_S = -new Date().getTimezoneOffset() * 60;
  const clock = ms => new Date(ms).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", second: "2-digit"});
  const calm = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
  const KIND = {wake: "WOKEN", look: "LOOKING", alarm: "ALARM", note: "NOTE", decision: "DECISION", order: "ORDER", sleep: "RESTING", meeting: "MEETING"};
  const WHO = {head_trader: "Head trader", head_trader_chair: "Head trader", researcher: "Researcher", coach: "Coach", review: "Reviewer",
               research: "News desk", gateway: "Risk desk", brain: "Floor manager", nightly_review: "Night analyst", strategy_ideas: "Idea desk",
               daily_brief: "Briefing", chat: "Assistant"};
  const SPEAK_MS = 9000;  // how long a line said at the meeting stays over a desk
  const W = 1240, H = 792, ASLEEP_MS = 30 * 60000;

  function ago(ms, now) {
    if (!ms) return "never";
    const s = Math.max(0, Math.round((now - ms) / 1000));
    if (s < 60) return s + " s ago";
    if (s < 3600) return Math.round(s / 60) + " min ago";
    if (s < 86400) return Math.round(s / 3600) + " h ago";
    return Math.round(s / 86400) + " d ago";
  }
  function mmss(ms) {
    const s = Math.max(0, Math.round(ms / 1000)), m = Math.floor(s / 60);
    return m >= 60 ? Math.floor(m / 60) + " h " + String(m % 60).padStart(2, "0") + " min" : m + ":" + String(s % 60).padStart(2, "0");
  }

  const S = {lastId: 0, bid: null, minutes: 1, noteKind: "all", data: null, skew: 0, decisionAt: null, ch: null, series: null,
             lines: [], levels: [], key: "", fails: 0, runActivity: "", saidAt: 0, saidText: "", deskSaid: {}, spoke: {}, sel: null, st: {}};

  // ================================================================== the office
  // where everyone sits: [key, x (centre), y (top), kind, shirt, hair]; positions are on the floor
  const SEATS = [
    ["head_trader", 620, 20, "boss", "#2f3a52", "#2b2118"],
    ["research", 110, 40, "ai", "#3f7fbf", "#5a3a1e"],
    ["review", 290, 40, "ai", "#8b5fbf", "#1d1a17"],
    ["strategy_ideas", 950, 40, "old", "#6f7785", "#444"],
    ["daily_brief", 1125, 40, "ai", "#3fa58b", "#2b2118"],
    ["nightly_review", 110, 198, "old", "#6f7785", "#444"],
    ["chat", 290, 198, "ai", "#bf5f7f", "#7a5a3a"],
    ["researcher", 950, 198, "ai", "#5f9f4f", "#3a2a1a"],
    ["coach", 1125, 198, "ai", "#b5524b", "#1d1a17"],
    ["signals", 110, 364, "bot", "", ""],
    ["brain", 290, 364, "bot", "", ""],
    ["strategy", 450, 364, "old", "#6f7785", "#444"],
    ["risk_advisor", 800, 364, "old", "#6f7785", "#444"],
    ["gateway", 1010, 364, "bot guard", "", ""],
  ];
  function seat(key) { return SEATS.find(s => s[0] === key); }
  function buildOffice() {
    const g = $("ground");
    for (const [key, x, y, kind, shirt, hair] of SEATS) {
      const st = el("div", "st " + (kind === "old" ? "" : kind));
      st.dataset.k = key; st.tabIndex = 0; st.setAttribute("role", "button");
      st.style.left = x + "px"; st.style.top = y + "px";
      st.appendChild(el("div", "say")).hidden = true;
      st.appendChild(el("div", "chair"));
      const ch = el("div", "char" + (kind.startsWith("bot") ? " bot" : ""));
      if (shirt) ch.style.setProperty("--c", shirt);
      if (hair) ch.style.setProperty("--hair", hair);
      const zz = el("div", "zz"); for (const z of "zzz") zz.appendChild(el("b", null, z));
      const hd = el("div", "hd"); hd.appendChild(el("i", "eye l")); hd.appendChild(el("i", "eye r"));
      ch.appendChild(zz); ch.appendChild(hd); ch.appendChild(el("div", "bd")); ch.appendChild(el("div", "arm l")); ch.appendChild(el("div", "arm r"));
      st.appendChild(ch);
      const dk = el("div", "dk"); dk.appendChild(el("div", "mon")); dk.appendChild(el("div", "kb")); dk.appendChild(el("div", "mug"));
      if (kind === "boss") { dk.appendChild(el("div", "mon mon2")); dk.appendChild(el("div", "timer")); }
      st.appendChild(dk);
      const pl = el("div", "plate"); pl.appendChild(el("b")); pl.appendChild(el("small")); pl.appendChild(el("i", "lamp"));
      st.appendChild(pl);
      st.addEventListener("click", () => select(key));
      st.addEventListener("keydown", e => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); select(key); } });
      g.appendChild(st);
      S.st[key] = st;
    }
  }
  function fit() {  // the office is drawn at 1240 x 792 and scaled to the window
    const wrap = $("scene-wrap"), scene = $("scene");
    let sizer = wrap.querySelector(".sizer");
    if (!sizer) { sizer = el("div", "sizer"); wrap.insertBefore(sizer, scene); wrap.style.position = "relative"; scene.style.position = "absolute"; scene.style.left = "0"; scene.style.top = "0"; }
    const fitS = wrap.clientWidth / W, s = Math.max(0.55, Math.min(2, fitS));
    scene.style.setProperty("--s", s.toFixed(5));
    wrap.style.overflowX = s > fitS ? "auto" : "hidden";  // only a phone has to scroll sideways
    sizer.style.width = Math.floor(W * s) + "px"; sizer.style.height = Math.round(H * s) + "px";
    // on a wide screen the mind and the log stand beside the office, as tall as it is
    $("rail").style.height = matchMedia("(min-width:1500px)").matches ? Math.round(H * s) + 2 + "px" : "";
  }
  function setStation(key, state, name, small, bubble, info) {
    const st = S.st[key]; if (!st) return;
    const base = st.className.split(" ").filter(c => !["idle", "working", "asleep", "off", "dead", "sel"].includes(c)).join(" ");
    st.className = base + " " + state + (S.sel === key ? " sel" : "");
    st.querySelector(".plate b").textContent = name;
    st.querySelector(".plate small").textContent = small;
    const say = st.querySelector(".say");
    if (bubble) { if (say.textContent !== bubble) say.textContent = bubble; say.hidden = false; } else say.hidden = true;
    st.dataset.info = JSON.stringify(info);
    st.setAttribute("aria-label", name + ": " + small);
  }
  function office(d) {
    const now = d.now_ms, h = d.head;
    // the Head trader
    let small, bubble = "";
    if (h.working) { small = "working"; bubble = S.runActivity || "Looking at the market"; }
    else if (!h.on) small = h.last_ms ? "off duty" : "not started";
    else {
      const left = h.next_wake_ms ? h.next_wake_ms - now : null;
      const shut = d.tick && String(d.tick.session || "").toUpperCase() === "CLOSED";
      small = shut ? "market closed" : left == null ? "resting" : left > 0 ? "next look in " + mmss(left) : "about to look";
      if (Date.now() - S.saidAt < 14000) bubble = S.saidText;
      const span = h.next_wake_ms ? Math.max(1, h.next_wake_ms - (h.last_ms || now)) : 1;
      S.st.head_trader.querySelector(".timer").style.setProperty("--p", left == null ? "0%" : Math.max(0, Math.min(100, 100 - left / span * 100)).toFixed(1) + "%");
    }
    bubble = spoke("head_trader") || bubble;
    setStation("head_trader", h.working ? "working" : h.on ? "idle" : "asleep", "Head trader", small, bubble,
               {name: "Head trader", role: "Decides entries, exits and stop moves itself. Looks with tools, sets its own alarms, writes its own notes.",
                last: h.decision ? h.decision.thesis : "", when: h.last_ms});
    for (const a of d.desks) {
      const asleep = !a.working && (!a.last_ms || now - a.last_ms > ASLEEP_MS);
      setStation(a.key, a.working ? "working" : asleep ? "asleep" : "idle", a.name,
                 a.working ? "working" : a.last_ms ? "worked " + ago(a.last_ms, now) : "has not worked yet", spoke(a.key) || (a.working ? (S.deskSaid[a.key] || "Working…") : ""),
                 {name: a.name, role: a.role, last: a.text, when: a.last_ms, runs: a.runs_today, cost: a.cost_today});
    }
    for (const c of d.code)
      setStation(c.key, c.alive ? "idle" : "dead", c.name, c.alive ? "running" : "NOT running", c.alive ? spoke(c.key) : "Not answering!",
                 {name: c.name, role: c.role, last: c.alive ? "Running. Last heartbeat " + ago(c.last_ms, now) + "." : "Not running. Last seen " + ago(c.last_ms, now) + ".", when: c.last_ms});
    for (const a of d.stood_down)
      setStation(a.key, a.working ? "working" : a.stood_down ? "off" : "idle", a.name, a.stood_down ? "stood down" : "worked " + ago(a.last_ms, now), "",
                 {name: a.name, role: a.role + ". Stood down: the Head trader decides now.", last: "", when: a.last_ms});
    for (const a of d.next_hires)
      setStation("next-" + a.name, "vacant", a.name, "not hired yet", "", {name: a.name + " (vacant desk)", role: a.role, last: "", when: null});
    if (S.sel) who();
  }
  function spoke(key) {  // what this desk said at the floor meeting a moment ago
    const s = S.spoke[key]; return s && Date.now() - s.at < SPEAK_MS ? s.text : "";
  }
  function meeting(d) {
    const m = d.meeting || {}, last = (d.meetings || [])[0];
    $("meeting").classList.toggle("on", !!m.running);
    $("mt-title").textContent = m.running ? "Floor meeting in progress" : "Meeting table";
    $("mt-sub").textContent = m.running ? m.kind + ", started " + ago(m.started_ms, d.now_ms)
      : last ? "last meeting " + ago(last.finished_ms || last.started_ms, d.now_ms) : "no meeting held yet";
  }
  function select(key) {
    if (S.sel && S.st[S.sel]) S.st[S.sel].classList.remove("sel");
    S.sel = key; S.st[key].classList.add("sel"); who();
  }
  function who() {
    const st = S.st[S.sel]; if (!st || !st.dataset.info) return;
    const i = JSON.parse(st.dataset.info), now = S.data ? S.data.now_ms : Date.now();
    $("who-name").textContent = i.name;
    $("who-role").textContent = i.role;
    $("who-when").textContent = i.when ? "last active " + ago(i.when, now) : "";
    $("who-last").textContent = (i.last ? "Last: " + i.last : "") + (i.runs != null ? (i.last ? "  ·  " : "") + i.runs + " runs today, $" + Number(i.cost || 0).toFixed(2) : "");
    const sc = S.data && S.data.scores ? S.data.scores[S.sel] : null, gd = S.data && S.data.guidance ? S.data.guidance[S.sel] : null;
    $("who-score").textContent = sc ? "Coach: " + sc.score + "/5. " + sc.why : "";
    $("who-guide").textContent = gd ? "Told by the Head trader: " + gd.text : "";
  }
  // things that travel across the room, so you can see where a decision goes
  function centre(key) { const s = seat(key); return [s[1], s[2] + 70]; }
  function fly(cls, points, ms, done) {
    if (calm()) { if (done) done(); return; }
    const p = el("div", "packet " + cls); $("ground").appendChild(p);
    const frames = points.map(([x, y]) => ({left: x + "px", top: y + "px"}));
    const a = p.animate(frames, {duration: ms, easing: "ease-in-out", fill: "forwards"});
    a.onfinish = () => { p.remove(); if (done) done(); };
  }
  function act(a) {
    const from = centre("head_trader");
    if (a.kind === "order") {
      const ok = / executed/.test(a.text), risk = centre("gateway"), door = $("door");
      fly("order", [from, risk, ok ? [1198, 460] : risk], 2200, () => {
        door.classList.add(ok ? "ok" : "no"); if (ok) door.classList.add("open");
        setTimeout(() => door.classList.remove("ok", "no", "open"), 2600);
      });
    } else if (a.kind === "note") {
      fly("", [from, [467, 30]], 1300, () => { const s = $("shelf"); s.classList.remove("got"); void s.offsetWidth; s.classList.add("got"); });
    } else if (a.kind === "alarm") {
      fly("bell", [from, [620, -70]], 1100);
    }
  }

  // ================================================================== wall boards
  function ticker(d) {
    const t = d.tick, live = $("live");
    live.className = "live " + (t ? "on" : "off");
    $("live-t").textContent = t ? "live" : "no price feed";
    $("t-cost").textContent = "$" + Number(d.ai_cost_today).toFixed(2);
    if (!t) return;
    const bid = $("t-bid");
    if (S.bid != null && t.bid != null && t.bid !== S.bid) {
      bid.classList.remove("up", "down"); void bid.offsetWidth;
      bid.classList.add(t.bid > S.bid ? "up" : "down");
      setTimeout(() => bid.classList.remove("up", "down"), 60);
    }
    S.bid = t.bid;
    bid.textContent = f2(t.bid);
    $("t-spread").textContent = t.spread_pips == null ? "–" : Math.round(t.spread_pips) + " pips";
    $("t-session").textContent = t.kill_switch ? "kill switch on" : t.paused ? "paused" : String(t.session || "").toLowerCase();
    $("t-equity").textContent = f2(t.equity);
    const day = $("t-day");
    day.textContent = signed(t.day_pnl);
    day.className = t.day_pnl > 0 ? "pos" : t.day_pnl < 0 ? "neg" : "";
  }
  function tape(d) {  // the strip along the wall
    const t = d.tick, h = d.head, items = [];
    if (t && t.bid != null) {
      items.push(["XAUUSD " + f2(t.bid), S.tapeBid == null || t.bid === S.tapeBid ? "" : t.bid > S.tapeBid ? "up" : "dn"]);
      S.tapeBid = t.bid;
      if (t.spread_pips != null) items.push(["SPREAD " + Math.round(t.spread_pips) + " PIPS", ""]);
      items.push(["MARKET " + String(t.session || "").replace("_", " "), ""]);
      items.push(["EQUITY " + f2(t.equity), ""]);
      items.push(["TODAY " + signed(t.day_pnl), t.day_pnl > 0 ? "up" : t.day_pnl < 0 ? "dn" : ""]);
    }
    if (h.decision) items.push(["HEAD TRADER: " + (h.decision.action === "enter" ? "ENTER " + h.decision.side : h.decision.action.replace("_", " ")).toUpperCase(), ""]);
    items.push(["LOOKS TODAY " + h.runs_today, ""]);
    items.push(["OPEN POSITIONS " + d.positions.length, ""]);
    for (const r of (d.scoreboard ? d.scoreboard.rows : [])) items.push([r.name.toUpperCase() + " " + (r.net_usd > 0 ? "+" : r.net_usd < 0 ? "−" : "") + "$" + f2(Math.abs(r.net_usd)), r.net_usd > 0 ? "up" : r.net_usd < 0 ? "dn" : ""]);
    items.push(["AI COST TODAY $" + Number(d.ai_cost_today).toFixed(2), ""]);
    const key = items.map(i => i.join("/")).join("|");
    if (key === S.tapeKey) return;
    S.tapeKey = key;
    for (const id of ["tape-a", "tape-b"]) {  // twice, so the strip can run round without a gap
      const host = $(id); host.textContent = "";
      for (const [text, cls] of items) host.appendChild(el("i", cls || null, text));
    }
  }
  function score(d) {
    const sb = d.scoreboard, host = $("score");
    if (!sb || !sb.rows.length) { host.textContent = ""; host.appendChild(el("p", "empty", "Starts with the Head trader's first decision.")); return; }
    $("score-since").textContent = "since " + new Date(sb.since_ms).toLocaleString([], {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"});
    const top = Math.max(1, ...sb.rows.map(r => Math.abs(r.net_usd)));
    const best = Math.max(...sb.rows.map(r => r.net_usd));
    for (const r of sb.rows) {
      let n = host.querySelector('[data-n="' + r.name + '"]');
      if (!n) {
        n = el("div", "sc-row"); n.dataset.n = r.name;
        const t = el("div", "sc-top"); t.appendChild(el("span", "sc-name", r.name)); t.appendChild(el("span", "sc-val"));
        n.appendChild(t); n.appendChild(el("div", "sc-what"));
        const bar = el("div", "sc-bar"); bar.appendChild(el("i")); n.appendChild(bar);
        host.appendChild(n);
      }
      n.classList.toggle("lead", r.net_usd === best && best > 0);
      const v = n.querySelector(".sc-val");
      v.textContent = (r.net_usd > 0 ? "+" : r.net_usd < 0 ? "−" : "") + "$" + f2(Math.abs(r.net_usd));
      v.className = "sc-val " + (r.net_usd > 0 ? "pos" : r.net_usd < 0 ? "neg" : "");
      const what = n.querySelector(".sc-what");
      what.textContent = r.trades ? r.trades + " trades, " + r.won + " won, " + (r.total_r > 0 ? "+" : "") + r.total_r.toFixed(1) + " R" : r.name === "Doing nothing" ? r.what : "no closed trades yet";
      what.title = r.what;
      const fill = n.querySelector(".sc-bar i"), w = Math.abs(r.net_usd) / top * 50;
      fill.className = r.net_usd >= 0 ? "pos" : "neg";
      fill.style.width = w.toFixed(1) + "%";
      fill.style.left = (r.net_usd >= 0 ? 50 : 50 - w).toFixed(1) + "%";
    }
  }

  // ================================================================== the Head trader's mind
  function head(d) {
    const h = d.head, box = $("head"), now = d.now_ms;
    box.classList.toggle("working", !!h.working);
    const state = $("h-state");
    if (h.working) state.textContent = "Working";
    else if (!h.on) state.textContent = h.last_ms ? "Off duty. Last seen " + ago(h.last_ms, now) : "Not started yet";
    else if (d.tick && String(d.tick.session || "").toUpperCase() === "CLOSED") state.textContent = "The market is closed. It looks again when it opens.";
    else if (h.next_wake_ms) { const left = h.next_wake_ms - now; state.textContent = left > 0 ? "Resting. Next look in " + mmss(left) + (h.alarms.length ? ", or sooner if an alarm fires" : "") : "About to look"; }
    else state.textContent = "Resting";
    $("h-now").hidden = !h.working;
    if (h.working) $("h-now-t").textContent = S.runActivity || "Looking at the market";
    const dec = h.decision, bub = $("h-bubble");
    bub.hidden = !dec;
    if (dec) {
      const pill = $("h-action");
      pill.textContent = (dec.action === "enter" ? "enter " + dec.side : dec.action.replace("_", " ")).toUpperCase();
      pill.className = "pill " + (dec.action === "enter" ? dec.side : dec.action);
      $("h-when").textContent = "decided " + ago(dec.created_ms, now);
      $("h-conf").textContent = dec.confidence == null ? "" : "sure: " + Math.round(dec.confidence * 100) + "%";
      if (S.decisionAt !== dec.created_ms) {
        if (S.decisionAt !== null) { bub.classList.remove("fresh"); void bub.offsetWidth; bub.classList.add("fresh"); type($("h-thesis"), dec.thesis || ""); }
        else $("h-thesis").textContent = dec.thesis || "";
        S.decisionAt = dec.created_ms;
      }
      $("h-inval").textContent = dec.invalidation ? "Would change its mind: " + dec.invalidation : "";
      const out = $("h-outcome"), refused = dec.gate_status === "gated" && dec.gate_reason !== "wait";
      out.className = "outcome" + (refused || (dec.gate_status === "sent" && dec.gate_reason !== "executed") ? " bad" : "");
      out.textContent = dec.action === "wait" ? "" : refused ? "Refused by the limits: " + dec.gate_reason : dec.gate_status === "sent" ? "Order " + dec.gate_reason : "";
    }
    const r = h.record, rec = $("h-record");
    rec.textContent = "";
    for (const [k, v, cls] of [["Trades", r.trades + (r.trades ? " (" + r.won + " won)" : ""), ""],
                               ["Result", (r.net_usd > 0 ? "+" : r.net_usd < 0 ? "−" : "") + "$" + f2(Math.abs(r.net_usd)), r.net_usd > 0 ? "pos" : r.net_usd < 0 ? "neg" : ""],
                               ["Looks today", String(h.runs_today), ""], ["Cost today", "$" + Number(h.cost_today).toFixed(2), ""]]) {
      const w = el("div"); w.appendChild(el("dt", null, k)); w.appendChild(el("dd", cls, v)); rec.appendChild(w);
    }
  }
  let typing = 0, typed = null;
  function type(node, text) {
    if (typed && typed.node !== node) typed.node.textContent = typed.text;  // a line cut short by a newer one keeps its full text
    const mine = ++typing; typed = {node, text}; node.textContent = "";
    if (calm()) { node.textContent = text; return; }
    let i = 0;
    (function step() { if (mine !== typing) return; i = Math.min(text.length, i + 3); node.textContent = text.slice(0, i); if (i < text.length) setTimeout(step, 16); })();
  }

  // ================================================================== alarms, notes, trades
  function alarms(d) {
    const host = $("alarms"), list = d.head.alarms, bid = d.tick ? d.tick.bid : null, now = d.now_ms;
    $("alarm-n").textContent = list.length ? list.length + " set" : "";
    const key = list.map(a => a.id).join(",");
    if (host.dataset.key !== key) {
      const first = host.dataset.key === undefined, had = new Set((host.dataset.key || "").split(","));
      host.textContent = "";
      if (!list.length) host.appendChild(el("p", "empty", "None set. The Head trader sets these itself, at the prices or times it wants to be woken."));
      for (const a of list) {
        const n = el("div", "alarm" + (!first && !had.has(String(a.id)) ? " fresh" : "")), top = el("div", "a-top");
        n.dataset.id = a.id;
        top.appendChild(el("span", "a-title")); top.appendChild(el("span", "a-dist"));
        n.appendChild(top); n.appendChild(el("p", "a-why", a.reason));
        const bar = el("div", "a-bar"); bar.appendChild(el("i")); n.appendChild(bar);
        host.appendChild(n);
      }
      host.dataset.key = key;
    }
    for (const a of list) {
      const n = host.querySelector('[data-id="' + a.id + '"]');
      if (!n) continue;
      let title, dist, pct = 0, near = false;
      if (a.kind === "time") {
        const left = a.value - now, span = Math.max(1, a.value - a.created_ms);
        title = "At " + clock(a.value); dist = left > 0 ? "in " + mmss(left) : "now"; pct = 100 - left / span * 100;
      } else {
        const gap = bid == null ? null : (a.kind === "price_above" ? a.value - bid : bid - a.value);
        title = (a.kind === "price_above" ? "Above " : "Below ") + f2(a.value);
        dist = gap == null ? "" : gap > 0 ? "$" + f2(gap) + " away" : "reached";
        pct = gap == null ? 0 : 100 - Math.min(100, gap / 20 * 100);
        near = gap != null && gap < 2;
      }
      n.classList.toggle("near", near);
      n.querySelector(".a-title").textContent = title;
      n.querySelector(".a-dist").textContent = dist;
      n.querySelector(".a-bar i").style.width = Math.max(3, Math.min(100, pct)).toFixed(0) + "%";
    }
  }
  function notes(d) {
    const host = $("notes"), list = d.head.notes.filter(n => S.noteKind === "all" || n.kind === S.noteKind);
    const tested = S.noteKind === "all" || S.noteKind === "skill" ? (d.skills || []) : [];
    const key = S.noteKind + ":" + tested.map(k => "s" + k.id).join(",") + ":" + list.map(n => n.id).join(",");
    if (host.dataset.key === key) return;
    host.dataset.key = key; host.textContent = "";
    if (!list.length && !tested.length) { host.appendChild(el("p", "empty", "Empty so far. Plans, lessons and skills appear here as the Head trader writes them for itself; skills the Researcher tested come first.")); return; }
    const when = ms => new Date(ms).toLocaleString([], {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"});
    const nums = (label, e) => label + ": " + (e && e.n != null ? Number(e.n).toLocaleString("en-US") + " trades, " + (e.mean_r > 0 ? "+" : e.mean_r < 0 ? "−" : "") + Math.abs(Number(e.mean_r || 0)).toFixed(2) + " R" : "no numbers");
    for (const k of tested) {  // skills with a test behind them come first
      const c = el("div", "note skill tested");
      c.appendChild(el("span", "note-k", "skill")); c.appendChild(el("span", "note-tested", "tested"));
      const p = el("p"); p.appendChild(el("b", null, k.name + ": ")); p.appendChild(document.createTextNode(k.text)); c.appendChild(p);
      c.appendChild(el("small", "note-num", nums(k.discovery && k.discovery.days ? k.discovery.days + " days" : "history", k.discovery) + " · " + nums("unseen years", k.unseen)));
      c.appendChild(el("time", null, when(k.created_ms)));
      host.appendChild(c);
    }
    for (const n of list) {
      const c = el("div", "note " + n.kind);
      c.appendChild(el("span", "note-k", n.kind)); c.appendChild(el("p", null, n.text));
      c.appendChild(el("time", null, when(n.created_ms)));
      host.appendChild(c);
    }
  }
  function meetings(d) {  // the latest meeting open, older ones as one line each
    const host = $("meetings"), list = d.meetings || [];
    const key = list.map(m => m.id + m.status).join(",");
    if (host.dataset.key === key) return;
    host.dataset.key = key; host.textContent = "";
    $("mtg-n").textContent = list.length ? (d.meetings_held || list.length) + " held" : "";
    if (!list.length) { host.appendChild(el("p", "empty", "None held yet. Each evening the desks report, the Coach scores every agent and the Head trader decides.")); return; }
    const when = ms => new Date(ms).toLocaleString([], {day: "numeric", month: "short", hour: "2-digit", minute: "2-digit"});
    const who = k => WHO[k] || k;
    const line = (cls, head, text) => { const p = el("p", cls); p.appendChild(el("b", null, head)); p.appendChild(document.createTextNode(text)); return p; };
    const m = list[0], box = el("div", "mtg " + m.status);
    const top = el("div", "mtg-top"); top.appendChild(el("span", "note-k", m.kind)); top.appendChild(el("time", null, when(m.finished_ms || m.started_ms) + (m.cost_usd ? " · $" + Number(m.cost_usd).toFixed(2) : "")));
    box.appendChild(top);
    if (m.reason) box.appendChild(line("mtg-why", "Called because: ", m.reason));
    box.appendChild(el("p", "mtg-sum", m.summary || (m.status === "failed" ? "The meeting did not finish." : "")));
    const dec = m.decisions || {}, off = dec.plan && !dec.applied;  // decided, but nothing was written
    if (dec.plan) box.appendChild(line("mtg-plan" + (off ? " not" : ""), off ? "Plan (not applied): " : "Plan: ", dec.plan));
    for (const s of m.scores || []) box.appendChild(line("mtg-score s" + s.score, who(s.agent) + " " + s.score + "/5: ", s.why || ""));
    for (const g of dec.guidance || []) box.appendChild(line("mtg-guide" + (g.applied ? "" : " not"), "To " + who(g.agent) + (g.applied ? ": " : " (not applied): "), g.text || ""));
    for (const q of dec.questions || []) box.appendChild(line("mtg-guide" + (q.asked ? "" : " not"), q.asked ? "Asked the Researcher: " : "Not asked (" + (q.why || "nothing was applied") + "): ", q.text || ""));
    if (dec.notes_retired || dec.skills_retired) box.appendChild(line("mtg-rep", "Retired: ", (dec.notes_retired || 0) + " note(s), " + (dec.skills_retired || 0) + " skill(s)"));
    for (const r of m.reports || []) box.appendChild(line("mtg-rep", who(r.agent) + ": ", (r.said || "") + (r.suggestion ? " Suggestion: " + r.suggestion : "")));
    host.appendChild(box);
    for (const o of list.slice(1)) host.appendChild(line("mtg-old" + (o.status === "failed" ? " bad" : ""), o.kind + ", " + when(o.finished_ms || o.started_ms) + (o.status === "failed" ? " (did not finish): " : ": "), o.summary || o.status));
  }
  function trades(d) {
    const host = $("trades"), key = d.trades.map(t => t.exit_ms).join(",");
    if (host.dataset.key === key) return;
    host.dataset.key = key; host.textContent = "";
    if (!d.trades.length) { host.appendChild(el("p", "empty", "No closed trades yet.")); return; }
    for (const t of d.trades) {
      const c = el("div", "trade " + (t.net_pnl > 0 ? "win" : "loss"));
      c.appendChild(el("b", t.net_pnl > 0 ? "pos" : "neg", (t.net_pnl > 0 ? "+" : "−") + "$" + f2(Math.abs(t.net_pnl))));
      c.appendChild(el("small", null, t.side + ", ended by " + (t.exit_reason || "?") + ", " + ago(t.exit_ms, d.now_ms)));
      c.appendChild(el("small", null, "by " + (t.bundle_id === "head_trader" ? "the Head trader" : t.bundle_id)));
      host.appendChild(c);
    }
  }

  // ================================================================== floor log
  function feed(d, first) {
    const host = $("feed");
    for (const a of d.activity) {
      if (a.id <= S.lastId) continue;
      S.lastId = a.id;
      const li = el("li", "ev k-" + a.kind + (first ? "" : " new"));
      li.appendChild(el("span", "ev-k", KIND[a.kind] || a.kind.toUpperCase()));
      const text = el("span", "ev-t"); li.appendChild(text);
      const mine = !a.agent || a.agent === "head_trader";  // only its lines move the Head trader's desk
      li.appendChild(el("span", "ev-w", clock(a.at_ms) + " · " + (WHO[a.agent] || a.agent || "Head trader")));
      host.insertBefore(li, host.firstChild);
      if (first) text.textContent = a.text;
      else { type(text, a.text); if (mine) { watch(a); act(a); S.saidAt = Date.now(); S.saidText = a.text; } }
      if (a.kind === "meeting") { if (!first) S.spoke[a.agent === "head_trader_chair" ? "head_trader" : a.agent] = {text: a.text, at: Date.now()}; }
      else if (!mine) S.deskSaid[a.agent] = a.text;
      else if (a.kind !== "sleep") S.runActivity = a.text;
      while (host.children.length > 150) host.removeChild(host.lastChild);
    }
    $("feed-empty").hidden = host.children.length > 0;
    $("log-n").textContent = host.children.length ? host.children.length + " lines" : "";
  }
  function watch(a) {  // when it studies a candle size the wall screen can show, point at it
    const m = /(\d+)-(minute|hour) candles/.exec(a.text);
    if (!m) return;
    const mins = m[2] === "hour" ? Number(m[1]) * 60 : Number(m[1]);
    const b = document.querySelector('#tf button[data-m="' + mins + '"]');
    if (b) { b.classList.remove("flash"); void b.offsetWidth; b.classList.add("flash"); }
  }

  // ================================================================== the wall screen
  function chartColors() {
    return {layout: {background: {type: "solid", color: "transparent"}, textColor: css("--dim"), attributionLogo: false, fontFamily: css("--sans"), fontSize: 11},
            grid: {vertLines: {color: css("--grid")}, horzLines: {color: css("--grid")}},
            rightPriceScale: {borderColor: css("--line")}, timeScale: {borderColor: css("--line"), timeVisible: true, secondsVisible: false}};
  }
  function initChart() {
    if (!window.LightweightCharts) { $("chart").appendChild(el("p", "empty", "The chart library did not load.")); return; }
    S.ch = LightweightCharts.createChart($("chart"), Object.assign({autoSize: true, handleScroll: false, handleScale: false, crosshair: {mode: 0}}, chartColors()));
    const u = css("--up"), dn = css("--down");
    S.series = S.ch.addSeries(LightweightCharts.CandlestickSeries, {upColor: u, downColor: dn, borderUpColor: u, borderDownColor: dn, wickUpColor: u, wickDownColor: dn,
      priceLineVisible: true, lastValueVisible: true, priceLineStyle: 2, priceLineWidth: 1,
      autoscaleInfoProvider: base => { const r = base(); if (!r || !r.priceRange || !S.levels.length) return r;
        return Object.assign({}, r, {priceRange: {minValue: Math.min(r.priceRange.minValue, ...S.levels), maxValue: Math.max(r.priceRange.maxValue, ...S.levels)}}); }});
  }
  async function bars() {
    if (!S.series) return;
    try {
      const r = await fetch("/api/bars?minutes=" + S.minutes + "&limit=300", {cache: "no-store"});
      if (!r.ok) return;
      const c = (await r.json()).candles;
      if (!c.length) return;
      S.candles = c;
      const key = S.minutes + ":" + c[0][0] + ":" + c.length;
      if (key !== S.key) {
        S.series.setData(c.map(x => ({time: x[0] + TZ_S, open: x[1], high: x[2], low: x[3], close: x[4]})));
        if (S.tfShown !== S.minutes) {
          const n = c.length;
          requestAnimationFrame(() => S.ch.timeScale().setVisibleLogicalRange({from: Math.max(0, n - 90), to: n + 3}));
          S.tfShown = S.minutes;
        }
        S.key = key;
      }
      liveCandle();
    } catch (e) { /* the next try is a few seconds away */ }
  }
  function liveCandle() {
    if (!S.series || !S.candles || S.bid == null) return;
    const x = S.candles[S.candles.length - 1];
    if (Date.now() / 1000 - x[0] > S.minutes * 120) return;
    S.series.update({time: x[0] + TZ_S, open: x[1], high: Math.max(x[2], S.bid), low: Math.min(x[3], S.bid), close: S.bid});
  }
  function levels(d) {
    if (!S.series) return;
    const want = [];
    for (const p of d.positions) {
      if (p.price_open) want.push([p.price_open, "entry", css("--info")]);
      if (p.sl) want.push([p.sl, "stop", css("--down")]);
      if (p.tp) want.push([p.tp, "target", css("--up")]);
    }
    for (const a of d.head.alarms) if (a.kind !== "time") want.push([a.value, "alarm", css("--gold")]);
    const key = want.map(w => w[0] + w[1]).join("|");
    if (key === S.levelKey) return;
    S.levelKey = key;
    for (const l of S.lines) S.series.removePriceLine(l);
    S.lines = want.map(([price, title, color]) => S.series.createPriceLine({price, color, lineWidth: title === "alarm" ? 1 : 2, lineStyle: 2, axisLabelVisible: true, title}));
    // keep what is near the price in view; a far target or alarm must not flatten the candles
    const near = S.bid == null ? () => true : v => Math.abs(v - S.bid) <= 25;
    S.levels = want.map(w => w[0]).filter(near);
  }

  // ================================================================== loop
  async function tick(first) {
    try {
      const r = await fetch("/api/floor?after=" + S.lastId, {cache: "no-store"});
      if (!r.ok) throw new Error(String(r.status));
      const d = await r.json();
      S.fails = 0; S.data = d; S.skew = d.now_ms - Date.now();
      if (!d.head.working && !d.activity.length && Date.now() - S.saidAt > 14000) S.runActivity = "";
      ticker(d); tape(d); feed(d, first); office(d); meeting(d); head(d); score(d); alarms(d); notes(d); meetings(d); trades(d); levels(d); liveCandle();
    } catch (e) {
      if (++S.fails >= 3) { $("live").className = "live off"; $("live-t").textContent = "dashboard not answering"; }
    }
  }
  function second() {  // countdowns move every second without asking the server
    $("t-clock").textContent = clock(Date.now());
    const d = S.data;
    if (d) { d.now_ms = Date.now() + S.skew; office(d); meeting(d); head(d); alarms(d); }
  }

  document.addEventListener("DOMContentLoaded", async () => {
    buildOffice(); fit(); initChart();
    addEventListener("resize", fit);
    // the page's own scrollbar appears once the office has a height, which narrows the window
    if (window.ResizeObserver) new ResizeObserver(fit).observe($("scene-wrap"));
    $("tf").addEventListener("click", e => {
      const b = e.target.closest("button"); if (!b) return;
      S.minutes = Number(b.dataset.m); S.key = "";
      for (const x of $("tf").children) x.classList.toggle("on", x === b);
      bars();
    });
    $("note-tabs").addEventListener("click", e => {
      const b = e.target.closest("button"); if (!b) return;
      S.noteKind = b.dataset.k;
      for (const x of $("note-tabs").children) x.classList.toggle("on", x === b);
      if (S.data) notes(S.data);
    });
    matchMedia("(prefers-color-scheme: light)").addEventListener("change", () => { if (S.ch) { S.ch.applyOptions(chartColors()); S.levelKey = ""; } });
    try {
      const m = await (await fetch("/api/meta", {cache: "no-store"})).json();
      const b = $("instance"); b.textContent = String(m.instance || "demo").toUpperCase() + " account";
      if (String(m.instance).toLowerCase() === "live") b.classList.add("live-acct");
    } catch (e) { /* the badge keeps its default */ }
    await tick(true);
    bars();
    setInterval(() => tick(false), 1500);
    setInterval(bars, 5000);
    setInterval(second, 1000);
    second();
  });
})();
