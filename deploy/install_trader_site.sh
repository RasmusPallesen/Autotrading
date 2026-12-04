#!/bin/bash
# =============================================================================
# External performance page:  https://trader.hookup.dk
#
# Usage (as root):
#   sudo bash deploy/install_trader_site.sh --domain trader.hookup.dk --private [--user viewer]
#   sudo bash deploy/install_trader_site.sh --domain trader.hookup.dk --public
#   sudo bash deploy/install_trader_site.sh --disable
#
#   --private   behind HTTP basic auth (password asked for, >= 12 characters, or LOG_PASSWORD_HASH)
#   --public    open to everyone. Choose one of the two explicitly; there is no default.
#   Re-run with the other flag to switch.
#   /evalueringer (the daily trade evaluations: symbols, prices, positions) is ALWAYS behind a login, even
#   with --public. In --private mode the same login covers it; with --public it asks for a separate login
#   (--eval-user, default rasmus; password prompt or EVAL_PASSWORD_HASH).
#
# Before running: DNS A record  <domain> -> this server's public IPv4.
#
# What it does (idempotent):
#   - copies trader_site/static to /var/www/trader (the web root; static files only)
#   - installs trader-site-data.timer: every 30 minutes the service builds data.json (aggregates
#     only: indexed returns, risk statistics, activity counters; no symbols, positions or keys)
#   - adds /etc/caddy/conf.d/trader.caddy (HTTPS, security headers, no-store for data.json)
#   - validates Caddy and restores the previous files if it rejects the configuration
# The web server never talks to the database or the broker; only the timer job does.
# =============================================================================

set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/home/trader/autotrading}"
ENV_FILE="${ENV_FILE:-/home/trader/.env_trading}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
CADDY_DIR="${CADDY_DIR:-/etc/caddy}"
SITE_DIR="${SITE_DIR:-/var/www/trader}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
CADDYFILE="$CADDY_DIR/Caddyfile"
SITE_CONF="$CADDY_DIR/conf.d/trader.caddy"
IMPORT_LINE="import /etc/caddy/conf.d/*.caddy"

DOMAIN=""
MODE=""
AUTH_USER="viewer"
EVAL_USER="rasmus"
DISABLE=0

die() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --domain)  DOMAIN="${2:-}"; shift 2 ;;
        --private) MODE="private"; shift ;;
        --public)  MODE="public"; shift ;;
        --user)    AUTH_USER="${2:-}"; shift 2 ;;
        --eval-user) EVAL_USER="${2:-}"; shift 2 ;;
        --disable) DISABLE=1; shift ;;
        -h|--help) sed -n '2,27p' "$0"; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
done
[ "$(id -u)" -eq 0 ] || [ -n "${ALLOW_NON_ROOT:-}" ] || die "run as root (sudo)"

if [ "$DISABLE" -eq 1 ]; then
    "$SYSTEMCTL" disable --now trader-site-data.timer >/dev/null 2>&1 || true
    rm -f "$UNIT_DIR/trader-site-data.service" "$UNIT_DIR/trader-site-data.timer" "$SITE_CONF"
    "$SYSTEMCTL" daemon-reload
    command -v caddy >/dev/null 2>&1 && "$SYSTEMCTL" reload caddy 2>/dev/null || true
    echo "Site removed from Caddy and the data timer disabled. Files in $SITE_DIR are left in place."
    exit 0
fi

[ -n "$DOMAIN" ] || die "--domain is required, e.g. --domain trader.hookup.dk"
echo "$DOMAIN" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$' || die "invalid domain: $DOMAIN"
[ -n "$MODE" ] || die "choose --private (password) or --public (open to everyone) explicitly"
echo "$AUTH_USER" | grep -Eq '^[A-Za-z0-9_.-]+$' || die "invalid --user (letters, digits, _ . - only)"
echo "$EVAL_USER" | grep -Eq '^[A-Za-z0-9_.-]+$' || die "invalid --eval-user (letters, digits, _ . - only)"
command -v caddy >/dev/null 2>&1 || die "Caddy is not installed (deploy/install_dashboard.sh or install_ntfy.sh installs it)"
[ -f "$CADDYFILE" ] || die "$CADDYFILE missing"
[ -f "$ENV_FILE" ] || die "$ENV_FILE not found - run deploy/setup.sh first"
[ -d "$PROJECT_DIR/trader_site/static" ] || die "$PROJECT_DIR/trader_site/static missing - git pull first"
PY="$PROJECT_DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

# ── DNS sanity check (warn only) ─────────────────────────────────────────────
SERVER_IP="$(curl -4 -fsS --max-time 8 https://api.ipify.org 2>/dev/null || true)"
DNS_IP="$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk 'NR==1{print $1}' || true)"
if [ -z "$DNS_IP" ]; then
    echo "WARNING: $DOMAIN does not resolve yet. Create the A record ($DOMAIN -> ${SERVER_IP:-the server IP})."
elif [ -n "$SERVER_IP" ] && [ "$DNS_IP" != "$SERVER_IP" ]; then
    echo "WARNING: $DOMAIN resolves to $DNS_IP but this server is $SERVER_IP."
fi

