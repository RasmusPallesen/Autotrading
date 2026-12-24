# Cloud VM Deployment Guide

## Recommended: Hetzner Cloud (cheapest for EU)
- Go to hetzner.com/cloud
- Create account, add payment method
- Create server: Ubuntu 24.04, CX11 (2 vCPU, 2GB RAM) = €3.29/month
- Location: Nuremberg or Helsinki (closest to Copenhagen, good US latency)
- Add your SSH public key during creation
- Note your server IP address

## First-time setup

### 1. Connect to your VM
```bash
ssh root@YOUR_SERVER_IP
```

### 2. Run setup script
```bash
curl -o setup.sh https://raw.githubusercontent.com/RasmusPallesen/Autotrading/main/deploy/setup.sh
bash setup.sh
```

### 3. Fill in your secrets
```bash
nano /home/trader/.env_trading
```
Fill in all the values — Alpaca keys, Anthropic key, DATABASE_URL, NTFY topics etc.

### 4. Install systemd services
```bash
bash /home/trader/autotrading/deploy/install_services.sh
```

### 5. Use Linux controller (replaces agent_controller.py on VM)
```bash
cp /home/trader/autotrading/deploy/agent_controller_linux.py \
   /home/trader/autotrading/agent_controller.py
```

### 6. Start agents
```bash
sudo systemctl start trading-research
sudo systemctl start trading-controller
# Paper trading (when ready):
sudo systemctl start trading-paper
```

### 7. Check they're running
```bash
sudo systemctl status trading-research
sudo journalctl -u trading-research -f    # live log stream
```

---

## Deploying code updates

Every time you push to GitHub:
```bash
ssh root@YOUR_SERVER_IP
bash /home/trader/autotrading/deploy/update.sh --restart
```
`--restart` restarts research, controller, news and dashboard, and also `trading-paper` / `trading-live`
**if they are running** (a stopped agent is never started). Its in-memory state (re-entry cooldowns,
settlement tracker) resets, open positions keep their broker-side stops. Add `--no-live` to leave
`trading-live` alone and restart it yourself.

Or trigger it remotely via ntfy: `restart research`

---

## Useful VM commands

| Task | Command |
|---|---|
| Watch research logs live | `journalctl -u trading-research -f` |
| Watch paper agent logs | `journalctl -u trading-paper -f` |
| Check all service status | `systemctl status trading-*` |
| Restart research agent | `systemctl restart trading-research` |
| See last 50 log lines | `journalctl -u trading-research -n 50` |
| Check disk usage | `df -h` |
| Check memory | `free -h` |
| Check CPU | `htop` |

---

## News agent as a service

`news_agent.py` (real-time news -> trade signals) used to have no service and was started by hand, in practice as
**root**. That leaves root-owned files in the project, gives a network-facing agent more rights than it needs, and
`update.sh --restart` never restarted it, so it kept running old code. It now runs as `trading-news` under `trader`.

Migrating an already running, hand-started agent (as root):
```bash
ps -eo pid,user,cmd | grep news_agent          # note the PID and that USER is root
systemctl status <PID> --no-pager | head -8    # names its service, if it has one
systemctl disable --now <that service>         # if it is a service; otherwise:  kill <PID>
bash /home/trader/autotrading/deploy/install_news_service.sh --start
ps -eo user,cmd | grep news_agent              # must now show trader
journalctl -u trading-news -f
```
The script refuses to start while another `news_agent.py` is running (two instances would process every article, and
pay for it, twice), fixes root-owned files in the project, and only writes `trading-news.service`. It is safe to re-run.
From now on `update.sh --restart` restarts it too. Logs: `journalctl -u trading-news -f`.

The news agent stays on the paid API on purpose (small cost, latency-critical, bursty); see the subscription section.

---

## One-time database change: `research_signals.catalyst_type`

The news agent stores Claude's classification of each story (FDA_EVENT, GENERAL_NEWS, ...) so the trader can treat
`GENERAL_NEWS` as watch-only. The app's database role does **not own** `research_signals`, so it cannot add the column
itself. Symptom in the logs: `could not add catalyst_type column (must be owner of table research_signals)`. Until the
column exists the watch-only gate is **inactive** (only the conviction thresholds apply).

