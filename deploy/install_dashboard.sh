#!/bin/bash
# =============================================================================
# Self-host the Streamlit dashboard on the VPS behind Caddy (automatic HTTPS)
# on your own domain, e.g. dashboard.hookup.dk.
#
# Usage (as root):
#   sudo bash deploy/install_dashboard.sh --domain dashboard.hookup.dk \
#        --user admin (--live | --paper) [--email you@example.com]
#
#   --live / --paper   REQUIRED. Which Alpaca account the dashboard shows and
#                      acts on. The "close position" button trades this account,
#                      so this is never defaulted.
#   --user             basic-auth login name (default: admin). The password is
#                      asked for interactively (or set DASH_PASSWORD_HASH to a
#                      value from `caddy hash-password` to skip the prompt).
#   --email            optional: contact address for Let's Encrypt notices.
#
# Before running:
#   1. Create a DNS A record:  <domain>  ->  this server's public IPv4.
#   2. Run this script as root. It is safe to re-run (idempotent).
#
# What it does:
#   - builds a separate venv (.venv-dash) from requirements-dashboard.txt
#   - installs a `trading-dashboard` systemd service bound to 127.0.0.1:8501
#   - installs Caddy (if missing) as the HTTPS reverse proxy with basic auth
#   - opens only ports 80/443 in UFW (Streamlit itself is NOT exposed)
#
# It never touches the trading-* services. It refuses to overwrite a Caddyfile
# it did not create.
# =============================================================================

set -euo pipefail

PROJECT_DIR="/home/trader/autotrading"
ENV_FILE="/home/trader/.env_trading"
VENV_DIR="$PROJECT_DIR/.venv-dash"
CADDYFILE="/etc/caddy/Caddyfile"
MARKER="# managed-by: autotrading deploy/install_dashboard.sh"
PORT=8501

DOMAIN=""
AUTH_USER="admin"
MODE=""
EMAIL=""

die() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN="${2:-}"; shift 2 ;;
        --user)   AUTH_USER="${2:-}"; shift 2 ;;
        --email)  EMAIL="${2:-}"; shift 2 ;;
        --live)   MODE="live"; shift ;;
        --paper)  MODE="paper"; shift ;;
        -h|--help) sed -n '2,32p' "$0"; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -n "$DOMAIN" ] || die "--domain is required, e.g. --domain dashboard.hookup.dk"
[ -n "$MODE" ] || die "choose --live or --paper explicitly (the dashboard can close positions on that account)"
echo "$DOMAIN" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$' || die "invalid domain: $DOMAIN"
echo "$AUTH_USER" | grep -Eq '^[A-Za-z0-9_.-]+$' || die "invalid --user (letters, digits, _ . - only)"
[ -d "$PROJECT_DIR" ] || die "$PROJECT_DIR not found - run deploy/setup.sh first"
[ -f "$ENV_FILE" ] || die "$ENV_FILE not found - run deploy/setup.sh first"
[ -f "$PROJECT_DIR/requirements-dashboard.txt" ] || die "requirements-dashboard.txt missing - git pull first"

if [ "$MODE" = "live" ]; then ALPACA_PAPER_VALUE="false"; else ALPACA_PAPER_VALUE="true"; fi

# ── Refuse to clobber a foreign Caddyfile ────────────────────────────────────
if [ -f "$CADDYFILE" ] && ! grep -qF "$MARKER" "$CADDYFILE"; then
    # A package-default Caddyfile is harmless to replace; anything else is not.
    if ! grep -q "Set this path to your site's directory" "$CADDYFILE" 2>/dev/null; then
        die "$CADDYFILE exists and was not created by this script. Add a site block for $DOMAIN to it yourself (reverse_proxy 127.0.0.1:$PORT + basicauth) rather than letting me overwrite it."
    fi
fi

# ── DNS sanity check (warn only) ─────────────────────────────────────────────
SERVER_IP="$(curl -4 -fsS --max-time 8 https://api.ipify.org 2>/dev/null || true)"
DNS_IP="$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk 'NR==1{print $1}' || true)"
if [ -z "$DNS_IP" ]; then
    echo "WARNING: $DOMAIN does not resolve yet. Create the A record ($DOMAIN -> ${SERVER_IP:-the server IP})."
    echo "         Caddy cannot get a certificate until DNS points here; it retries automatically."
elif [ -n "$SERVER_IP" ] && [ "$DNS_IP" != "$SERVER_IP" ]; then
    echo "WARNING: $DOMAIN resolves to $DNS_IP but this server is $SERVER_IP."
fi

# ── Password hash ────────────────────────────────────────────────────────────
need_caddy_install=0
command -v caddy >/dev/null 2>&1 || need_caddy_install=1

