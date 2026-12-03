#!/bin/bash
# =============================================================================
# Read-only web page with the agents' logs:  https://<ntfy domain>/logs/
#
# Usage (as root):
#   sudo bash deploy/install_logviewer.sh --domain ntfy.hookup.dk [--user logs]
#   sudo bash deploy/install_logviewer.sh --disable
#
#   --domain   the host name of your ntfy server (deploy/install_ntfy.sh must have run).
#              ntfy keeps working on every other path.
#   --user     basic-auth login for the page (default: logs). The password is asked for
#              interactively (>= 12 characters) or taken from LOG_PASSWORD_HASH (a value from
#              `caddy hash-password`).
#
# What it does (idempotent):
#   - installs the trading-logviewer systemd service: runs as `trader`, listens on 127.0.0.1:8765
#     only, may read the systemd journal (group systemd-journal) and nothing else
#   - adds /etc/caddy/ntfy-extra/logs.conf: /logs* -> the service, behind basic auth + HTTPS
#   - validates Caddy and rolls back if it rejects the configuration
# The page can only show a fixed list of units (live, research, news, controller, paper), is
# read-only, and masks keys/tokens/passwords in every line.
# =============================================================================

set -euo pipefail

PROJECT_DIR="${PROJECT_DIR:-/home/trader/autotrading}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
CADDY_DIR="${CADDY_DIR:-/etc/caddy}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
PORT=8765
NTFY_PORT=2586
UNIT="$UNIT_DIR/trading-logviewer.service"
EXTRA_DIR="$CADDY_DIR/ntfy-extra"
EXTRA="$EXTRA_DIR/logs.conf"
SITE="$CADDY_DIR/conf.d/ntfy.caddy"
MARKER="# managed-by: autotrading deploy/install_ntfy.sh"

DOMAIN=""
AUTH_USER="logs"
DISABLE=0

die() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --domain)  DOMAIN="${2:-}"; shift 2 ;;
        --user)    AUTH_USER="${2:-}"; shift 2 ;;
        --disable) DISABLE=1; shift ;;
        -h|--help) sed -n '2,24p' "$0"; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
done
[ "$(id -u)" -eq 0 ] || [ -n "${ALLOW_NON_ROOT:-}" ] || die "run as root (sudo)"

if [ "$DISABLE" -eq 1 ]; then
    "$SYSTEMCTL" disable --now trading-logviewer >/dev/null 2>&1 || true
    rm -f "$UNIT" "$EXTRA"
    "$SYSTEMCTL" daemon-reload
    command -v caddy >/dev/null 2>&1 && "$SYSTEMCTL" reload caddy 2>/dev/null || true
    echo "Log viewer removed (ntfy is untouched)."
    exit 0
fi

[ -n "$DOMAIN" ] || die "--domain is required, e.g. --domain ntfy.hookup.dk"
echo "$DOMAIN" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$' || die "invalid domain: $DOMAIN"
echo "$AUTH_USER" | grep -Eq '^[A-Za-z0-9_.-]+$' || die "invalid --user (letters, digits, _ . - only)"
command -v caddy >/dev/null 2>&1 || die "Caddy is not installed"
[ -f "$SITE" ] && grep -qF "$MARKER" "$SITE" || die "$SITE not found - run deploy/install_ntfy.sh first"
[ -f "$PROJECT_DIR/logviewer/server.py" ] || die "$PROJECT_DIR/logviewer/server.py missing - git pull first"
PY="$PROJECT_DIR/.venv/bin/python"
[ -x "$PY" ] || PY="$(command -v python3)"

if [ -z "${LOG_PASSWORD_HASH:-}" ]; then
    echo ""
    echo "Choose the password for the log page, user '$AUTH_USER' (not echoed, not stored in plain text)."
    read -r -s -p "Password: " P1; echo
    read -r -s -p "Repeat:   " P2; echo
    [ -n "$P1" ] || die "empty password"
    [ "$P1" = "$P2" ] || die "passwords do not match"
    [ "${#P1}" -ge 12 ] || die "use at least 12 characters (the logs show positions and decisions)"
    LOG_PASSWORD_HASH="$(caddy hash-password --plaintext "$P1")"
    unset P1 P2
fi

# ── service ──────────────────────────────────────────────────────────────────
echo "Installing trading-logviewer.service..."
cat > "$UNIT" << UNITEOF
[Unit]
Description=Read-only log viewer for the trading agents
After=network.target

[Service]
Type=simple
User=trader
SupplementaryGroups=systemd-journal
WorkingDirectory=$PROJECT_DIR
Environment=LOGVIEWER_HOST=127.0.0.1
Environment=LOGVIEWER_PORT=$PORT
Environment=PATH=/usr/local/bin:/usr/bin:/bin
ExecStart=$PY -m logviewer.server
Restart=on-failure
RestartSec=5
SyslogIdentifier=trading-logviewer
MemoryMax=150M
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ProtectKernelTunables=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_INET AF_UNIX

[Install]
WantedBy=multi-user.target
UNITEOF

# ── Caddy: /logs* behind basic auth, everything else stays ntfy ──────────────
echo "Configuring Caddy..."
mkdir -p "$EXTRA_DIR"
cp -p "$SITE" "$SITE.bak.logviewer"
[ -f "$EXTRA" ] && cp -p "$EXTRA" "$EXTRA.bak.logviewer" || true
cat > "$EXTRA" << EXTRAEOF
# managed-by: autotrading deploy/install_logviewer.sh
handle /logs* {
    basicauth {
        $AUTH_USER $LOG_PASSWORD_HASH
    }
    reverse_proxy 127.0.0.1:$PORT {
        flush_interval -1
    }
}
EXTRAEOF
chmod 640 "$EXTRA"; chown root:caddy "$EXTRA" 2>/dev/null || true
cat > "$SITE" << SITEEOF
$MARKER
$DOMAIN {
    import $EXTRA_DIR/*.conf
    reverse_proxy 127.0.0.1:$NTFY_PORT
}
SITEEOF
if ! caddy validate --config "$CADDY_DIR/Caddyfile" --adapter caddyfile >/dev/null 2>&1; then
    cp -p "$SITE.bak.logviewer" "$SITE"
    if [ -f "$EXTRA.bak.logviewer" ]; then cp -p "$EXTRA.bak.logviewer" "$EXTRA"; else rm -f "$EXTRA"; fi
    die "Caddy rejected the configuration; previous files restored (nothing changed)."
fi

"$SYSTEMCTL" daemon-reload
"$SYSTEMCTL" enable --now trading-logviewer
"$SYSTEMCTL" reload caddy

sleep 2
if curl -fsS --max-time 5 "http://127.0.0.1:$PORT/logs/healthz" >/dev/null 2>&1; then
    echo "Service answers on 127.0.0.1:$PORT."
else
    echo "WARNING: the service did not answer yet - check: journalctl -u trading-logviewer -n 30"
fi

echo ""
echo "Done. Open  https://$DOMAIN/logs/   (login: $AUTH_USER)"
echo "Check:   curl -s -o /dev/null -w '%{http_code}\n' https://$DOMAIN/logs/          # expect 401 without login"
echo "         curl -s -o /dev/null -w '%{http_code}\n' -u $AUTH_USER https://$DOMAIN/logs/   # expect 200"
echo "Remove:  sudo bash deploy/install_logviewer.sh --disable"