Run this once in the Supabase SQL editor (it runs as the table owner):
```sql
ALTER TABLE research_signals ADD COLUMN IF NOT EXISTS catalyst_type TEXT;
```
- Do it **after** this fix is deployed. Older code stamped every non-news signal `GENERAL_NEWS`, which the hot path
  would then have skipped. Now only news rows carry a catalyst; everything else stays NULL (= allowed).
- No default on purpose: existing rows become NULL, i.e. not blocked.
- The column is detected when a process starts, so afterwards restart `trading-research`, `trading-news` and the
  trading agent(s).

---

## Optional: Claude through your subscription instead of the paid API

All Claude calls (trading decisions, research, news) go through one client
(`llm/client.py`). By default it uses the API exactly as before. You can switch
each agent to use the `claude` command-line tool on this VM, which runs on your
Claude subscription (no per-token charge).

**Backends** (`LLM_BACKEND`, or per agent `LLM_BACKEND_TRADING`, `LLM_BACKEND_RESEARCH`, `LLM_BACKEND_NEWS_AGENT`):
- `api` — the paid API (default, unchanged behaviour)
- `hybrid` — subscription first; **on any failure it falls back to the API**, so a usage limit never leaves the agents blind (recommended)
- `cli` — subscription only, no fallback (agents get no answer while the plan is rate limited)

**One-time prerequisites on the VM** (as the `trader` user — the CLI login is per user):
```bash
sudo -u trader -i            # become trader
claude                       # then type /login and follow the prompts, then /exit
claude -p "reply with only OK" --output-format json --tools ""   # must print JSON with "result":"OK"
which claude                 # services have a minimal PATH: if this is not /usr/local/bin or ~/.local/bin,
                             # set LLM_CLI_PATH=<that path> in .env_trading (node must also be installed)
```

**Roll out gradually** — add to `/home/trader/.env_trading` (same `KEY=value` style as the rest of the file), restart, watch:
```bash
LLM_BACKEND_RESEARCH=hybrid            # 1st: research (slow, cached)
sudo systemctl restart trading-research
journalctl -u trading-research -f | grep -i "LLM"
```
Check the dashboard **Costs → Subscription vs API** table after a day (subscription share, API fallbacks, tokens). Then move
`LLM_BACKEND_TRADING=hybrid`, and the news agent **last** (it makes the most calls, 24/7).

**How it behaves**
- A rate limit, login problem or timeout pauses the CLI for 5–30 min (shared by all agents through `~/.llm_cwd/cli_cooldown.json`; delete the file to reset) and calls go to the API meanwhile.
- `ANTHROPIC_API_KEY` is deliberately removed from the CLI's environment: if the key were present the CLI would use it and bill the API instead of your plan. `--bare` is never used for the same reason.
- Each CLI call carries roughly 1,000+ tokens of Claude Code overhead that count toward your plan's usage limit, so measure the volume before moving everything. Count calls per agent today with
  `SELECT agent, date(ts), count(*) FROM api_usage GROUP BY 1,2 ORDER BY 2 DESC;`
- Check Anthropic's current terms for automated use of a subscription before relying on it long term.
- Tuning (optional): `LLM_CLI_TIMEOUT` (90 s), `LLM_CLI_CONCURRENCY` (2; each process uses ~230 MB), `LLM_CLI_COOLDOWN` (1800 s), `LLM_CLI_CWD`.
- Extended thinking is switched **off** for CLI calls (`MAX_THINKING_TOKENS=0`), matching the API path, which never used it. Measured on a research-sized prompt: with thinking on, ~600 hidden output tokens and ~2x latency (all counting against your plan). Override with `LLM_CLI_MAX_THINKING_TOKENS` only if you want it back.
- Without a key, only `LLM_BACKEND_*=cli` can start; `api` and `hybrid` need `ANTHROPIC_API_KEY` (hybrid for the fallback).

---

## Trading agent on the subscription (`LLM_BACKEND_TRADING=cli`)

Verified against the real CLI with the agent's own prompt and parser on synthetic markets: 6/6 valid decisions,
no parse failures, 2.8-3.6 s per decision, ~3,600 tokens in and ~180 out per call, usage logged as `sub:`.

```bash
printf '\nLLM_BACKEND_TRADING=cli\n' >> /home/trader/.env_trading
# trading-live and trading-paper share this file, so the setting applies to both
```
Start/restart the agent only when you have checked the account (see below). On startup the log shows the
backend and the hot-queue cap: `Claude backend: cli | hot-queue decisions per tick: 2`.