if [ "$need_caddy_install" -eq 1 ]; then
    echo "Installing Caddy (official apt repository)..."
    apt-get update -qq
    apt-get install -y -qq debian-keyring debian-archive-keyring apt-transport-https curl gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' \
        | gpg --batch --yes --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
    curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' \
        > /etc/apt/sources.list.d/caddy-stable.list
    apt-get update -qq
    apt-get install -y -qq caddy
fi

if [ -z "${DASH_PASSWORD_HASH:-}" ]; then
    echo ""
    echo "Choose the dashboard password for user '$AUTH_USER' (not echoed, not stored in plain text)."
    read -r -s -p "Password: " P1; echo
    read -r -s -p "Repeat:   " P2; echo
    [ -n "$P1" ] || die "empty password"
    [ "$P1" = "$P2" ] || die "passwords do not match"
    [ "${#P1}" -ge 12 ] || die "use at least 12 characters (this guards a trading account)"
    DASH_PASSWORD_HASH="$(caddy hash-password --plaintext "$P1")"
    unset P1 P2
fi

# ── Dashboard venv ───────────────────────────────────────────────────────────
echo "Building dashboard venv ($VENV_DIR)..."
sudo -u trader python3 -m venv "$VENV_DIR"
sudo -u trader "$VENV_DIR/bin/pip" install -q --upgrade pip
sudo -u trader "$VENV_DIR/bin/pip" install -q -r "$PROJECT_DIR/requirements-dashboard.txt"

# ── systemd service ──────────────────────────────────────────────────────────
echo "Installing trading-dashboard.service (Alpaca mode: $MODE)..."
cat > /etc/systemd/system/trading-dashboard.service << SVCEOF
[Unit]
Description=Trading Dashboard (Streamlit, behind Caddy)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=trader
WorkingDirectory=$PROJECT_DIR
EnvironmentFile=$ENV_FILE
# Explicit account choice made at install time (see --live/--paper). Overrides the env file.
Environment=ALPACA_PAPER=$ALPACA_PAPER_VALUE
ExecStart=$VENV_DIR/bin/streamlit run $PROJECT_DIR/dashboard_cloud.py \\
    --server.address 127.0.0.1 --server.port $PORT \\
    --server.headless true --browser.gatherUsageStats false
Restart=on-failure
RestartSec=10
StandardOutput=journal
StandardError=journal
SyslogIdentifier=trading-dashboard
# Keep a runaway dashboard from starving the trading agents on a 4 GB box.
MemoryMax=900M
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=multi-user.target
SVCEOF

# ── Caddy ────────────────────────────────────────────────────────────────────
echo "Writing $CADDYFILE..."
mkdir -p /etc/caddy /etc/caddy/conf.d
{
    echo "$MARKER"
    if [ -n "$EMAIL" ]; then
        echo "{"
        echo "    email $EMAIL"
        echo "}"
    fi
    echo ""
    echo "$DOMAIN {"
    echo "    encode zstd gzip"
    echo "    basicauth {"
    echo "        $AUTH_USER $DASH_PASSWORD_HASH"
    echo "    }"
    echo "    reverse_proxy 127.0.0.1:$PORT"
    echo "}"
    # Other managed sites (e.g. deploy/install_ntfy.sh -> ntfy.caddy) live in conf.d.
    echo ""
    echo "import /etc/caddy/conf.d/*.caddy"
} > "$CADDYFILE"
chmod 640 "$CADDYFILE"
chown root:caddy "$CADDYFILE" 2>/dev/null || true
caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null || die "generated Caddyfile is invalid"

# ── Firewall: 80/443 only; Streamlit stays on 127.0.0.1 ──────────────────────
if command -v ufw >/dev/null 2>&1; then
    ufw allow 80/tcp  >/dev/null || true
    ufw allow 443/tcp >/dev/null || true
fi

# ── Start ────────────────────────────────────────────────────────────────────
systemctl daemon-reload
systemctl enable --now trading-dashboard
systemctl enable caddy
systemctl restart caddy

sleep 3
echo ""
systemctl --no-pager --lines=0 status trading-dashboard | sed -n '1,4p' || true
echo ""
echo "Done. Dashboard: https://$DOMAIN  (login: $AUTH_USER, account: $MODE)"
echo "Check:   curl -sI https://$DOMAIN | head -1        # expect 401 without credentials"
echo "         curl -sI -u $AUTH_USER https://$DOMAIN | head -1   # expect 200"
echo "Logs:    journalctl -u trading-dashboard -f   |   journalctl -u caddy -f"
echo "Switch account later: re-run this script with --live or --paper."
