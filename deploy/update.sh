#!/bin/bash
# =============================================================================
# Deploy latest code from GitHub to the VM.
# Run whenever you push updates to GitHub.
# Usage: bash update.sh
# Optionally restart services: bash update.sh --restart
#
# --restart restarts research, controller, news, dashboard and -- if they are currently
# running -- trading-paper and trading-live. A stopped agent is never started by this script
# (trading-live has Restart=no on purpose). A restart of trading-live drops its in-memory state
# (re-entry cooldowns, settlement tracker) and takes a minute to warm up; open positions keep
# their broker-side stops and the software stop-monitor resumes after the restart.
#   --no-live   with --restart: leave trading-live alone (restart it yourself later)
# =============================================================================

set -e

PROJECT_DIR="${PROJECT_DIR:-/home/trader/autotrading}"
RESTART=""
RESTART_LIVE=1
for arg in "$@"; do
    case "$arg" in
        --restart)  RESTART="--restart" ;;
        --no-live)  RESTART_LIVE=0 ;;
        -h|--help)  sed -n '2,16p' "$0"; exit 0 ;;
        *) echo "ERROR: unknown argument: $arg (use --restart and/or --no-live)" >&2; exit 1 ;;
    esac
done

echo "Pulling latest code from GitHub..."
cd "$PROJECT_DIR"
sudo -u trader git pull

echo "Updating dependencies..."
sudo -u trader .venv/bin/pip install -r requirements-agent.txt -q

# Self-hosted dashboard (deploy/install_dashboard.sh) has its own pinned venv
if [ -x ".venv-dash/bin/pip" ]; then
    sudo -u trader .venv-dash/bin/pip install -r requirements-dashboard.txt -q
fi

# External performance page: refresh the static files (data.json is written by its own timer)
SITE_DIR="${SITE_DIR:-/var/www/trader}"
if [ -d "$SITE_DIR" ] && [ -d "$PROJECT_DIR/trader_site/static" ]; then
    cp -rf "$PROJECT_DIR"/trader_site/static/. "$SITE_DIR/"      # static files only; data.json and evalueringer/data are written elsewhere
    chown -R trader:trader "$SITE_DIR" 2>/dev/null || true
    echo "Performance page files updated in $SITE_DIR"
fi

if [ "$RESTART" = "--restart" ]; then
    echo "Restarting services..."
    systemctl restart trading-research || true
    systemctl restart trading-controller || true
    systemctl is-active --quiet trading-news && systemctl restart trading-news || true
    systemctl is-active --quiet trading-dashboard && systemctl restart trading-dashboard || true
    systemctl is-active --quiet trading-logviewer && systemctl restart trading-logviewer || true
    # Paper/live: only restart if currently running (never start a stopped agent)
    systemctl is-active --quiet trading-paper && systemctl restart trading-paper || true
    if [ "$RESTART_LIVE" -eq 1 ]; then
        if systemctl is-active --quiet trading-live; then
            echo "Restarting trading-live (it was running)..."
            systemctl restart trading-live || echo "WARNING: trading-live failed to restart - check: journalctl -u trading-live -n 30"
        else
            echo "trading-live is not running - left stopped (start it yourself when ready)."
        fi
    else
        echo "trading-live left alone (--no-live)."
    fi
    echo "Services restarted"
fi

echo ""
echo "Update complete. $(git log -1 --format='%h %s')"
echo "Tip: run 'bash update.sh --restart' to restart services automatically (add --no-live to skip trading-live)"