**What happens when the subscription is unavailable.** In `cli` mode a failed or rate-limited call returns **HOLD**
for that symbol: no new trade, nothing sold on the model's say-so. It does not touch protection: regular-hours entries
carry an Alpaca bracket (stop and target live at the broker) and the software stop-monitor does not use Claude at all.
After a rate limit the CLI pauses for 30 minutes (`~/.llm_cwd/cli_cooldown.json`, shared by all agents).
`hybrid` would fall back to the API instead; use it only if the API key works.

**Why the hot queue is capped at 2 decisions per 5-second tick on `cli`/`hybrid`** (10 on `api`; override with
`HOT_QUEUE_MAX_PER_TICK`). The loop is single-threaded and every decision blocks for ~3-4 s, so a long queue would hold up the
rest of the tick, including the stop-monitor. Events that wait more than 90 s are discarded as stale anyway. The cap now
counts every decision, HOLD included; it used to count only trades, so it never bounded the number of Claude calls.

**Calls that cannot lead to a trade are skipped.** On its first night on the subscription the agent spent 25 calls
(~125,000 tokens) on one sweep while the account was fully invested (buying power $0.38): every answer was HOLD
because nothing could be bought. An **unheld** symbol is now skipped when `max(cash, buying power)` is under the $10
minimum trade (the same test the risk manager applies) and no cash can be freed. Cash is only freed by rotation (sell the
weakest holding), which happens only in the regular session and only when the account is at `max_open_positions`.
Held symbols are always evaluated, funded accounts are unaffected, and the sweep, hot queue and news path all use the
same rule. In the log: `Skipping Claude for N unheld symbol(s): cannot be funded ...`.

**Plan usage.** The agent made 100-220 decisions per trading day in September, i.e. roughly 0.4-0.8 M tokens per day on its own,
on top of research and news, and it shares your plan's limits with your own use. Watch **Costs -> Subscription vs API** and
claude.ai usage for the first days. Memory: each running CLI call is ~230 MB; research, news and trading each allow 2
concurrent calls (`LLM_CLI_CONCURRENCY`), so check `free -h` on the 4 GB server.

**Before (re)starting `trading-live`** (it has `Restart=no` and trades the live account; nothing has been logged since 21 Sep):
1. Look at the account in Alpaca: open positions, open orders, and whether old bracket legs are still working.
2. `systemctl is-active trading-research trading-news` should both be `active`.
3. Start it when the market is calm, then `journalctl -u trading-live -f` and confirm the backend line and the first decisions.

---

## Optional: US politician trades (STOCK Act)

The research agent fetches congressional trade disclosures every ~6 hours into its own table and the dashboard
shows them under **Signals → Politician Trades**. Disclosures arrive up to 45 days after the trade, so this is a
slow signal: the trader only uses it as a small capped boost (+0.05 per net-buying politician, max +0.10, for sweep
admission) and as context in the AI prompt. It never triggers a trade.

- Edit `politicians.json` to set how much each politician counts (default weight 1.0).
- Feeds: set `CONGRESS_HOUSE_URL` / `CONGRESS_SENATE_URL` to a JSON list of transactions. **The built-in defaults (the old
  community "Stock Watcher" S3 buckets) now answer `AccessDenied`**, so you must point these at a working source,
  otherwise no data is stored (the agent just logs a warning).
- Test a source without writing anything: `cd /home/trader/autotrading && sudo -u trader .venv/bin/python -m data.congress_monitor` (prints what the feeds return).

---

## Optional: dashboard on your own domain (e.g. dashboard.hookup.dk)

Streamlit Community Cloud cannot serve a custom domain, so the dashboard can
instead run on this VM behind Caddy (automatic HTTPS, password-protected).

1. At your domain registrar, create an **A record**: `dashboard.hookup.dk` → the VM's public IPv4.
2. As root on the VM:
   ```bash
   bash /home/trader/autotrading/deploy/install_dashboard.sh \
        --domain dashboard.hookup.dk --user admin --live   # or --paper
   ```
   `--live`/`--paper` is **required**: the dashboard's "close position" button trades
   that Alpaca account. You are asked for a password (min. 12 characters).
