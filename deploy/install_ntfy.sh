#!/bin/bash
# =============================================================================
# Self-host ntfy on the VPS (behind the existing Caddy, automatic HTTPS), so the
# agents' notifications and your iPhone commands no longer depend on the free
# ntfy.sh quota (250 messages/day per IP -- "HTTP 429 daily message quota reached").
#
# Usage (as root):
#   sudo bash deploy/install_ntfy.sh --domain ntfy.hookup.dk [--user rasmus]
#
#   --domain   the host name for your ntfy server. Create a DNS A record first:
#              <domain> -> this server's public IPv4.
#   --user     admin login for the ntfy app and the agents (default: rasmus). The
#              password is asked for interactively (or set NTFY_PASSWORD to skip).
#
# What it does (idempotent, safe to re-run):
#   - installs ntfy from the official apt repository
#   - writes /etc/ntfy/server.yml: listens on 127.0.0.1:2586 only, anonymous access
#     DENIED (the topic names are no longer the only secret), iOS push relayed
#     through ntfy.sh (the app needs this for instant notifications)
#   - creates the admin user and an access token for the agents
#   - adds a Caddy site block in /etc/caddy/conf.d/ntfy.caddy and appends ONE line
#     ("import /etc/caddy/conf.d/*.caddy") to your existing Caddyfile. Nothing else in it is
#     touched; a backup is made and restored if Caddy rejects the result.
#   - writes NTFY_BASE_URL and NTFY_TOKEN to /home/trader/.env_trading
#   - restarts trading-controller. It does NOT restart trading-live or any other
#     agent: restart them yourself (they read the new settings at start-up).
# =============================================================================

set -euo pipefail

ENV_FILE="${ENV_FILE:-/home/trader/.env_trading}"
CADDYFILE="/etc/caddy/Caddyfile"
CADDY_DIR="/etc/caddy/conf.d"
CADDY_SITE="$CADDY_DIR/ntfy.caddy"
IMPORT_LINE="import /etc/caddy/conf.d/*.caddy"
NTFY_CONF="/etc/ntfy/server.yml"
CONF_MARKER="# managed-by: autotrading deploy/install_ntfy.sh"
PORT=2586

DOMAIN=""
ADMIN_USER="rasmus"

die() { echo "ERROR: $*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --domain) DOMAIN="${2:-}"; shift 2 ;;
        --user)   ADMIN_USER="${2:-}"; shift 2 ;;
        -h|--help) sed -n '2,26p' "$0"; exit 0 ;;
        *) die "unknown argument: $1 (see --help)" ;;
    esac
done

[ "$(id -u)" -eq 0 ] || die "run as root (sudo)"
[ -n "$DOMAIN" ] || die "--domain is required, e.g. --domain ntfy.hookup.dk"
echo "$DOMAIN" | grep -Eq '^[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?$' || die "invalid domain: $DOMAIN"
echo "$ADMIN_USER" | grep -Eq '^[A-Za-z0-9_.-]+$' || die "invalid --user (letters, digits, _ . - only)"
[ -f "$ENV_FILE" ] || die "$ENV_FILE not found - run deploy/setup.sh first"
command -v caddy >/dev/null 2>&1 || die "Caddy is not installed (it is installed by deploy/install_dashboard.sh, or apt install caddy)"
[ -f "$CADDYFILE" ] || die "$CADDYFILE missing"
if [ -f "$NTFY_CONF" ] && ! grep -qF "$CONF_MARKER" "$NTFY_CONF"; then
    die "$NTFY_CONF exists and was not created by this script; not overwriting it."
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

# ── Install ntfy (official apt repository) ───────────────────────────────────
if ! command -v ntfy >/dev/null 2>&1; then
    echo "Installing ntfy (official apt repository)..."
    ARCH="$(dpkg --print-architecture)"
    apt-get update -qq
    apt-get install -y -qq apt-transport-https curl gpg
    mkdir -p /etc/apt/keyrings
    curl -fsSL -o /etc/apt/keyrings/ntfy.gpg https://archive.ntfy.sh/apt/keyring.gpg
    echo "deb [arch=$ARCH signed-by=/etc/apt/keyrings/ntfy.gpg] https://archive.ntfy.sh/apt stable main" \
        > /etc/apt/sources.list.d/ntfy.list
    apt-get update -qq
    apt-get install -y -qq ntfy
fi

# ── Server config ────────────────────────────────────────────────────────────
echo "Writing $NTFY_CONF..."
mkdir -p /etc/ntfy /var/lib/ntfy /var/cache/ntfy
cat > "$NTFY_CONF" << CONFEOF
$CONF_MARKER
base-url: "https://$DOMAIN"
listen-http: "127.0.0.1:$PORT"
behind-proxy: true
cache-file: "/var/cache/ntfy/cache.db"
cache-duration: "24h"
auth-file: "/var/lib/ntfy/user.db"
auth-default-access: "deny-all"
# Lets the iOS app get instant notifications from a self-hosted server. Only a message id is
# relayed through ntfy.sh, never the content, and it does not use your own quota.
upstream-base-url: "https://ntfy.sh"
CONFEOF
chown -R ntfy:ntfy /var/lib/ntfy /var/cache/ntfy 2>/dev/null || true
chmod 644 "$NTFY_CONF"
systemctl enable ntfy >/dev/null 2>&1 || true
systemctl restart ntfy
sleep 2
systemctl is-active --quiet ntfy || die "ntfy did not start - see: journalctl -u ntfy -n 30"

