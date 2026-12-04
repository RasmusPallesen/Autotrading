"""Presentation of a finished report: the files the web page reads, and the email."""
import html
import json
import os
from pathlib import Path
from typing import List

SITE_URL = os.getenv("EVALUATOR_SITE_URL", "https://trader.hookup.dk/evalueringer/")


def _pct(v, d=1):
    return "–" if v is None else f"{v*100:+.{d}f}%"


def index_entry(report: dict) -> dict:
    s = report["summary"]
    return {"date": report["date"], "headline": (report.get("analysis") or {}).get("headline", ""),
            "equity_return": s.get("equity_return"), "spy_return": s.get("spy_return"), "realized_usd": s.get("realized_usd"),
            "buys": s.get("buys"), "sells": s.get("sells"), "source": (report.get("analysis") or {}).get("source")}


def write_site(reports: List[dict], site_dir: str) -> Path:
    """data/<date>.json for every report and data/index.json (newest first). Atomic per file."""
    data = Path(site_dir) / "evalueringer" / "data"
    data.mkdir(parents=True, exist_ok=True)

    def atomic(path: Path, obj):
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(obj, default=str, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)

    for r in reports:
        atomic(data / f"{r['date']}.json", r)
    atomic(data / "index.json", [index_entry(r) for r in sorted(reports, key=lambda x: x["date"], reverse=True)])
    return data


def email_subject(report: dict) -> str:
    s = report["summary"]
    ret = _pct(s.get("equity_return"), 2)
    return f"Evaluering {report['date']}: {ret} (S&P {_pct(s.get('spy_return'), 2)}), {s.get('buys', 0)} køb / {s.get('sells', 0)} salg"


def email_text(report: dict, url: str = SITE_URL) -> str:
    a, s = report.get("analysis") or {}, report["summary"]
    lines = [email_subject(report), "", a.get("headline", ""), ""]
    lines += [f"- {x}" for x in a.get("summary", [])]
    lines += ["", f"Realiseret: {s.get('realized_usd', 0):+.2f} USD | grønne køb ved lukning: {s.get('buys_green_at_close', 0)}/{s.get('buys', 0)} | "
              f"hold-til-lukning vs salg: {s.get('held_to_close_delta_usd', 0):+.2f} USD", ""]
    if a.get("findings"):
        lines.append("FUND")
        for f in a["findings"]:
            lines.append(f"* [{f['severity']}] {f['title']}\n  Evidens: {f['evidence']}\n  Forslag: {f['suggestion']}")
        lines.append("")
    for p in a.get("prompts", []):
        lines += [f"PROMPT-FORSLAG ({p['priority']}): {p['title']}", "-" * 60, p["prompt"], "-" * 60, ""]
    lines.append(f"Hele rapporten: {url}#{report['date']}")
    return "\n".join(lines)


def email_html(report: dict, url: str = SITE_URL) -> str:
    e = html.escape
    a, s = report.get("analysis") or {}, report["summary"]
    rows = "".join(
        f"<tr><td>{e(t['symbol'])}</td><td>{t['side']}</td><td>{t['time_et']}</td><td align=right>{t['price']:.2f}</td>"
        f"<td align=right>{_pct(t.get('return_to_close') if t['side']=='BUY' else t.get('realized'))}</td>"
        f"<td>{e(t.get('verdict', ''))}</td></tr>" for t in report.get("trades", [])[:30])
    findings = "".join(
        f"<li><b>[{e(f['severity'])}] {e(f['title'])}</b><br><span style='color:#555'>{e(f['evidence'])}</span><br>{e(f['suggestion'])}</li>"
        for f in a.get("findings", []))
    prompts = "".join(
        f"<h3 style='margin:18px 0 4px'>{e(p['title'])} <small style='color:#888'>({e(p['priority'])})</small></h3>"
        f"<pre style='white-space:pre-wrap;background:#f3f0e7;border:1px solid #d9d4c7;padding:10px;font:12px/1.45 monospace'>{e(p['prompt'])}</pre>"
        for p in a.get("prompts", []))
    bullets = "".join(f"<li>{e(x)}</li>" for x in a.get("summary", []))
    return f"""<div style="font:15px/1.5 Georgia,serif;color:#1c2430;max-width:720px">
<h2 style="margin:0 0 4px;color:#0b1f3a">Evaluering {e(report['date'])}</h2>
<p style="margin:0 0 12px;color:#5f6b7a">{e(a.get('headline', ''))}</p>
<ul>{bullets}</ul>
<p>Dagens afkast <b>{_pct(s.get('equity_return'), 2)}</b> · S&amp;P 500 {_pct(s.get('spy_return'), 2)} · realiseret <b>{s.get('realized_usd', 0):+.2f} USD</b> ·
køb grønne ved lukning {s.get('buys_green_at_close', 0)}/{s.get('buys', 0)}</p>
<table cellpadding=4 style="border-collapse:collapse;font:13px monospace"><tr><th align=left>Symbol</th><th align=left>Side</th><th align=left>ET</th><th>Kurs</th><th>Til luk./real.</th><th align=left>Vurdering</th></tr>{rows}</table>
<h3>Fund</h3><ol>{findings or '<li>Ingen</li>'}</ol>
<h3>Prompt-forslag</h3>{prompts or '<p>Ingen i dag.</p>'}
<p><a href="{e(url)}#{e(report['date'])}">Åbn hele rapporten</a></p></div>"""