3. Verify: `curl -sI https://dashboard.hookup.dk | head -1` → `401` without login, `200` with.

Notes:
- Streamlit listens on `127.0.0.1:8501` only; the firewall opens just ports 80/443.
- The Streamlit Cloud app keeps working until you retire it — switch over once the new URL works.
- `update.sh` keeps the dashboard's own venv (`.venv-dash`, pinned in `requirements-dashboard.txt`) up to date and restarts it with `--restart`.
- The script refuses to overwrite a Caddyfile it did not create.
- Re-run the script to change the password or switch `--live`/`--paper`.

---

## Cost breakdown

| Service | Monthly cost |
|---|---|
| Hetzner CX11 VM | €3.29 |
| Anthropic API (estimated) | ~$30-40 |
| Supabase (free tier) | $0 |
| ntfy.sh | $0 |
| Streamlit Cloud | $0 |
| **Total** | **~€35/month** |

---

## Security notes

- The VM runs a firewall allowing SSH only (plus ports 80/443 if you install the self-hosted dashboard)
- The `.env_trading` file is chmod 600 (readable only by trader user)
- The `trader` user has no sudo access by default
- Live trading service does NOT auto-restart (requires manual start for safety)
- Never commit secrets to GitHub — they live only in `.env_trading` on the VM


## Self-hosted ntfy (no message quota)

ntfy.sh allows ~250 messages per day per IP. When it is used up, every publish returns
`HTTP 429 daily message quota reached`: the agents' notifications and the replies to your
iPhone commands are silently dropped (commands still arrive, replies do not).

```bash
# 1. DNS: A record  ntfy.hookup.dk -> the server's IPv4
# 2. Caddy must exist (deploy/install_dashboard.sh), then:
sudo bash deploy/install_ntfy.sh --domain ntfy.hookup.dk --user rasmus
```

The script installs ntfy behind Caddy, denies anonymous access, creates the login and an access
token, writes `NTFY_BASE_URL` / `NTFY_TOKEN` to `.env_trading`, and restarts only
`trading-controller`. Restart `trading-live` yourself when you are ready.
On the phone: ntfy app -> Settings -> default server `https://ntfy.hookup.dk`, add the user, and
subscribe to both topics again on that server. Shortcuts that publish commands must use the new
URL and login.

Note: the `trading-controller` unit starts `agent_controller.py`, not `agent_controller_linux.py`.

## Run trading-live only around the trading day

```bash
sudo bash deploy/install_live_schedule.sh --enable     # --disable to go back to manual, --status to inspect
```

`trading-live` is then started Mon-Fri 09:00 US/Eastern (30 minutes before the 09:30 open, DST handled by
systemd) and stops itself at the close. It asks the Alpaca clock every minute (`TRADING_SESSION_ONLY=1`,
set by a drop-in), so holidays and early-close days are handled: on a holiday it starts, sees that the
market does not open soon, and exits. A backstop timer stops it at 16:10 ET. Starting it by hand outside
the window exits immediately; run `--disable` first if you want to run it outside the window.

`update.sh --restart` restarts `trading-live` only while it is running, so an update at night simply lets
the 09:00 timer start the new code.

**Overnight protection:** while the agent is down there is no software stop-monitor. At the close it
therefore places a GTC stop-market order (`client_order_id` starting `protect-`) on every long position that
has no working GTC stop (pre-market entries have no bracket; bracket legs may expire with the day). The next
start-up cancels these orders and the stop-monitor takes over again. A gap below the stop fills at the open.
Check what it did with `journalctl -u trading-live | grep -i protective`.

## Agent logs on the web (`https://ntfy.hookup.dk/logs/`)

A read-only page with the logs of the agents (live trading, research, news, controller, paper):
tabs with run status and 24 h warning/error counts, level filter, quick filters (Trades / Blocked /
Decisions), search (`buy|sell` = either word), time window, live tail, wrap and download. Works on a phone.

```bash
# needs deploy/install_ntfy.sh first
sudo bash deploy/install_logviewer.sh --domain ntfy.hookup.dk --user logs
```

