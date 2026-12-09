"use strict";
// All text from the reports is inserted with textContent: reports contain model output and log lines.
(function () {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const pct = (v, d = 1) => v == null || isNaN(v) ? "–" : (v > 0 ? "+" : "") + (v * 100).toFixed(d).replace(".", ",") + " %";
  const usd = (v) => v == null ? "–" : (v > 0 ? "+" : "") + Number(v).toFixed(2).replace(".", ",") + " $";
  const px = (v) => v == null ? "–" : Number(v).toFixed(v < 10 ? 3 : 2).replace(".", ",");
  const num = (v) => v == null ? "–" : Number(v).toLocaleString("da-DK");
  const cls = (v) => v == null ? "na" : v > 0 ? "pos" : v < 0 ? "neg" : "";
  const fmtDate = (iso, opts) => new Date(iso + "T12:00:00").toLocaleDateString("da-DK", opts || { weekday: "long", day: "numeric", month: "long", year: "numeric" });
  let index = [], current = null, tab = "overblik";

  const KIND = { stop: "Stop", target: "Mål", protective_stop: "Nat-stop", software_stop: "Stop", software_target: "Mål", stop_monitor: "Stop",
    mini: "Model", hot_bar: "Model", news_hot: "Nyhed", news: "Nyhed", opportunity_sell: "Rotation", watchlist: "Model", scanner: "Scanner",
    politician: "Politiker", market: "Marked", limit: "Limit" };
  const kindLabel = (k) => KIND[k] || (k ? String(k) : "–");
  const SOURCE = { watchlist: "sweep", hot_bar: "hot path", mini: "mini-loop", news_hot: "nyhed", news: "nyhed", scanner: "scanner", politician: "politiker" };
  const REASONS = [
    [/one share|whole share|bracket qty=0/i, "Én aktie dyrere end positionen"],
    [/T\+2|settled cash|settlement/i, "Penge ikke afregnet (T+2)"],
    [/below minimum/i, "Under minimumsbeløb (10 $)"],
    [/max open positions/i, "Maks. antal positioner"],
    [/kill switch/i, "Dagligt tabsloft (kill switch)"],
    [/confidence/i, "For lav konfidens"],
    [/headroom|max allocation/i, "Position allerede fuld"],
    [/regime/i, "Markedsregime"],
  ];
  const reasonLabel = (r) => { for (const [re, l] of REASONS) if (re.test(r || "")) return l; return (r || "–").slice(0, 70); };

  const get = async (path) => { const r = await fetch(path, { cache: "no-store", credentials: "same-origin" }); if (!r.ok) throw new Error(path + " " + r.status); return r.json(); };

  // ── grouping: one row per position (buy + its sale), not one row per order ──
  function positions(trades) {
    const buys = trades.filter((t) => t.side === "BUY"), sells = trades.filter((t) => t.side === "SELL");
    const used = new Set(), rows = [];
    buys.forEach((b) => {
      let s = null;
      if (b.exit_time_et) {
        s = sells.find((x, i) => !used.has(i) && x.symbol === b.symbol && x.time_et === b.exit_time_et && (used.add(i) || true)) || null;
      }
      rows.push({ symbol: b.symbol, buy: b, sell: s, time: b.time_et });
    });
    sells.forEach((s, i) => { if (!used.has(i)) rows.push({ symbol: s.symbol, buy: null, sell: s, time: s.time_et }); });
    return rows.sort((a, b) => (a.time || "").localeCompare(b.time || ""));
  }
  const result = (p) => p.sell ? p.sell.realized : p.buy ? p.buy.return_to_close : null;
  const worstVerdict = (p) => { const order = { "dårlig": 0, neutral: 1, god: 2 }; const v = [p.buy && p.buy.verdict, p.sell && p.sell.verdict].filter(Boolean);
    return v.sort((a, b) => order[a] - order[b])[0] || null; };

  // ── small builders ──
  function kp(label, value, klass, sub) { const d = el("div"); d.append(el("b", klass || "", value), el("span", null, label)); if (sub) d.append(el("small", null, sub)); return d; }
  function pill(text, kind) { return el("span", "pill " + (kind || ""), text); }
  function sev(s) { return s === "høj" ? "hi" : s === "middel" ? "mid" : ""; }
  function verdict(v) { const s = el("span", "vd"); s.append(el("span", "dot " + (v || "")), document.createTextNode(v || "–")); return s; }
  function dl(pairs) { const d = el("dl", "dl"); pairs.filter((p) => p[1] != null && p[1] !== "").forEach(([k, v]) => d.append(el("dt", null, k), el("dd", null, v))); return d; }

  // ── panels ──
  function overview(r, rows) {
    const a = r.analysis || {}, s = r.summary || {}, p = el("div");
    if ((a.summary || []).length) { p.append(el("h2", null, "Opsummering")); const ul = el("ul", "bul"); a.summary.forEach((x) => ul.append(el("li", null, x))); p.append(ul); }
    const top = (a.findings || []).slice().sort((x, y) => ({ "høj": 0, middel: 1, lav: 2 }[x.severity] - { "høj": 0, middel: 1, lav: 2 }[y.severity])).slice(0, 3);
    if (top.length) {
      p.append(el("h2", null, "Vigtigste fund"));
      const ul = el("ul", "flist");
      top.forEach((f) => { const li = el("li"), body = el("div"); body.append(el("b", null, f.title), el("span", null, f.evidence)); li.append(el("span", "dot " + f.severity), body); ul.append(li); });
      p.append(ul);
      const more = el("button", "btn ghost", "Alle fund og prompt-forslag →"); more.style.marginTop = "10px"; more.addEventListener("click", () => show("forslag")); p.append(more);
    }
    p.append(el("h2", null, "Dagen i tal"));
    const f = el("div", "facts");
    const fact = (label, value, klass, note) => { const d = el("div"); d.append(document.createTextNode(label + ": "), el("b", klass || "", value)); if (note) d.append(el("span", "small", note)); f.append(d); };
    fact("Køb der lukkede over købskursen", (s.buys_green_at_close || 0) + " af " + (s.buys || 0));
    fact("Dagens køb ved lukkekurs", usd(s.buys_to_close_usd), cls(s.buys_to_close_usd));
    fact("Salg vs. at holde til lukning", usd(s.held_to_close_delta_usd), cls(-(s.held_to_close_delta_usd || 0)), "Positivt = aktierne steg efter salget");
    fact("Åbne positioner ved lukning", String(s.open_positions || 0), "", s.unrealized_usd != null ? "Urealiseret " + usd(s.unrealized_usd) : "");
    p.append(f);
    return p;
  }

  function tradesPanel(r, rows) {
    const p = el("div");
    if (!rows.length) { p.append(el("p", "muted", "Ingen handler denne dag.")); return p; }
    p.append(el("p", "small", "Én række pr. position. Klik for vurdering, agentens begrundelse og forløbet efter handlen."));
    const w = el("div", "tw"), t = el("table", "pt"), thead = el("thead"), hr = el("tr");
    [["Symbol", ""], ["Køb", ""], ["Salg", ""], ["Resultat", "r"], ["Efter salg", "r"], ["Vurdering", ""]].forEach(([h, c]) => hr.append(el("th", c, h)));
    thead.append(hr); const tb = el("tbody");
    rows.forEach((row) => {
      const b = row.buy, s = row.sell, res = result(row);
      const tr = el("tr", "row"), det = el("tr", "det"); det.hidden = true;
      const c1 = el("td", null, row.symbol);
      const c2 = el("td"); c2.append(document.createTextNode(b ? b.time_et + " · " + px(b.price) : "før i dag"), el("span", "sub", b ? (SOURCE[b.source] || b.source || "") : (s && s.entry_price != null ? "indgang " + px(s.entry_price) : "")));
      const c3 = el("td"); if (s) { c3.append(document.createTextNode(s.time_et + " · " + px(s.price)), el("span", "sub", kindLabel(s.source || s.kind) + (s.hold_minutes != null ? " · " + s.hold_minutes + " min" : ""))); }
      else { c3.append(document.createTextNode("Åben"), el("span", "sub", "luk " + px(b && b.close))); }
      const c4 = el("td", "r " + cls(res), pct(res)); c4.append(el("span", "sub", s ? "realiseret" : "til lukning"));
      const after = s ? s.vs_close : null;
      const c5 = el("td", "r hide-m", s ? pct(after) : "–"); if (s) c5.append(el("span", "sub", "til lukning"));
      const c6 = el("td"); c6.append(verdict(worstVerdict(row)));
      tr.append(c1, c2, c3, c4, c5, c6);
      const td = el("td"); td.colSpan = 6;
      const blocks = [];
      if (b) blocks.push(["Køb", b.comment ? b.verdict + " — " + b.comment : null], ["Begrundelse (køb)", b.rationale],
        ["Efter købet", "op " + pct(b.mfe) + " / ned " + pct(b.mae) + " · lukkede " + pct(b.return_to_close)],
        ["Ved beslutningen", b.ctx ? "pris " + px(b.ctx.price) + ", VWAP " + px(b.ctx.vwap) + " (" + pct(b.ctx.vs_vwap) + "), RSI " + (b.ctx.rsi != null ? b.ctx.rsi : "–") : null],
        ["Stop / mål", b.stop != null ? px(b.stop) + " / " + px(b.target) : null], ["Konfidens", b.confidence != null ? Number(b.confidence).toFixed(2) : null],
        ["Begrundelse modsiger data", b.rationale_mismatch || null]);
      if (s) blocks.push(["Salg", s.comment ? s.verdict + " — " + s.comment : null], ["Begrundelse (salg)", s.rationale],
        ["Efter salget", "op " + pct(s.high_after) + " / ned " + pct(s.low_after) + " · lukkede " + pct(s.vs_close)]);
      td.append(dl(blocks)); det.append(td);
      tr.addEventListener("click", () => { det.hidden = !det.hidden; tr.classList.toggle("open", !det.hidden); });
      tb.append(tr, det);
    });
    t.append(thead, tb); w.append(t); p.append(w);
    return p;
  }

  function proposalsPanel(r) {
    const a = r.analysis || {}, p = el("div");
    if ((a.findings || []).length) {
      p.append(el("h2", null, "Fund"));
      a.findings.forEach((f) => {
        const c = el("div", "card " + f.severity), h = el("h3", null, f.title);
        h.append(pill(f.severity, sev(f.severity)), pill(f.area), pill(f.repeated ? "gentaget" : "enkeltstående"));
        c.append(h);
        if (f.evidence) c.append(el("p", "k", "Evidens"), el("p", null, f.evidence));
        if (f.suggestion) c.append(el("p", "k", "Forslag"), el("p", null, f.suggestion));
        p.append(c);
      });
    }
    if ((a.prompts || []).length) {
      const head = el("div", "sec-h"); head.append(el("h2", null, "Prompt-forslag"));
      const all = el("button", "btn ghost", "Kopiér alle"); all.addEventListener("click", () => copy(a.prompts.map((x) => "### " + x.title + "\n\n" + x.prompt).join("\n\n---\n\n"), all));
      head.append(all); p.append(head);
      a.prompts.forEach((x) => {
        const d = el("details", "prompt"), sm = el("summary");
        sm.append(el("span", null, x.title), pill(x.priority, sev(x.priority)));
        const b = el("button", "btn", "Kopiér prompt"); b.addEventListener("click", () => copy(x.prompt, b));
        const bar = el("div", "bar"); bar.append(b, el("span", null, (x.files || []).join(" · ")));
        d.append(sm, el("pre", null, x.prompt), bar); p.append(d);
      });
    }
    if (!p.childNodes.length) p.append(el("p", "muted", "Ingen fund eller forslag denne dag."));
    return p;
  }

  function missedPanel(r) {
    const m = r.missed || {}, p = el("div");
    const un = m.unexecuted_approvals || [];
    if (un.length) {
      p.append(el("h2", null, "Godkendt, men ingen ordre"));
      p.append(table(["Symbol", "Antal", "Tidsrum"], un.map((u) => [u.symbol, String(u.count), u.first + "–" + u.last]), [0, 1, 0]));
    }
    // one row per symbol (the report has one per symbol and reason)
    const by = {};
    (m.blocked_buys || []).forEach((b) => {
      const g = by[b.symbol] || (by[b.symbol] = { symbol: b.symbol, count: 0, conf: 0, ret: b.day_return, reasons: {} });
      g.count += b.count; g.conf = Math.max(g.conf, b.max_conf || 0); if (g.ret == null) g.ret = b.day_return;
      const l = reasonLabel(b.reason); g.reasons[l] = (g.reasons[l] || 0) + b.count;
    });
    const groups = Object.values(by).sort((a, b) => b.count - a.count);
    if (groups.length) {
      p.append(el("h2", null, "Blokerede køb"));
      p.append(el("p", "small", "Risikomanageren afviste købet. Dagens kurs viser, hvad aktien gjorde fra åbning til lukning."));
      p.append(table(["Symbol", "Afvist", "Årsag", "Maks. konf.", "Dagens kurs"],
        groups.map((g) => [g.symbol, String(g.count), Object.entries(g.reasons).sort((a, b) => b[1] - a[1]).map(([l, n]) => l + (Object.keys(g.reasons).length > 1 ? " (" + n + ")" : "")).join("; "),
          g.conf.toFixed(2), { t: pct(g.ret), c: cls(g.ret) }]), [0, 1, 0, 1, 1]));
    }
    if (!p.childNodes.length) p.append(el("p", "muted", "Ingen afviste eller uudførte køb denne dag."));
    return p;
  }

  function systemPanel(r) {
    const h = r.health || {}, p = el("div");
    if ((h.usage || []).length) {
      p.append(el("h2", null, "Forbrug"));
      p.append(table(["Agent", "Kald", "Tokens"], h.usage.map((u) => [u.agent, num(u.calls), num(u.tokens)]), [0, 1, 1]));
    }
    // warnings merged across agents: the same text appears in several journals
    const merged = {};
    Object.entries(h.journal || {}).forEach(([agent, j]) => (j && j.warnings || []).forEach((w) => {
      const k = w.level + "|" + w.text; const m = merged[k] || (merged[k] = { level: w.level, text: w.text, total: 0, agents: [] });
      m.total += w.count; m.agents.push(agent + " " + w.count);
    }));
    const ws = Object.values(merged).sort((a, b) => b.total - a.total);
    if (ws.length) {
      p.append(el("h2", null, "Gentagne advarsler"));
      p.append(table(["Antal", "Niveau", "Besked", "Agenter"], ws.map((w) => [String(w.total), w.level, w.text, w.agents.join(", ")]), [1, 0, 0, 0]));
    }
    const notable = {};
    Object.values(h.journal || {}).forEach((j) => Object.entries((j && j.notable) || {}).forEach(([k, v]) => { notable[k] = (notable[k] || 0) + v; }));
    if (Object.keys(notable).length) {
      p.append(el("h2", null, "Hændelser i loggene"));
      const c = el("div", "chips"); Object.entries(notable).sort((a, b) => b[1] - a[1]).forEach(([k, v]) => c.append(pill(k + " · " + v))); p.append(c);
    }
    if ((r.data_quality || []).length) { p.append(el("h2", null, "Datakvalitet")); r.data_quality.forEach((n) => p.append(el("p", "note", n))); }
    return p;
  }

  function table(headers, rows, right) {
    const w = el("div", "tw"), t = el("table", "pt"), thead = el("thead"), hr = el("tr");
    headers.forEach((x, i) => hr.append(el("th", right[i] ? "r" : "", x)));
    thead.append(hr); const tb = el("tbody");
    rows.forEach((r) => { const tr = el("tr"); r.forEach((c, i) => { const v = c && typeof c === "object" ? c : { t: c }; tr.append(el("td", (right[i] ? "r " : "") + (v.c || ""), v.t)); }); tb.append(tr); });
    t.append(thead, tb); w.append(t); return w;
  }

  // ── page ──
  const PANELS = [["overblik", "Overblik"], ["handler", "Handler"], ["forslag", "Fund & forslag"], ["uden", "Uden handel"], ["system", "System"]];

  function render(r) {
    const root = $("report"); root.replaceChildren();
    const a = r.analysis || {}, s = r.summary || {}, rows = positions(r.trades || []);
    const rd = el("p", "rdate");
    rd.append(el("span", null, fmtDate(r.date)), pill(a.source === "llm" ? "Sprogmodel" : "Kun regelbaseret", a.source === "llm" ? "ok" : "mid"),
      pill("Kurser: " + ((r.market || {}).feed || "ukendt").toUpperCase()));
    root.append(rd, el("h1", null, a.headline || "Evaluering"));
    const closed = rows.filter((x) => x.sell).length, open = rows.length - closed;
    const g = el("div", "kp");
    const rel = s.equity_return != null && s.spy_return != null ? s.equity_return - s.spy_return : null;
    g.append(kp("Dagens afkast", pct(s.equity_return, 2), cls(s.equity_return), "S&P 500 " + pct(s.spy_return, 2) + (rel != null ? " · " + (rel >= 0 ? "foran" : "bagud") : "")),
      kp("Realiseret", usd(s.realized_usd), cls(s.realized_usd), (s.wins || 0) + " gevinst · " + (s.losses || 0) + " tab"),
      kp("Positioner", String(rows.length), "", closed + " lukket · " + open + " åbne"),
      kp("Fund", String((a.findings || []).length), "", ((a.prompts || []).length) + " prompt-forslag"));
    root.append(g);

    const counts = { overblik: null, handler: rows.length, forslag: (a.findings || []).length + (a.prompts || []).length,
      uden: new Set((((r.missed || {}).blocked_buys) || []).map((b) => b.symbol)).size + ((((r.missed || {}).unexecuted_approvals) || []).length), system: null };
    const tabs = el("div", "tabs"); tabs.setAttribute("role", "tablist");
    const panels = { overblik: overview(r, rows), handler: tradesPanel(r, rows), forslag: proposalsPanel(r), uden: missedPanel(r), system: systemPanel(r) };
    PANELS.forEach(([key, label]) => {
      const b = el("button", "tab" + (key === tab ? " on" : ""), label); b.setAttribute("role", "tab"); b.dataset.tab = key;
      if (counts[key]) b.append(el("span", "n", String(counts[key])));
      b.addEventListener("click", () => show(key)); tabs.append(b);
      const pane = el("section", "panel"); pane.dataset.tab = key; pane.hidden = key !== tab; pane.append(panels[key]); panels[key] = pane;
    });
    root.append(tabs); PANELS.forEach(([key]) => root.append(panels[key]));
    $("stamp").textContent = "Genereret " + new Date(r.generated_at).toLocaleString("da-DK");
    if (r.demo) { $("ribbon").hidden = false; $("ribbon").textContent = "DEMODATA — syntetiske tal"; } else { $("ribbon").hidden = true; }
  }

  function show(key) {
    tab = key;
    document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("on", b.dataset.tab === key));
    document.querySelectorAll(".panel").forEach((p) => { p.hidden = p.dataset.tab !== key; });
    history.replaceState(null, "", "#" + current + "/" + key);
  }

  function renderNav() {
    const ol = $("days"); ol.replaceChildren();
    const sel = $("daySel"); sel.replaceChildren();
    index.forEach((e) => {
      const li = el("li"), b = el("button", "day" + (current === e.date ? " on" : "")); b.dataset.date = e.date;
      const d = el("div", "d"); d.append(el("span", null, fmtDate(e.date, { weekday: "short", day: "numeric", month: "short" })), el("span", cls(e.equity_return), pct(e.equity_return, 2)));
      b.append(d, el("div", "m", (e.buys || 0) + " køb · " + (e.sells || 0) + " salg")); li.append(b); ol.append(li);
      const o = el("option", null, fmtDate(e.date, { weekday: "short", day: "numeric", month: "short" }) + "  ·  " + pct(e.equity_return, 2)); o.value = e.date;
      if (e.date === current) o.selected = true; sel.append(o);
    });
    const i = index.findIndex((e) => e.date === current);
    $("prev").disabled = i >= index.length - 1; $("next").disabled = i <= 0;
  }

  async function copy(text, btn) {
    try { await navigator.clipboard.writeText(text); } catch (e) {
      const ta = el("textarea"); ta.value = text; document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
    const old = btn.textContent; btn.textContent = "Kopieret ✓"; setTimeout(() => { btn.textContent = old; }, 1500);
  }

  async function open(date) {
    current = date; renderNav();
    try { render(await get("data/" + date + ".json")); history.replaceState(null, "", "#" + date + "/" + tab); }
    catch (e) { $("report").replaceChildren(el("p", "muted", "Rapporten kunne ikke hentes.")); }
  }

  async function init() {
    try { index = await get("data/index.json"); } catch (e) { $("report").replaceChildren(el("p", "muted", "Der er ingen rapporter endnu. Den første kommer efter markedets lukning.")); return; }
    if (!index.length) { $("report").replaceChildren(el("p", "muted", "Der er ingen rapporter endnu.")); return; }
    $("days").addEventListener("click", (ev) => { const b = ev.target.closest(".day"); if (b) open(b.dataset.date); });
    $("daySel").addEventListener("change", (ev) => open(ev.target.value));
    $("prev").addEventListener("click", () => { const i = index.findIndex((e) => e.date === current); if (i < index.length - 1) open(index[i + 1].date); });
    $("next").addEventListener("click", () => { const i = index.findIndex((e) => e.date === current); if (i > 0) open(index[i - 1].date); });
    const [want, wantTab] = location.hash.slice(1).split("/");
    if (PANELS.some(([k]) => k === wantTab)) tab = wantTab;
    open(index.some((e) => e.date === want) ? want : index[0].date);
  }
  init();
})();
