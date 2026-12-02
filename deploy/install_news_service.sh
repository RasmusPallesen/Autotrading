#!/bin/bash
# =============================================================================
# Install the news agent as a proper systemd service that runs as `trader`.
#
# Why: news_agent.py had no service in the repo, so it was started by hand --
# in practice as root. That leaves root-owned files (logs, __pycache__) in
# trader's project directory, runs a network-facing agent with more rights than
# it needs, and means `update.sh --restart` never restarts it, so it keeps
# running old code.
#
# Usage (as root):
#   bash deploy/install_news_service.sh             install + enable, do not start
#   bash deploy/install_news_service.sh --start     ... and start it
#
# Idempotent. Only writes trading-news.service; it never touches the other units.
# With --start it refuses to run while another news_agent.py is already running:
# two instances would process every article twice and pay for it twice.
# =============================================================================

set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/home/trader/autotrading}"
ENV_FILE="${ENV_FILE:-/home/trader/.env_trading}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
RUN_USER="${RUN_USER:-trader}"
VENV_PY="$PROJECT_DIR/.venv/bin/python"
UNIT="$UNIT_DIR/trading-news.service"

START=0
for arg in "$@"; do
    case "$arg" in
        --start) START=1 ;;
        -h|--help) sed -n '2,19p' "$0"; exit 0 ;;
        *) echo "ERROR: unknown argument: $arg (see --help)" >&2; exit 1 ;;
    esac
done

die() { echo "ERROR: $*" >&2; exit 1; }

if [ "${SKIP_ROOT_CHECK:-0}" != "1" ] && [ "$(id -u)" -ne 0 ]; then
    die "run as root (sudo)"
fi
[ -d "$PROJECT_DIR" ] || die "$PROJECT_DIR not found - run deploy/setup.sh first"
[ -f "$PROJECT_DIR/news_agent.py" ] || die "news_agent.py missing in $PROJECT_DIR - git pull first"
[ -x "$VENV_PY" ] || die "$VENV_PY not found - run deploy/setup.sh first"
[ -f "$ENV_FILE" ] || die "$ENV_FILE not found - run deploy/setup.sh first"

# Refuse early (before changing anything) if a start would create a second instance.
# If our own service is already the one running, a re-run just restarts it.
# Only real python processes running the file (an editor or `tail` that merely mentions it must not count).
running_pids() { pgrep -f "[p]ython[0-9.]*( +-[^ ]+)* +[^ ]*news_agent\.py( |\$)" 2>/dev/null | grep -vx "$$" || true; }
SERVICE_ACTIVE=0
if "$SYSTEMCTL" is-active trading-news 2>/dev/null | grep -qx active; then
    SERVICE_ACTIVE=1
fi
if [ "$START" -eq 1 ] && [ "$SERVICE_ACTIVE" -eq 0 ]; then
    existing="$(running_pids)"
    if [ -n "$existing" ]; then
        echo "A news_agent.py process is already running (PID: $(echo "$existing" | tr '\n' ' '))." >&2
        echo "Starting a second one would process every article twice. Stop the old one first:" >&2
        echo "    systemctl status $(echo "$existing" | head -1) --no-pager | head -8   # names its service, if any" >&2
        echo "    systemctl disable --now <that service>      # if it is a service" >&2
        echo "    kill $(echo "$existing" | head -1)                          # otherwise" >&2
        echo "then run this script again with --start." >&2
        exit 2
    fi
fi

echo "Writing $UNIT ..."
cat > "$UNIT" << SVCEOF
[Unit]
Description=Trading Agent — News Sentiment Agent
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=300
StartLimitBurst=5

[Service]
Type=simple
User=$RUN_USER
# news_agent.py writes logs/news_agent.log relative to the working directory.
WorkingDirectory=$PROJECT_DIR
EnvironmentFile=$ENV_FILE
ExecStart=$VENV_PY $PROJECT_DIR/news_agent.py
Restart=on-failure
RestartSec=30
StandardOutput=journal
StandardError=journal
SyslogIdentifier=trading-news

# news_agent.py handles SIGTERM and shuts down cleanly
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
SVCEOF

# Files created while the agent ran as root must belong to the service user, or it
# cannot append to its own log / write its caches. "user:" = that user's login group.
if [ "$(id -u)" -eq 0 ] && id "$RUN_USER" >/dev/null 2>&1; then
    before="$(find "$PROJECT_DIR" -user root 2>/dev/null | wc -l | tr -d ' ')"
    if [ "$before" -gt 0 ]; then
        find "$PROJECT_DIR" -user root -exec chown "$RUN_USER:" {} + \
            || echo "WARNING: could not change ownership of some files in $PROJECT_DIR"
    fi
    after="$(find "$PROJECT_DIR" -user root 2>/dev/null | wc -l | tr -d ' ')"
    echo "Root-owned files in $PROJECT_DIR: $before before, $after after"
else
    echo "NOTE: user '$RUN_USER' not found - skipped ownership fix"
fi

"$SYSTEMCTL" daemon-reload
"$SYSTEMCTL" enable trading-news

if [ "$START" -eq 1 ]; then
    "$SYSTEMCTL" restart trading-news      # starts it if stopped, picks up unit changes if running
    sleep 3
    "$SYSTEMCTL" --no-pager --lines=0 status trading-news | sed -n '1,4p' || true
    echo ""
    echo "Started. Check:"
    echo "  systemctl is-active trading-news"
    echo "  ps -eo user,cmd | grep news_agent        # must show $RUN_USER, not root"
    echo "  journalctl -u trading-news -f"
else
    echo ""
    echo "Installed and enabled, NOT started. Stop any old news_agent.py first, then:"
    echo "  bash $0 --start"
fi