It installs the `trading-logviewer` service (user `trader`, 127.0.0.1:8765, may read the systemd journal
only) and adds `/logs*` to the ntfy site in Caddy behind HTTPS and basic auth; ntfy keeps working on every
other path. Only the listed units can be read, secrets (API keys, tokens, passwords, database URLs) are
masked in every line, and log text is never rendered as HTML. Remove with `install_logviewer.sh --disable`.
Run `update.sh --restart` after code changes (it restarts the viewer if it runs).

## External performance page (`https://trader.hookup.dk`)

A static, classic-finance styled page that presents what the three agents do and how the live account
has performed (indexed return vs S&P 500, drawdown, volatility, monthly returns, activity counters, the
risk framework). Built for outside readers.

```bash
# DNS: A record trader.hookup.dk -> server IPv4, then ONE of:
sudo bash deploy/install_trader_site.sh --domain trader.hookup.dk --private --user viewer   # password-protected
sudo bash deploy/install_trader_site.sh --domain trader.hookup.dk --public                  # open to everyone
```

- **Privacy:** `trader-site-data.timer` (every 30 min) runs `trader_site/build_data.py`, which writes
  `/var/www/trader/data.json` with aggregates only (no symbols, positions, orders or keys; absolute account
  size only if `TRADER_SITE_SHOW_EQUITY=1`). The web server serves static files and never touches the
  database or the broker.
- **Numbers:** returns come from the broker's daily equity history, time-weighted so deposits/withdrawals
  are not shown as performance (if the broker returns no cash-flow data the page says so). The `executions`
  table is deliberately not used (intended notionals, not fills).
- `update.sh` refreshes the static files; `install_trader_site.sh --disable` removes the site.
- **Review the copy and disclosures (`trader_site/static/index.html`) before using `--public`.**

## Fractional buys and the watchlist additions (SPCX, ANT)

When one whole share costs more than the sized position (about $17-25 on a ~$170 account), the agent now
buys a **fraction of a share** with a notional market order, in regular hours only and only if the broker
lists the symbol as `fractionable` (new listings often are not yet; those are skipped with a warning).
Alpaca allows no bracket on fractional orders, so these positions have **no broker-side stop**:
- while the agent runs, the software stop-monitor (every ~5 s) enforces the stop and target;
- overnight, a fractional-only position cannot get a protective stop (the log says `OVERNIGHT RISK`); a
  position with at least one whole share gets a stop for the whole shares only.
Set `FRACTIONAL_BUYS=0` in `.env_trading` (and restart `trading-live`) to go back to whole shares only.
`SPCX` (SpaceX, Nasdaq) and `ANT` (Anthropic, Nasdaq) were added to `watchlist.json` (57 symbols).

## When the news and research agents work

The two agents stay running as services but only spend LLM calls inside their windows, driven by the Alpaca
market calendar (holidays and early closes included):

| Agent | Active | Notes |
|---|---|---|
| News | 04:00-20:00 ET on trading days | Outside the window stories are dropped (the stream has no history). |
| Research | prep run 07:30 ET, normal cycles 09:30-close, one run at close + 30 min | Idle otherwise, including weekends. |
| Trading | 09:00-16:00 ET (`install_live_schedule.sh`) | |

The analysis cache is now one entry per symbol, re-used for up to 10 hours (`ANALYSIS_CACHE_TTL_HOURS`) and
redone earlier only when new news, filings or insider buys have arrived (it used to redo every symbol at each
4-hour boundary). `SCHEDULE_ENABLED=0` in `.env_trading` restores the old 24/7 behaviour; `NEWS_WINDOW_START` /
`NEWS_WINDOW_END`, `RESEARCH_PREP_TIME` and `RESEARCH_POST_DELAY_MIN` adjust the times. Restart both services
(`update.sh --restart`). The first research prep run re-analyses every symbol once (old cache entries are keyed
differently), so expect one full cycle of calls.

## Daily evaluation agent (`https://trader.hookup.dk/evalueringer/`)

Runs once a day at 16:45 ET (Mon-Fri; holidays skipped via the Alpaca calendar) and:
1. pulls the day's fills from the broker (including broker-side stop/target fills), pairs each sale with its buy (FIFO, 10-day look-back)
   and compares every price with the **closing price** (consolidated SIP feed, IEX fallback), the best/worst move after the fill, the day's range and VWAP;
2. lists what did not become a trade: approved BUYs without an order, blocked BUYs with the stock's day return;
3. summarises usage and repeated log warnings per agent;
4. asks the language model (subscription CLI, `LLM_BACKEND_EVALUATOR=cli`) for findings and **ready-to-paste change prompts**; without the model the
   rule-based flags are still reported;
