"use strict";
// Log lines are always inserted with textContent / text nodes, never as HTML.
(function () {
  const $ = (id) => document.getElementById(id);
  const logEl = $("log"), tabsEl = $("tabs"), metaEl = $("meta"), jumpEl = $("jump");
  const state = { units: [], unit: null, level: "DEBUG", quick: "", q: "", since: "", count: 500,
                  live: false, wrap: false, es: null, rows: 0, atBottom: true };
  const MAX_ROWS = 3000;
  if (window.matchMedia && window.matchMedia("(max-width: 640px)").matches) {   // phones: wrap long lines
    state.wrap = true; $("wrap").setAttribute("aria-pressed", "true");
  }
  const LINE_RE = /^\d{4}-\d{2}-\d{2} [\d:,]+\s+(DEBUG|INFO|WARNING|ERROR|CRITICAL)\s+(\S+)\s+([\s\S]*)$/;
  const SHORT = { DEBUG: "DBG", INFO: "INF", WARNING: "WRN", ERROR: "ERR", CRITICAL: "CRT" };
  const HILITE = /(\[[A-Za-z][A-Za-z0-9 _|\-]{1,22}\])|\b(BUY|SELL|PROTECTIVE STOP|STOP-OUT)\b/g;

  const store = {
    get(k, d) { try { return localStorage.getItem(k) ?? d; } catch (e) { return d; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } },
  };

  function fmtTime(iso) {
    const d = new Date(iso);
    if (isNaN(d)) return "";
    const hms = d.toLocaleTimeString([], { hour12: false });
    return d.toDateString() === new Date().toDateString() ? hms : d.toLocaleDateString([], { month: "short", day: "numeric" }) + " " + hms;
  }

  function appendHighlighted(parent, text) {
    let last = 0, m;
    HILITE.lastIndex = 0;
    while ((m = HILITE.exec(text))) {
      if (m.index > last) parent.appendChild(document.createTextNode(text.slice(last, m.index)));
      const span = document.createElement("span");
      span.className = m[1] ? "tag" : "trade";
      span.textContent = m[0];
      parent.appendChild(span);
      last = m.index + m[0].length;
    }
    if (last < text.length) parent.appendChild(document.createTextNode(text.slice(last)));
  }

  function makeRow(e, isNew) {
    const row = document.createElement("div");
    const parsed = LINE_RE.exec(e.msg);
    const level = parsed ? parsed[1] : e.level;
    row.className = "row " + level + (state.wrap ? " wrap" : "") + (isNew ? " new" : "");
    row.dataset.text = e.ts + " " + e.msg;
    const t = document.createElement("span"); t.className = "t"; t.textContent = fmtTime(e.ts); t.title = e.ts;
    const l = document.createElement("span"); l.className = "l"; l.textContent = SHORT[level] || level.slice(0, 3);
    const m = document.createElement("span"); m.className = "m";
    if (parsed && parsed[2] !== "main") {
      const mod = document.createElement("span"); mod.className = "mod"; mod.textContent = parsed[2] + "  ";
      m.appendChild(mod);
    }
    appendHighlighted(m, parsed ? parsed[3] : e.msg);
    row.append(t, l, m);
    return row;
  }

  function setConn(kind, text) {
    $("conn").className = "conn " + kind;
    $("connText").textContent = text;
  }

  function params(extra) {
    const p = new URLSearchParams({ unit: state.unit, level: state.level, ...extra });
    const q = [state.quick, state.q.toLowerCase()].filter(Boolean).join("|");
    if (q) p.set("q", q);
    return p;
  }

  function showEmpty(text) {
    logEl.replaceChildren();
    const d = document.createElement("div"); d.className = "empty"; d.textContent = text;
    logEl.appendChild(d);
  }

  async function load() {
    if (!state.unit) return;
    stopLive(true);
    metaEl.textContent = "loading…";
    try {
      const p = params({ lines: state.count });
      if (state.since) p.set("since", state.since);
      const r = await fetch("api/lines?" + p, { credentials: "same-origin" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      const data = await r.json();
      if (data.error) throw new Error(data.error);
      logEl.replaceChildren();
      if (!data.lines.length) showEmpty("No matching log lines.");
      else {
        const frag = document.createDocumentFragment();
        data.lines.forEach((e) => frag.appendChild(makeRow(e, false)));
        logEl.appendChild(frag);
      }
      state.rows = data.lines.length;
      metaEl.textContent = data.lines.length + " lines";
      scrollToEnd();
      if (state.live) startLive();
      else setConn("", "idle");
    } catch (err) {
      showEmpty("Could not load logs: " + err.message);
      metaEl.textContent = "";
      setConn("err", "error");
    }
  }

  function scrollToEnd() { logEl.scrollTop = logEl.scrollHeight; state.atBottom = true; jumpEl.hidden = true; }

  function startLive() {
    stopLive(true);
    if (!state.unit) return;
    const es = new EventSource("api/stream?" + params({}));
    state.es = es;
    setConn("live", "live");
    es.onmessage = (ev) => {
      let e; try { e = JSON.parse(ev.data); } catch (x) { return; }
      const empty = logEl.querySelector(".empty"); if (empty) empty.remove();
      logEl.appendChild(makeRow(e, true));
      state.rows++;
      while (logEl.childElementCount > MAX_ROWS) logEl.firstElementChild.remove();
      metaEl.textContent = logEl.childElementCount + " lines";
      if (state.atBottom) scrollToEnd(); else jumpEl.hidden = false;
    };
    es.onerror = () => setConn("err", "reconnecting…");
    es.onopen = () => setConn("live", "live");
  }

  function stopLive(keepFlag) {
    if (state.es) { state.es.close(); state.es = null; }
    if (!keepFlag) { state.live = false; }
    if (!state.es && !state.live) setConn("", "idle");
  }

  function renderTabs() {
    tabsEl.replaceChildren();
    state.units.forEach((u) => {
      const b = document.createElement("button");
      b.className = "tab" + (u.key === state.unit ? " on" : "");
      b.dataset.key = u.key;
      const name = document.createElement("div"); name.className = "name";
      const dot = document.createElement("span"); dot.className = "sdot " + (u.active === "active" ? "active" : u.active === "failed" ? "failed" : "");
      const label = document.createElement("span"); label.textContent = u.label;
      name.append(dot, label);
      const w = (u.last24h || {}).WARNING || 0, e = (u.last24h || {}).ERROR || 0;
      if (e) { const x = document.createElement("span"); x.className = "badge e"; x.textContent = e + " err"; name.appendChild(x); }
      if (w) { const x = document.createElement("span"); x.className = "badge w"; x.textContent = w + " warn"; name.appendChild(x); }
      const sub = document.createElement("div"); sub.className = "sub";
      sub.textContent = u.active === "active" ? "running" + (u.since ? " since " + u.since.replace(/^\w+ /, "").replace(/ \w+$/, "") : "") : (u.active || "unknown");
      b.append(name, sub);
      tabsEl.appendChild(b);
    });
  }

  async function loadUnits() {
    try {
      const r = await fetch("api/units", { credentials: "same-origin" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      state.units = (await r.json()).units;
      if (!state.unit) {
        const saved = store.get("logviewer.unit", "live");
        state.unit = state.units.some((u) => u.key === saved) ? saved : state.units[0].key;
        load();
      }
      renderTabs();
    } catch (err) {
      if (!state.unit) showEmpty("Could not reach the log service: " + err.message);
    }
  }

  // ── events ──
  tabsEl.addEventListener("click", (ev) => {
    const b = ev.target.closest(".tab"); if (!b) return;
    state.unit = b.dataset.key; store.set("logviewer.unit", state.unit);
    renderTabs(); load();
  });
  $("levels").addEventListener("click", (ev) => {
    const b = ev.target.closest("button"); if (!b) return;
    state.level = b.dataset.level;
    [...$("levels").children].forEach((c) => c.classList.toggle("on", c === b));
    load();
  });
  $("quick").addEventListener("click", (ev) => {
    const b = ev.target.closest("button"); if (!b) return;
    const on = !b.classList.contains("on");
    [...$("quick").children].forEach((c) => c.classList.remove("on"));
    b.classList.toggle("on", on);
    state.quick = on ? b.dataset.q : "";
    load();
  });
  let timer;
  $("search").addEventListener("input", (ev) => {
    clearTimeout(timer);
    timer = setTimeout(() => { state.q = ev.target.value.trim(); load(); }, 350);
  });
  $("since").addEventListener("change", (ev) => { state.since = ev.target.value; load(); });
  $("count").addEventListener("change", (ev) => { state.count = +ev.target.value; load(); });
  $("refresh").addEventListener("click", () => { loadUnits(); load(); });
  $("live").addEventListener("click", () => {
    state.live = !state.live;
    $("live").setAttribute("aria-pressed", String(state.live));
    if (state.live) { scrollToEnd(); startLive(); } else { stopLive(false); }
  });
  $("wrap").addEventListener("click", () => {
    state.wrap = !state.wrap;
    $("wrap").setAttribute("aria-pressed", String(state.wrap));
    logEl.querySelectorAll(".row").forEach((r) => r.classList.toggle("wrap", state.wrap));
  });
  $("download").addEventListener("click", () => {
    const text = [...logEl.querySelectorAll(".row")].map((r) => r.dataset.text).join("\n") + "\n";
    const a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: "text/plain" }));
    a.download = (state.unit || "log") + "-" + new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-") + ".txt";
    a.click(); setTimeout(() => URL.revokeObjectURL(a.href), 2000);
  });
  logEl.addEventListener("scroll", () => {
    state.atBottom = logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight < 40;
    if (state.atBottom) jumpEl.hidden = true;
  });
  jumpEl.addEventListener("click", scrollToEnd);

  loadUnits();
  setInterval(loadUnits, 30000);
})();
