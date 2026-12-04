"use strict";
// All text from the reports is inserted with textContent: reports contain model output and log lines.
(function () {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
  const pct = (v, d = 1, sign = true) => v == null || isNaN(v) ? "–" : (sign && v > 0 ? "+" : "") + (v * 100).toFixed(d) + "%";
  const usd = (v) => v == null ? "–" : (v > 0 ? "+" : "") + Number(v).toFixed(2);
  const px = (v) => v == null ? "–" : Number(v).toFixed(2);
  const cls = (v) => v == null ? "na" : v > 0 ? "pos" : v < 0 ? "neg" : "";
  const fmtDate = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("da-DK", { weekday: "long", day: "numeric", month: "long", year: "numeric" });
  let index = [], current = null;

  const get = async (path) => { const r = await fetch(path, { cache: "no-store", credentials: "same-origin" }); if (!r.ok) throw new Error(path + " " + r.status); return r.json(); };

  function kp(label, value, klass) { const d = el("div"); d.append(el("b", klass || "", value), el("span", null, label)); return d; }

  function table(headers, rows, aligns) {
    const w = el("div", "tw"), t = el("table", "tbl t"), thead = el("thead"), hr = el("tr");
    headers.forEach((h, i) => hr.append(el("th", aligns && aligns[i] === "l" ? "l" : "", h)));
    thead.append(hr); const tb = el("tbody");
    rows.forEach((r) => {
      const tr = el("tr");
      r.cells.forEach((c, i) => { tr.append(el("td", (aligns && aligns[i] === "l" ? "l " : "") + (c && c.cls ? c.cls : ""), c && c.t != null ? c.t : c)); });
      tb.append(tr);
      // free text goes on its own full-width line, so the numeric columns always fit on one screen
      (r.notes || []).forEach((n, i, all) => { const nr = el("tr", "nr"), td = el("td", "nc" + (i === all.length - 1 ? " end" : ""), n.t); td.colSpan = headers.length; if (n.cls) td.classList.add(n.cls); nr.append(td); tb.append(nr); });
    });
    t.append(thead, tb); w.append(t); return w;
  }
  const plain = (rows) => rows.map((r) => ({ cells: r }));

  function renderList() {
    const ol = $("days"); ol.replaceChildren();
    index.forEach((e) => {
      const li = el("li"), b = el("button", "day" + (current === e.date ? " on" : ""));
      b.dataset.date = e.date;
      const d = el("div", "d"); d.append(el("span", null, new Date(e.date + "T12:00:00").toLocaleDateString("da-DK", { weekday: "short", day: "numeric", month: "short" })),
        el("span", cls(e.equity_return), pct(e.equity_return, 2)));
      b.append(d, el("div", "m", (e.buys || 0) + " køb · " + (e.sells || 0) + " salg · " + usd(e.realized_usd) + " USD"));
      li.append(b); ol.append(li);
    });
  }

  function render(r) {
    const root = $("report"); root.replaceChildren();
    const a = r.analysis || {}, s = r.summary || {};
    const rd = el("p", "rdate"); rd.append(el("span", null, fmtDate(r.date)),
      el("span", "pill " + (a.source === "llm" ? "ok" : "mid"), a.source === "llm" ? "Sprogmodel" : "Kun regelbaseret"),
      el("span", "pill", "Kurser: " + ((r.market || {}).feed || "ukendt").toUpperCase()));
    root.append(rd, el("h1", null, a.headline || "Evaluering"));
    const g = el("div", "kp");
    g.append(kp("Dagens afkast", pct(s.equity_return, 2), cls(s.equity_return)), kp("S&P 500", pct(s.spy_return, 2), cls(s.spy_return)),
      kp("Realiseret (USD)", usd(s.realized_usd), cls(s.realized_usd)), kp("Køb grønne ved lukning", (s.buys_green_at_close || 0) + " / " + (s.buys || 0)),
      kp("Køb til lukning (USD)", usd(s.buys_to_close_usd), cls(s.buys_to_close_usd)),
      kp("Salg vs. hold til lukning", usd(s.held_to_close_delta_usd), cls(-(s.held_to_close_delta_usd || 0))));
    root.append(g);
    root.append(el("p", "small", "Salg vs. hold til lukning: positivt tal = aktierne steg efter salget (salget kostede penge); negativt = salget sparede penge."));
    if ((a.summary || []).length) { const ul = el("ul", "bul"); a.summary.forEach((x) => ul.append(el("li", null, x))); root.append(el("h2", null, "Opsummering"), ul); }

    // trades
    const verdict = {}; (r.trades || []).forEach((t) => { verdict[t.order_id] = t; });
    if ((r.trades || []).length) {
      root.append(el("h2", null, "Handler vs. lukkekurs"));
      const rows = r.trades.map((t) => {
        const notes = [];
        if (t.verdict || t.comment) notes.push({ t: "Vurdering: " + (t.verdict || "–") + (t.comment ? " — " + t.comment : ""), cls: "v-" + (t.verdict || "neutral") });
        if (t.rationale) notes.push({ t: "Agentens begrundelse: " + t.rationale, cls: "rat" });
        return { cells: [
          t.time_et, { t: t.symbol, cls: "l" }, t.side === "BUY" ? "Køb" : "Salg", px(t.price), px(t.close),
          t.side === "BUY" ? { t: pct(t.return_to_close), cls: cls(t.return_to_close) } : { t: pct(t.realized), cls: cls(t.realized) },
          t.side === "BUY" ? pct(t.mfe, 1, false) + " / " + pct(t.mae, 1, false) : pct(t.high_after, 1, false) + " / " + pct(t.low_after, 1, false),
          t.hold_minutes != null ? t.hold_minutes + " min" : "–", { t: (t.source || t.kind || "–"), cls: "l" }], notes };
      });
      root.append(table(["ET", "Symbol", "Side", "Kurs", "Luk", "Til luk. / real.", "Maks. op / ned", "Hold", "Kilde"], rows, ["", "l", "", "", "", "", "", "", "l"]));
      root.append(el("p", "small", "Køb: afkast fra købskurs til lukkekurs og største bevægelse op/ned efter handlen. Salg: realiseret afkast og største bevægelse op/ned efter salget."));
    }

    // findings
    if ((a.findings || []).length) {
      root.append(el("h2", null, "Fund"));
      a.findings.forEach((f) => {
        const c = el("div", "card"), h = el("h3", null, f.title);
        h.append(el("span", "pill " + (f.severity === "høj" ? "hi" : f.severity === "middel" ? "mid" : ""), f.severity), el("span", "pill", f.area), f.repeated ? el("span", "pill", "gentaget") : el("span", "pill", "enkeltstående"));
        c.append(h); if (f.evidence) { c.append(el("p", "k", "Evidens"), el("p", null, f.evidence)); } if (f.suggestion) { c.append(el("p", "k", "Forslag"), el("p", null, f.suggestion)); }
        root.append(c);
      });
    }

    // prompts
    if ((a.prompts || []).length) {
      root.append(el("h2", null, "Prompt-forslag"));
      root.append(el("p", "small", "Kopiér og giv dem til din kodeassistent. De er skrevet til at kunne stå alene."));
      const all = el("button", "btn ghost", "Kopiér alle"); all.addEventListener("click", () => copy(a.prompts.map((p) => "### " + p.title + "\n\n" + p.prompt).join("\n\n---\n\n"), all));
      root.append(all);
      a.prompts.forEach((p) => {
        const d = el("details", "prompt"), sm = el("summary");
        sm.append(el("span", null, p.title), el("span", "pill " + (p.priority === "høj" ? "hi" : p.priority === "middel" ? "mid" : ""), p.priority));
        const pre = el("pre", null, p.prompt), bar = el("div", "bar"), b = el("button", "btn", "Kopiér prompt");
        b.addEventListener("click", () => copy(p.prompt, b)); bar.append(b, el("span", null, (p.files || []).join(" · ")));
        d.append(sm, pre, bar); root.append(d);
      });
    }

    // missed
    const m = r.missed || {};
    if ((m.unexecuted_approvals || []).length || (m.blocked_buys || []).length) {
      root.append(el("h2", null, "Beslutninger uden handel"));
      const two = el("div", "two2");
      if ((m.unexecuted_approvals || []).length) { const c = el("div"); c.append(el("h3", null, "Godkendt men ikke handlet"),
        table(["Symbol", "Antal", "Første", "Sidste"], plain(m.unexecuted_approvals.map((u) => [{ t: u.symbol, cls: "l" }, u.count, u.first, u.last])), ["l"])); two.append(c); }
      if ((m.blocked_buys || []).length) { const c = el("div"); c.append(el("h3", null, "Blokerede køb"),
        table(["Symbol", "Antal", "Maks. konf.", "Dagens kurs"], m.blocked_buys.map((b) => ({ cells: [{ t: b.symbol, cls: "l" }, b.count, b.max_conf.toFixed(2), { t: pct(b.day_return), cls: cls(b.day_return) }], notes: b.reason ? [{ t: b.reason, cls: "rat" }] : [] })), ["l"])); two.append(c); }
      root.append(two);
    }

    // open positions
    if ((r.open_positions || []).length) {
      root.append(el("h2", null, "Åbne positioner ved lukning"));
      root.append(table(["Symbol", "Antal", "Indgang", "Kurs", "Urealiseret"], plain(r.open_positions.map((p) => [{ t: p.symbol, cls: "l" }, Number(p.qty).toFixed(4).replace(/\.?0+$/, ""), px(p.avg_entry), px(p.price), { t: usd(p.unrealized_pl) + " (" + pct(p.unrealized_plpc) + ")", cls: cls(p.unrealized_pl) }])), ["l"]));
    }

    // health
    const h = r.health || {};
    root.append(el("h2", null, "Systemet i dag"));
    if ((h.usage || []).length) root.append(table(["Agent", "Kald", "Tokens"], plain(h.usage.map((u) => [{ t: u.agent, cls: "l" }, u.calls.toLocaleString("da-DK"), u.tokens.toLocaleString("da-DK")])), ["l"]));
    Object.entries(h.journal || {}).forEach(([k, v]) => {
      if (!v || !(v.warnings || []).length) return;
      root.append(el("h3", null, "Gentagne advarsler — " + k));
      root.append(table(["Antal", "Niveau", "Besked"], plain(v.warnings.map((w) => [w.count, w.level, { t: w.text, cls: "l" }])), ["", "", "l"]));
    });
    (r.data_quality || []).forEach((n) => root.append(el("p", "note", n)));
    $("stamp").textContent = "Genereret " + new Date(r.generated_at).toLocaleString("da-DK");
    if (r.demo) { $("ribbon").hidden = false; $("ribbon").textContent = "DEMODATA — syntetiske tal"; }
  }

  async function copy(text, btn) {
    try { await navigator.clipboard.writeText(text); } catch (e) {
      const ta = el("textarea"); ta.value = text; document.body.append(ta); ta.select(); document.execCommand("copy"); ta.remove();
    }
    const old = btn.textContent; btn.textContent = "Kopieret ✓"; setTimeout(() => { btn.textContent = old; }, 1500);
  }

  async function open(date) {
    current = date; renderList();
    try { render(await get("data/" + date + ".json")); history.replaceState(null, "", "#" + date); }
    catch (e) { $("report").replaceChildren(el("p", "muted", "Rapporten kunne ikke hentes.")); }
  }

  async function init() {
    try { index = await get("data/index.json"); } catch (e) { $("report").replaceChildren(el("p", "muted", "Der er ingen rapporter endnu. Den første kommer efter markedets lukning.")); return; }
    if (!index.length) { $("report").replaceChildren(el("p", "muted", "Der er ingen rapporter endnu.")); return; }
    $("days").addEventListener("click", (ev) => { const b = ev.target.closest(".day"); if (b) open(b.dataset.date); });
    $("latest").addEventListener("click", (ev) => { ev.preventDefault(); open(index[0].date); });
    const want = location.hash.slice(1);
    open(index.some((e) => e.date === want) ? want : index[0].date);
  }
  init();
})();