5. stores the report in the `evaluations` table, writes the page data to `/var/www/trader/evalueringer/data/`, and emails it (Resend).

```bash
sudo bash deploy/install_evaluator.sh --email you@example.com      # timer + service
sudo bash deploy/install_trader_site.sh --domain trader.hookup.dk --private|--public   # page (re-run to publish the new files)
sudo systemctl start trading-evaluator.service                     # run it now for the latest trading day
```
The evaluation pages contain symbols, prices and positions, so `/evalueringer` is **always** behind a login, also when the rest of the
site is public (`--eval-user`, separate password). Redo a day: `python -m evaluator.run --date 2026-12-03 --force --no-email`.
The report is only as good as its inputs: one day is a small sample, and the model is told to separate repeated patterns from single observations.

## LLM budget and rate-limit awareness (trading agent)

The subscription has a usage limit shared by all agents (and your own use). On 4 Dec the trading agent alone used 4.56 M tokens in
1,202 calls before 13:00 ET and the CLI was then paused ("rate limit / usage limit") for the rest of the session. Now:
- **Daily budget** (`TRADING_DAILY_TOKEN_BUDGET`, default 2,500,000 tokens, counted from `api_usage` since midnight ET): below 70 % everything runs;
  70-100 % only held positions and news-triggered evaluations (no scans of unheld symbols); 100-120 % only held positions; above 120 % no calls.
  Mode changes are logged as `LLM budget: CONSERVE ...`.
- **Pause awareness**: while the pure subscription backend (`LLM_BACKEND_TRADING=cli`) is paused the sweep, hot path, mini loop and news path skip
  their work (no data fetches, no per-symbol error lines); one `LLM paused (...)` warning every 10 minutes. With `hybrid` the client falls back to the API itself.
- **Per-symbol throttle** in the hot path: at most one evaluation per unheld symbol per 5 minutes (2 minutes for held ones).
- Stops, targets and broker orders never use the model (`_check_software_stops` has no LLM access; a test enforces this), so a paused or exhausted
  LLM costs discretionary entries and exits only. Retrying a usage limit with a short back-off would not help (the limit lasts hours; the client already
  pauses the CLI for 30 minutes).

## Re-entry cooldown and minimum hold

- `MODEL_SELL_COOLDOWN` (60 min after ANY sale of a symbol) and `REENTRY_COOLDOWN` (30 min after a software stop-out) are two trackers; both are
  checked before every BUY (sweep, mini loop, hot path, news path). A blocked buy logs `MODEL_SELL_COOLDOWN active for X, 1800s remaining`.
- The tracker is rebuilt at start-up from the `executions` table and the broker's sell fills, and refreshed from the broker (max every 30 s) when a buy is
  attempted, so a restart, a broker-side stop/target fill or a manual sale also starts the cooldown.
- `MIN_HOLD_BEFORE_MODEL_SELL` (default 1800 s, `0` = off): a SELL decided by the model within 30 minutes of the buy is ignored (sweep, mini loop, hot path,
  rotation). Not affected: stops and targets, news-triggered sells, and a holding that is already down 3 % or more.


## Token budgets for all three agents (2.0 M tokens/day by default)

`TRADING_DAILY_TOKEN_BUDGET` (default 1.2 M; tiers from the section above), `RESEARCH_DAILY_TOKEN_BUDGET` (0.5 M) and `NEWS_DAILY_TOKEN_BUDGET` (0.3 M),
counted per agent from `api_usage` since midnight ET. Research and news stop at 100 %: no deep cycle / no article is analysed until midnight (a prep or post
research run is retried, not skipped). Both agents also skip all work while the subscription CLI is paused; the breaker file in `~/.llm_cwd` is shared by every
agent on the host, so one usage-limit response pauses everybody for 30 minutes. That is logged once as `LLM CLI PAUSED until HH:MM:SS`, then once per 10 minutes
per agent. Stops, targets and protective stops never use the model. The decision prompt warns above `LLM_PROMPT_WARN_TOKENS` (default 2500; a normal prompt is ~1000)
and the research summary is capped at 600 characters.

## Rationale check and decision context

