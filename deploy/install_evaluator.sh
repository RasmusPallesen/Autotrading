#!/bin/bash
# =============================================================================
# Daily evaluation agent: runs once after the US close (16:45 ET, Mon-Fri), compares the day's trades
# with the closing prices, asks the language model for findings and change prompts, publishes the report at
#   https://trader.hookup.dk/evalueringer/   (always behind a login)
# and emails it.
#
# Usage (as root):
#   sudo bash deploy/install_evaluator.sh [--email you@example.com]
#   sudo bash deploy/install_evaluator.sh --disable
#
#   --email   recipient (written to EVALUATOR_EMAIL_TO in .env_trading). Without it the address already used
#             by the research alerts is used. Needs RESEND_API_KEY in .env_trading (already used for alerts).
#
# What it does (idempotent):
#   - trading-evaluator.service (oneshot, user `trader`, may read the journal for the warning summary)
#   - trading-evaluator.timer: Mon-Fri 16:45 America/New_York; a missed run is caught up after a reboot.
#     Holidays are skipped by the program itself (Alpaca calendar).
#   - LLM_BACKEND_EVALUATOR=cli in .env_trading when you have not chosen a backend (subscription, no API cost)
# Run it by hand:   sudo -u trader bash -c 'cd /home/trader/autotrading && set -a && . ../.env_trading && set +a &&
#                   .venv/bin/python -m evaluator.run --force --no-email'      (add --dry-run to only print)
# The trader site (deploy/install_trader_site.sh) must be installed to show the page.
# =============================================================================

set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/home/trader/autotrading}"
ENV_FILE="${ENV_FILE:-/home/trader/.env_trading}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
ANALYZE="${SYSTEMD_ANALYZE:-systemd-analyze}"
CAL="Mon..Fri 16:45 America/New_York"

EMAIL=""
DISABLE=0
die() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --email)   EMAIL="${2:-}"; shift 2 ;;
        --disable) DISABLE=1; shift ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
done
[ "$(id -u)" -eq 0 ] || [ -n "${ALLOW_NON_ROOT:-}" ] || die "run as root (sudo)"

if [ "$DISABLE" -eq 1 ]; then
    "$SYSTEMCTL" disable --now trading-evaluator.timer >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/trading-evaluator.service" "$UNIT_DIR/trading-evaluator.timer"
    "$SYSTEMCTL" daemon-reload
    echo "Evaluation timer removed (existing reports are kept)."
    exit 0
fi

[ -f "$ENV_FILE" ] || die "$ENV_FILE not found - run deploy/setup.sh first"
[ -d "$PROJECT_DIR/evaluator" ] || die "$PROJECT_DIR/evaluator missing - git pull first"
if [ -n "$EMAIL" ]; then
    echo "$EMAIL" | grep -Eq '^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$' || die "invalid --email"
fi
"$ANALYZE" calendar "$CAL" >/dev/null 2>&1 || die "this systemd does not accept '$CAL' (needs time-zone support in OnCalendar, systemd 235+)"
PY="$PROJECT_DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

# ── environment ──────────────────────────────────────────────────────────────
cp -p "$ENV_FILE" "$ENV_FILE.bak.evaluator"
if [ -n "$EMAIL" ]; then
    grep -vE '^(export )?EVALUATOR_EMAIL_TO=' "$ENV_FILE" > "$ENV_FILE.new" || true
    echo "export EVALUATOR_EMAIL_TO=\"$EMAIL\"" >> "$ENV_FILE.new"
    cat "$ENV_FILE.new" > "$ENV_FILE"; rm -f "$ENV_FILE.new"
fi
if ! grep -qE '^(export )?(LLM_BACKEND_EVALUATOR|LLM_BACKEND)=' "$ENV_FILE"; then
    echo 'export LLM_BACKEND_EVALUATOR="cli"' >> "$ENV_FILE"
    echo "Set LLM_BACKEND_EVALUATOR=cli (subscription)."
fi
grep -qE '^(export )?RESEND_API_KEY="?[^" ]' "$ENV_FILE" || echo "WARNING: RESEND_API_KEY is not set in $ENV_FILE - the report will be published but no email is sent."

# ── units ────────────────────────────────────────────────────────────────────
cat > "$UNIT_DIR/trading-evaluator.service" << UNITEOF
[Unit]
Description=Daily evaluation of the trading agents (after the US close)
After=network-online.target

[Service]
Type=oneshot
User=trader
SupplementaryGroups=systemd-journal
WorkingDirectory=$PROJECT_DIR
EnvironmentFile=$ENV_FILE
# The evaluation is about the LIVE account.
Environment=ALPACA_PAPER=false
ExecStart=$PY -m evaluator.run
TimeoutStartSec=900
NoNewPrivileges=true
PrivateTmp=true
UNITEOF
cat > "$UNIT_DIR/trading-evaluator.timer" << UNITEOF
[Unit]
Description=Run the daily evaluation Mon-Fri 16:45 US/Eastern

[Timer]
OnCalendar=$CAL
AccuracySec=30s
Persistent=true

[Install]
WantedBy=timers.target
UNITEOF

"$SYSTEMCTL" daemon-reload
"$SYSTEMCTL" enable --now trading-evaluator.timer

echo ""
echo "Done. Next run: $("$SYSTEMCTL" list-timers trading-evaluator.timer --no-pager 2>/dev/null | sed -n 2p || true)"
echo "Run it now for the latest trading day:  sudo systemctl start trading-evaluator.service   (log: journalctl -u trading-evaluator -n 40 --no-pager)"
echo "Report page: https://trader.hookup.dk/evalueringer/  (install with deploy/install_trader_site.sh if you have not)"
