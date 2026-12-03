"use strict";
(function () {
  const $ = (id) => document.getElementById(id);
  const NS = "http://www.w3.org/2000/svg";
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  let DATA = null, range = "all";

  const pct = (v, d = 1, sign = true) => v == null || isNaN(v) ? "—" : (sign && v > 0 ? "+" : "") + (v * 100).toFixed(d) + "%";
  const num = (v) => v == null ? "—" : Number(v).toLocaleString("en-GB");
  const cls = (v) => v == null ? "na" : v > 0 ? "pos" : v < 0 ? "neg" : "";
  const el = (tag, attrs, text) => { const e = document.createElement(tag); if (attrs) Object.assign(e, attrs); if (text != null) e.textContent = text; return e; };
  const svg = (tag, attrs) => { const e = document.createElementNS(NS, tag); for (const k in attrs || {}) e.setAttribute(k, attrs[k]); return e; };
  const fmtDate = (iso) => new Date(iso + "T12:00:00").toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });

  function kpi(label, value, sub, valueClass) {
    const dt = el("dt", null, label), dd = el("dd"), b = el("b", { className: valueClass || "" }, value);
    dd.append(b, el("small", null, sub || ""));
    const wrap = el("div", { className: "kpi" }); wrap.append(dt, dd);
    return wrap;
  }

  function renderHeader(d) {
    const s = d.stats || {}, a = d.activity || {};
    const k = $("kpis"); k.replaceChildren();
    const rel = s.total_return != null && s.benchmark_return != null ? s.total_return - s.benchmark_return : null;
    k.append(
      kpi("Return since inception", pct(s.total_return), s.start ? "since " + fmtDate(s.start) : "", cls(s.total_return)),
      kpi("vs S&P 500", rel == null ? "—" : pct(rel) , s.benchmark_return != null ? "S&P 500 " + pct(s.benchmark_return) : "benchmark n/a", cls(rel)),
      kpi("Maximum drawdown", pct(s.max_drawdown, 1, false), s.benchmark_max_drawdown != null ? "S&P 500 " + pct(s.benchmark_max_drawdown, 1, false) : "", ""),
      kpi("Trading days", num(s.days), s.days < 90 ? "short track record" : "live", ""),
      kpi("AI analyses", num((a.news_analyses || 0) + (a.research_reports || 0) + (a.trading_evaluations || 0)), a.since ? "since " + fmtDate(a.since) : "", "")
    );
    const gen = new Date(d.generated_at);
    const stamp = gen.toLocaleString("en-GB", { day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit", timeZoneName: "short" });
    $("asof").textContent = "Data as of " + stamp + " · updated automatically";
    $("footAsof").textContent = "Data as of " + stamp;
    const rb = $("ribbon");
    if (d.demo) { rb.hidden = false; rb.textContent = "DEMONSTRATION DATA — synthetic figures, not real performance"; }
    else if ((Date.now() - gen.getTime()) > 36 * 3600 * 1000) { rb.hidden = false; rb.className = "ribbon warn"; rb.textContent = "Data has not been refreshed since " + stamp; }
    document.querySelectorAll("[data-k]").forEach((n) => {
      const key = n.dataset.k; const v = a[key] != null ? a[key] : (d.risk || {})[key];
      n.textContent = num(v);
    });
  }

  function pickRange(series) {
    if (range === "all") return series;
    if (range === "ytd") { const y = series[series.length - 1].d.slice(0, 4); return series.filter((p) => p.d.slice(0, 4) === y); }
    return series.slice(-Number(range));
  }

  function renderChart() {
    const box = $("chart"); box.replaceChildren();
    const all = (DATA.series || []);
    if (all.length < 2) { box.append(el("p", { className: "chart-note" }, "Not enough history yet.")); return; }
    const pts = pickRange(all);
    // rebase both lines to 100 at the start of the visible range
    const b0 = pts.find((p) => p.b != null), p0 = pts[0].p;
    const P = pts.map((p) => ({ d: p.d, p: p.p / p0 * 100, b: p.b != null && b0 ? p.b / b0.b * 100 : null }));
    const W = box.clientWidth || 800, H = box.clientHeight || 340, m = { l: 46, r: 12, t: 12, b: 26 };
    const vals = P.flatMap((p) => [p.p, p.b]).filter((v) => v != null);
    let lo = Math.min(...vals), hi = Math.max(...vals); const pad = (hi - lo) * 0.08 || 1; lo -= pad; hi += pad;
    const x = (i) => m.l + (W - m.l - m.r) * (i / (P.length - 1)), y = (v) => m.t + (H - m.t - m.b) * (1 - (v - lo) / (hi - lo));
    const s = svg("svg", { viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none" });
    const g = svg("g", { class: "grid" }), ax = svg("g", { class: "axis" });
    const step = niceStep((hi - lo) / 5);
    for (let v = Math.ceil(lo / step) * step; v <= hi; v += step) {
      g.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }));
      const t = svg("text", { x: m.l - 8, y: y(v) + 4, "text-anchor": "end" }); t.textContent = v.toFixed(step < 1 ? 1 : 0); ax.append(t);
    }
    const ticks = Math.min(6, P.length);
    for (let k = 0; k < ticks; k++) {
      const i = Math.round(k * (P.length - 1) / Math.max(1, ticks - 1));
      const t = svg("text", { x: x(i), y: H - 6, "text-anchor": k === 0 ? "start" : k === ticks - 1 ? "end" : "middle" });
      t.textContent = new Date(P[i].d + "T12:00:00").toLocaleDateString("en-GB", { day: "numeric", month: "short" }); ax.append(t);
    }
    s.append(g, ax);
    const line = (key, color, w) => {
      let dstr = "", on = false;
      P.forEach((p, i) => { if (p[key] == null) { on = false; return; } dstr += (on ? "L" : "M") + x(i).toFixed(1) + " " + y(p[key]).toFixed(1); on = true; });
      return svg("path", { d: dstr, fill: "none", stroke: color, "stroke-width": w, "stroke-linejoin": "round", "vector-effect": "non-scaling-stroke" });
    };
    if (P.some((p) => p.b != null)) s.append(line("b", "var(--bench)", 1.6));
    s.append(line("p", "var(--navy)", 2.2));
    const cross = svg("line", { y1: m.t, y2: H - m.b, stroke: "#a8844a", "stroke-width": 1, visibility: "hidden" });
    s.append(cross); box.append(s);
    const tip = el("div", { className: "tip" }); tip.hidden = true; box.append(tip);
    box.onpointermove = (ev) => {
      const r = box.getBoundingClientRect(), px = (ev.clientX - r.left) / r.width * W;
      const i = Math.max(0, Math.min(P.length - 1, Math.round((px - m.l) / (W - m.l - m.r) * (P.length - 1))));
      const p = P[i]; cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
      tip.hidden = false; tip.style.left = Math.max(70, Math.min(r.width - 70, x(i) / W * r.width)) + "px"; tip.style.top = "8px";
      tip.textContent = fmtDate(p.d) + "  ·  Trader " + (p.p - 100 >= 0 ? "+" : "") + (p.p - 100).toFixed(1) + "%" + (p.b != null ? "  ·  S&P " + (p.b - 100 >= 0 ? "+" : "") + (p.b - 100).toFixed(1) + "%" : "");
    };
    box.onpointerleave = () => { cross.setAttribute("visibility", "hidden"); tip.hidden = true; };
    const last = P[P.length - 1];
    $("chartNote").textContent = "Both lines start at 100 on " + fmtDate(P[0].d) + ". Trader " + pct(last.p / 100 - 1) + (last.b != null ? ", S&P 500 " + pct(last.b / 100 - 1) : "") + " over the period shown.";
    box.setAttribute("aria-label", "Indexed return chart. " + $("chartNote").textContent);
  }

  function niceStep(raw) { const e = Math.pow(10, Math.floor(Math.log10(raw || 1))), f = raw / e; return (f < 1.5 ? 1 : f < 3 ? 2 : f < 7 ? 5 : 10) * e; }

  function row(label, a, b, klass) {
    const tr = el("tr"); tr.append(el("td", null, label), el("td", { className: klass || "" }, a));
    if (b !== undefined) tr.append(el("td", null, b)); return tr;
  }

  function renderStats() {
    const s = DATA.stats || {}, t = $("stats"); t.replaceChildren();
    const head = el("thead"), hr = el("tr"); hr.append(el("th", null, ""), el("th", null, "Trader"), el("th", null, "S&P 500")); head.append(hr);
    const body = el("tbody");
    body.append(
      row("Total return", pct(s.total_return), pct(s.benchmark_return), cls(s.total_return)),
      row("Year to date", pct(s.ytd_return), "", cls(s.ytd_return)),
      row("Maximum drawdown", pct(s.max_drawdown, 1, false), pct(s.benchmark_max_drawdown, 1, false)),
      row("Volatility (annualised)", s.volatility_annualised != null ? pct(s.volatility_annualised, 1, false) : "n/a (< 20 days)", ""),
      row("Best day", pct(s.best_day, 2), "", cls(s.best_day)),
      row("Worst day", pct(s.worst_day, 2), "", cls(s.worst_day)),
      row("Positive days", s.positive_days_pct != null ? (s.positive_days_pct * 100).toFixed(0) + "%" : "—", ""),
      row("Trading days", num(s.days), "")
    );
    t.append(head, body);
  }

  function renderMonthly() {
    const t = $("monthly"); t.replaceChildren();
    const head = el("thead"), hr = el("tr"); hr.append(el("th", null, ""));
    MONTHS.forEach((m) => hr.append(el("th", null, m))); hr.append(el("th", null, "Year")); head.append(hr);
    const body = el("tbody");
    Object.keys(DATA.monthly || {}).sort().reverse().forEach((y) => {
      const tr = el("tr"); tr.append(el("td", null, y));
      for (let m = 1; m <= 12; m++) { const v = DATA.monthly[y][m]; tr.append(el("td", { className: v == null ? "na" : cls(v) }, v == null ? "·" : pct(v, 1, false))); }
      const yv = DATA.monthly[y].year; tr.append(el("td", { className: cls(yv) }, pct(yv, 1, false))); body.append(tr);
    });
    t.append(head, body);
  }

  function renderRisk() {
    const r = DATA.risk || {}, g = $("riskGrid"); g.replaceChildren();
    const items = [
      [pct(r.risk_per_trade_pct, 0, false), "Risk per trade", "Position size is set so that a stop " + (r.stop_atr_multiple || 2) + "× the daily range away costs at most this share of equity."],
      [pct(r.max_position_pct, 0, false) + " / " + pct(r.high_conviction_position_pct, 0, false), "Position cap", "Largest single position; the higher cap applies only to high-conviction signals."],
      [num(r.max_open_positions), "Concurrent positions", "A hard ceiling. A new idea must displace the weakest holding."],
      [pct(r.daily_drawdown_limit_pct, 0, false), "Daily loss limit", "A drawdown beyond this level halts all new trading until reset."],
      ["1 : " + (r.target_reward_to_risk || 2.5), "Reward to risk", "Every entry has a defined stop and profit target, set by the framework, not by the model."],
      ["Regime filter", "Market conditions", "New purchases are restricted when the broad market trend and volatility turn hostile."],
      ["Cash account", "Settlement discipline", "Trades only with settled funds (T+2); no leverage, no short selling."],
      ["Anti-churn", "Cooldowns & chase guard", "No re-buying right after a sale; no chasing stocks that have already run sharply on the day."],
      ["Session only", "Operating hours", "Runs during the US market session, starting 30 minutes before the open; overnight stops protect holdings."],
      [num(r.universe_size), "Universe", "Names the agents may trade; everything else is out of bounds."],
    ];
    items.forEach(([big, h, p]) => { const c = el("div", { className: "rk" }); c.append(el("b", null, big), el("h4", null, h), el("p", null, p)); g.append(c); });
    const x = DATA.exposure;
    $("exposure").textContent = x && x.invested_pct != null ? "Currently " + (x.invested_pct * 100).toFixed(0) + "% of the account is invested across " + x.open_positions + " position" + (x.open_positions === 1 ? "" : "s") + "; the rest is cash. Individual holdings are not published." : "";
  }

  function renderNotes() {
    const ul = $("notes"); ul.replaceChildren();
    (DATA.quality || []).forEach((n) => ul.append(el("li", null, n)));
  }

  async function init() {
    try {
      const r = await fetch("data.json", { cache: "no-store" });
      if (!r.ok) throw new Error("HTTP " + r.status);
      DATA = await r.json();
    } catch (e) {
      $("asof").textContent = "Performance data is temporarily unavailable.";
      return;
    }
    renderHeader(DATA); renderStats(); renderMonthly(); renderRisk(); renderNotes(); renderChart();
    $("benchName").textContent = DATA.benchmark_name || "S&P 500";
    $("ranges").addEventListener("click", (ev) => {
      const b = ev.target.closest("button"); if (!b) return;
      range = b.dataset.r; [...$("ranges").children].forEach((c) => c.classList.toggle("on", c === b)); renderChart();
    });
    let t; window.addEventListener("resize", () => { clearTimeout(t); t = setTimeout(renderChart, 150); });
  }
  init();
})();