# ── Admin user + access token for the agents ─────────────────────────────────
ntfy_cli() { sudo -u ntfy ntfy "$@"; }

if ntfy_cli user list 2>/dev/null | grep -q "user $ADMIN_USER "; then
    echo "User '$ADMIN_USER' already exists (password unchanged)."
else
    if [ -z "${NTFY_PASSWORD:-}" ]; then
        echo ""
        echo "Choose the ntfy password for '$ADMIN_USER' (not echoed). You will enter it in the phone app."
        read -r -s -p "Password: " P1; echo
        read -r -s -p "Repeat:   " P2; echo
        [ -n "$P1" ] || die "empty password"
        [ "$P1" = "$P2" ] || die "passwords do not match"
        [ "${#P1}" -ge 12 ] || die "use at least 12 characters"
        NTFY_PASSWORD="$P1"; unset P1 P2
    fi
    NTFY_PASSWORD="$NTFY_PASSWORD" sudo -u ntfy --preserve-env=NTFY_PASSWORD ntfy user add --role=admin "$ADMIN_USER"
fi

CURRENT_TOKEN="$(grep -E '^export NTFY_TOKEN=' "$ENV_FILE" 2>/dev/null | tail -1 | sed -E 's/^export NTFY_TOKEN="?([^"]*)"?$/\1/' || true)"
if [ -n "$CURRENT_TOKEN" ] && ntfy_cli token list "$ADMIN_USER" 2>/dev/null | grep -q "${CURRENT_TOKEN:0:12}"; then
    TOKEN="$CURRENT_TOKEN"
    echo "Existing agent token still valid."
else
    TOKEN="$(ntfy_cli token add --label="autotrading agents" "$ADMIN_USER" 2>&1 | grep -oE 'tk_[A-Za-z0-9]+' | head -1 || true)"
    [ -n "$TOKEN" ] || die "could not create an access token (try: sudo -u ntfy ntfy token add $ADMIN_USER)"
fi

# ── Agents' environment (replace any previous lines) ─────────────────────────
echo "Updating $ENV_FILE..."
cp -p "$ENV_FILE" "$ENV_FILE.bak.ntfy"
grep -vE '^(export )?(NTFY_BASE_URL|NTFY_TOKEN)=' "$ENV_FILE" > "$ENV_FILE.new" || true
{
    echo "export NTFY_BASE_URL=\"https://$DOMAIN\""
    echo "export NTFY_TOKEN=\"$TOKEN\""
} >> "$ENV_FILE.new"
cat "$ENV_FILE.new" > "$ENV_FILE"
rm -f "$ENV_FILE.new"

# ── Caddy: site block in conf.d, imported by the managed Caddyfile ───────────
echo "Configuring Caddy..."
mkdir -p "$CADDY_DIR"
mkdir -p /etc/caddy/ntfy-extra     # optional extras (e.g. the log viewer, deploy/install_logviewer.sh)
cat > "$CADDY_SITE" << SITEEOF
$CONF_MARKER
$DOMAIN {
    import /etc/caddy/ntfy-extra/*.conf
    reverse_proxy 127.0.0.1:$PORT
}
SITEEOF
if ! grep -qF "$IMPORT_LINE" "$CADDYFILE"; then
    cp -p "$CADDYFILE" "$CADDYFILE.bak.ntfy"
    printf '\n%s\n' "$IMPORT_LINE" >> "$CADDYFILE"
fi
if ! caddy validate --config "$CADDYFILE" --adapter caddyfile >/dev/null 2>&1; then
    [ -f "$CADDYFILE.bak.ntfy" ] && cp -p "$CADDYFILE.bak.ntfy" "$CADDYFILE"
    rm -f "$CADDY_SITE"
    die "Caddy rejected the configuration; $CADDYFILE restored. Check: caddy validate --config $CADDYFILE --adapter caddyfile"
fi
systemctl reload caddy

# ── Controller picks up the new server ───────────────────────────────────────
systemctl restart trading-controller 2>/dev/null || echo "NOTE: trading-controller not installed/restarted."

echo ""
echo "Done. ntfy server: https://$DOMAIN   (admin: $ADMIN_USER)"
echo ""
echo "1. Check (expect 401 = login required, which is correct):"
echo "     curl -s -o /dev/null -w '%{http_code}\n' https://$DOMAIN/rasmus-test"
echo "   Publish as the agents do:"
echo "     set -a; . $ENV_FILE; set +a; curl -s -H \"Authorization: Bearer \$NTFY_TOKEN\" -d hello \"\$NTFY_BASE_URL/\$NTFY_TOPIC\""
echo ""
echo "2. iPhone: ntfy app -> Settings -> Default server = https://$DOMAIN, add the user '$ADMIN_USER'"
echo "   (Settings -> Users), then subscribe to your two topics again ON THAT SERVER."
echo "   Your shortcuts that publish commands must use https://$DOMAIN/<cmd topic> and the same login."
echo ""
echo "3. Restart the agents that send notifications so they use the new server (not done here):"
echo "     sudo systemctl restart trading-live      # only when you are ready"