AUTH_BLOCK=""
if [ "$MODE" = "private" ]; then
    if [ -z "${LOG_PASSWORD_HASH:-}" ]; then
        echo ""
        echo "Choose the password for the page, user '$AUTH_USER' (not echoed, stored only as a hash)."
        read -r -s -p "Password: " P1; echo
        read -r -s -p "Repeat:   " P2; echo
        [ -n "$P1" ] || die "empty password"
        [ "$P1" = "$P2" ] || die "passwords do not match"
        [ "${#P1}" -ge 12 ] || die "use at least 12 characters"
        LOG_PASSWORD_HASH="$(caddy hash-password --plaintext "$P1")"
        unset P1 P2
    fi
    AUTH_BLOCK="    basicauth {
        $AUTH_USER $LOG_PASSWORD_HASH
    }"
fi

EVAL_AUTH_BLOCK=""
if [ "$MODE" = "public" ]; then
    if [ -z "${EVAL_PASSWORD_HASH:-}" ]; then
        echo ""
        echo "The evaluations stay private. Choose the password for '$EVAL_USER' (not echoed, stored only as a hash)."
        read -r -s -p "Password: " P1; echo
        read -r -s -p "Repeat:   " P2; echo
        [ -n "$P1" ] || die "empty password"
        [ "$P1" = "$P2" ] || die "passwords do not match"
        [ "${#P1}" -ge 12 ] || die "use at least 12 characters"
        EVAL_PASSWORD_HASH="$(caddy hash-password --plaintext "$P1")"
        unset P1 P2
    fi
    EVAL_AUTH_BLOCK="    @evalpath path /evalueringer /evalueringer/*
    basicauth @evalpath {
        $EVAL_USER $EVAL_PASSWORD_HASH
    }"
fi

# ── web root ─────────────────────────────────────────────────────────────────
echo "Installing the page into $SITE_DIR..."
mkdir -p "$SITE_DIR"
cp -rf "$PROJECT_DIR"/trader_site/static/. "$SITE_DIR"/
mkdir -p "$SITE_DIR/evalueringer/data"                 # written by the daily evaluation (trader-evaluator)
chown -R trader:trader "$SITE_DIR" 2>/dev/null || true
find "$SITE_DIR" -type d -exec chmod 755 {} + 2>/dev/null || true
find "$SITE_DIR" -type f -exec chmod 644 {} + 2>/dev/null || true

# ── data job ─────────────────────────────────────────────────────────────────
echo "Installing the data timer..."
cat > "$UNIT_DIR/trader-site-data.service" << UNITEOF
[Unit]
Description=Build data.json for the external performance page
After=network-online.target

[Service]
Type=oneshot
User=trader
WorkingDirectory=$PROJECT_DIR
EnvironmentFile=$ENV_FILE
# The page shows the LIVE account.
Environment=ALPACA_PAPER=false
ExecStart=$PY -m trader_site.build_data --out $SITE_DIR/data.json
TimeoutStartSec=120
NoNewPrivileges=true
PrivateTmp=true
UNITEOF
cat > "$UNIT_DIR/trader-site-data.timer" << UNITEOF
[Unit]
Description=Refresh the performance page data every 30 minutes

[Timer]
OnBootSec=1min
OnCalendar=*-*-* *:05,35:00
Persistent=true
AccuracySec=30s

[Install]
WantedBy=timers.target
UNITEOF

# ── Caddy ────────────────────────────────────────────────────────────────────
echo "Configuring Caddy ($MODE)..."
mkdir -p "$CADDY_DIR/conf.d"
[ -f "$SITE_CONF" ] && cp -p "$SITE_CONF" "$SITE_CONF.bak.trader" || true
cp -p "$CADDYFILE" "$CADDYFILE.bak.trader"
cat > "$SITE_CONF" << CADDYEOF
# managed-by: autotrading deploy/install_trader_site.sh ($MODE)
$DOMAIN {
    root * $SITE_DIR
    encode zstd gzip
$AUTH_BLOCK
$EVAL_AUTH_BLOCK
    header {
        X-Content-Type-Options nosniff
        X-Frame-Options DENY
        Referrer-Policy no-referrer
        X-Robots-Tag "noindex, nofollow"
        Content-Security-Policy "default-src 'self'; style-src 'self'; script-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'"
        -Server
    }
    @data path /data.json /evalueringer/data/*
    header @data Cache-Control "no-store"
    file_server
}
CADDYEOF
grep -qF "$IMPORT_LINE" "$CADDYFILE" || printf '\n%s\n' "$IMPORT_LINE" >> "$CADDYFILE"
if ! caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null 2>&1; then
    cp -p "$CADDYFILE.bak.trader" "$CADDYFILE"
    if [ -f "$SITE_CONF.bak.trader" ]; then cp -p "$SITE_CONF.bak.trader" "$SITE_CONF"; else rm -f "$SITE_CONF"; fi
    die "Caddy rejected the configuration; previous files restored."
fi

"$SYSTEMCTL" daemon-reload
"$SYSTEMCTL" enable --now trader-site-data.timer
"$SYSTEMCTL" start trader-site-data.service || echo "WARNING: first data build failed - see: journalctl -u trader-site-data -n 30"
"$SYSTEMCTL" reload caddy

echo ""
echo "Done ($MODE). https://$DOMAIN"
[ "$MODE" = "private" ] && echo "Login: $AUTH_USER (change mode with --public when you are ready to publish)"
echo "Data:   ls -l $SITE_DIR/data.json ; journalctl -u trader-site-data -n 20 --no-pager"
echo "Refresh now: sudo systemctl start trader-site-data.service"
echo "Remove: sudo bash deploy/install_trader_site.sh --disable"