Every BUY now stores `ctx` (price, running VWAP, `vs_vwap`, RSI, volume ratio, bar age: the numbers the model was shown) in `executions.extra_json`.
`validate_rationale_vs_snapshot` compares explicit claims in the model's rationale ("1.08% below VWAP", "RSI 37.6", "oversold") with that snapshot.
`RATIONALE_CHECK` in `.env_trading`: `log` (default; warns `rationale_mismatch` and records it, never blocks), `block` (the BUY is not executed) or `off`.
The daily evaluation uses the stored `ctx` (`vs_vwap_at_decision`) and flags `rationale_vs_context`; its `vs_day_vwap` is the entry against the whole day's VWAP at the
close and is not what the model saw. Turn on `block` only when the evaluations show real mismatches.

Independently of `log`/`block`, a BUY whose rationale quotes an RSI more than `RSI_REJECT_POINTS` (15) from the snapshot is turned into a HOLD when
its confidence (after the sector boost) is below `RSI_REJECT_BELOW_CONFIDENCE` (0.75); at or above it the BUY goes through and is only flagged.
Logged as `BUY rejected, REASON: ...` / `BUY allowed despite wrong RSI: ...`; rejected sweep BUYs are listed under blocked buys in the evaluation.
`RSI_REJECT_POINTS=0` or `RATIONALE_CHECK=off` switches it off. The order also stores the model's own rationale and confidence, so the evaluation
no longer compares a hot-path order with an older journalled rationale.

## Research without the model: cache-only cycles

When the research budget is used up (until midnight ET) or the CLI is paused during the session, the deep cycle still runs (scanners, filings,
technical and momentum signals) but in **cache-only** mode: each symbol gets its last cached verdict (up to `CACHE_FALLBACK_MAX_AGE_HOURS`, default 24;
older than the 10 h cache age it is labelled "[Cached analysis, N h old - model unavailable]") and no tokens are spent. A symbol without a cached verdict
gets no report, so its active signal is left alone. The same applies when a single analysis fails: before, a failure produced a NEUTRAL 0 % report that
overwrote the existing signal. A prep/post run during a CLI pause is retried a minute later instead. The evaluation counts these events under `notable`
(`cache-only`, `cached verdict`, `budget used up`, `LLM CLI PAUSED`).

## Sale confirmation when research is bullish

"Mini-exit" has no price threshold: it is the model answering SELL in the mini loop (every 3 min per held position), the hot path or the
sweep. When the symbol's active research signal is BULLISH with conviction >= `SELL_CONFIRM_CONVICTION` (default 0.60), the first SELL is
held back (`mini-exit delayed: active bullish conviction 0.65, awaiting a confirming SELL`) and executed only when the model answers SELL again
within 20 minutes; any HOLD/BUY in between cancels it. Not delayed: stops and targets (separate monitor and broker orders), news-triggered sales,
holdings already down 3 % or more, symbols without a bullish thesis. `SELL_CONFIRM_CONVICTION=0` switches it off.

## Buy guard: stale bars, volume and hedged rationales

Every approved BUY (sweep, mini loop, hot path, news) is refused when
- the newest bar is older than `MAX_BAR_AGE_MIN_BUY` minutes (60): it is from an earlier session and the price is not current
  (GNSS 16 Dec was bought on a bar 1030 min old);
- the volume behind the price is thin: the single-bar `volume_ratio` or the 5-bar `volume_ratio_5` (mean of the last 5 one-minute bars /
  20-bar average) below `MIN_VOLUME_RATIO_BUY` (0.5) or, for news-triggered buys, `MIN_VOLUME_RATIO_NEWS_HOT` (0.5); both must clear
  the floor when present;
- the model's own rationale advises waiting ("wait for confirmation", "better to wait", "hold off", "before entering", ...).
  `BLOCK_HEDGED_BUYS=0` switches that part off.
Missing data never blocks; a threshold of 0 switches its check off. Each block is logged as WARNING
(`BUY blocked: stale bar: bar_age_min 1030.7 > 60 (news_hot)`) and journalled as a rejected BUY decision with
`approval_reason = "blocked: <reason> (<source>)"`, so the daily evaluation lists it under blocked buys. Both volume figures and the bar
age are stored in the order context (`ctx.volume_ratio`, `ctx.volume_ratio_5`, `ctx.bar_age_min`).
