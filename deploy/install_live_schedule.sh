#!/bin/bash
# =============================================================================
# Run trading-live only around the trading day: start 30 minutes before the
# open, stop at the close. Nothing runs overnight or at weekends.
#
# Usage (as root):
#   bash deploy/install_live_schedule.sh --enable     install + enable the timers
#   bash deploy/install_live_schedule.sh --disable    remove them (live is then manual again)
#   bash deploy/install_live_schedule.sh --status
#
# How it works
#   - trading-live-start.timer starts trading-live Mon-Fri 09:00 US/Eastern (= 30 min before the
#     09:30 open; systemd follows US daylight saving time by itself).
#   - A drop-in sets TRADING_SESSION_ONLY=1 for trading-live. The agent then asks the Alpaca
#     clock every minute and shuts itself down when the market has closed (early-close days
#     included). On a holiday it starts, sees that the market does not open soon, and exits.
#   - trading-live-stop.timer stops it at 16:10 ET as a backstop.
#   - Starting it by hand outside the window exits at once (guard). To run outside the window,
#     run --disable first.
#
# Idempotent. Never starts or stops trading-live itself and never touches other units.
#
# Overnight protection: while the agent is not running there is no software stop-monitor and no
# extended-hours exit. So when the agent shuts down at the close it places a GTC stop-market order
# (client_order_id "protect-...") on every long position that has no working GTC stop (pre-market
# entries, bracket legs that expire with the day). Next start-up cancels those orders and the
# stop-monitor takes over again. Stops trigger in regular hours only; a gap through the stop fills
# at the open.
# =============================================================================

set -euo pipefail

UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
SYSTEMCTL="${SYSTEMCTL:-systemctl}"
ANALYZE="${SYSTEMD_ANALYZE:-systemd-analyze}"
DROPIN_DIR="$UNIT_DIR/trading-live.service.d"
DROPIN="$DROPIN_DIR/session.conf"
START_CAL="Mon..Fri 09:00 America/New_York"
STOP_CAL="Mon..Fri 16:10 America/New_York"
UNITS="trading-live-start.service trading-live-start.timer trading-live-stop.service trading-live-stop.timer"

die() { echo "ERROR: $*" >&2; exit 1; }

ACTION=""
for arg in "$@"; do
    case "$arg" in
        --enable|--disable|--status) ACTION="$arg" ;;
        -h|--help) sed -n '2,30p' "$0"; exit 0 ;;
        *) die "unknown argument: $arg (see --help)" ;;
    esac
done
[ -n "$ACTION" ] || die "choose --enable, --disable or --status (see --help)"
[ "$(id -u)" -eq 0 ] || [ -n "${ALLOW_NON_ROOT:-}" ] || die "run as root (sudo)"

case "$ACTION" in
--status)
    for t in trading-live-start.timer trading-live-stop.timer; do
        "$SYSTEMCTL" list-timers "$t" --no-pager 2>/dev/null | sed -n '1,2p' || true
    done
    [ -f "$DROPIN" ] && echo "Session guard drop-in: present" || echo "Session guard drop-in: absent (schedule not enabled)"
    "$SYSTEMCTL" is-active trading-live || true
    exit 0
    ;;
--disable)
    for t in trading-live-start.timer trading-live-stop.timer; do
        "$SYSTEMCTL" disable --now "$t" >/dev/null 2>&1 || true
    done
    for u in $UNITS; do rm -f "$UNIT_DIR/$u"; done
    rm -f "$DROPIN"
    rmdir "$DROPIN_DIR" 2>/dev/null || true
    "$SYSTEMCTL" daemon-reload
    echo "Schedule removed. trading-live is manual again (a running instance is not touched; the"
    echo "session guard is only removed for the next start)."
    exit 0
    ;;
esac

# ── --enable ─────────────────────────────────────────────────────────────────
for cal in "$START_CAL" "$STOP_CAL"; do
    "$ANALYZE" calendar "$cal" >/dev/null 2>&1 || die "this systemd does not accept '$cal' (needs time-zone support in OnCalendar, systemd 235+)"
done
[ -f "$UNIT_DIR/trading-live.service" ] || die "$UNIT_DIR/trading-live.service not found - run deploy/install_services.sh first"

mkdir -p "$DROPIN_DIR"
cat > "$DROPIN" << 'EOF'
# managed-by: autotrading deploy/install_live_schedule.sh
[Service]
Environment=TRADING_SESSION_ONLY=1
EOF

cat > "$UNIT_DIR/trading-live-start.service" << 'EOF'
[Unit]
Description=Start trading-live 30 minutes before the US market opens
[Service]
Type=oneshot
ExecStart=/bin/systemctl start trading-live
EOF

cat > "$UNIT_DIR/trading-live-start.timer" << EOF
[Unit]
Description=Start trading-live Mon-Fri 09:00 US/Eastern
[Timer]
OnCalendar=$START_CAL
AccuracySec=10s
Persistent=false
[Install]
WantedBy=timers.target
EOF

cat > "$UNIT_DIR/trading-live-stop.service" << 'EOF'
[Unit]
Description=Stop trading-live after the US market has closed (backstop)
[Service]
Type=oneshot
ExecStart=/bin/systemctl stop trading-live
EOF

cat > "$UNIT_DIR/trading-live-stop.timer" << EOF
[Unit]
Description=Stop trading-live Mon-Fri 16:10 US/Eastern
[Timer]
OnCalendar=$STOP_CAL
AccuracySec=10s
Persistent=false
[Install]
WantedBy=timers.target
EOF

"$SYSTEMCTL" daemon-reload
"$SYSTEMCTL" enable --now trading-live-start.timer trading-live-stop.timer

echo ""
echo "Schedule enabled: start $START_CAL, stop $STOP_CAL (agent also exits itself at the close)."
"$SYSTEMCTL" list-timers trading-live-start.timer trading-live-stop.timer --no-pager 2>/dev/null | sed -n '1,4p' || true
echo ""
echo "A running trading-live is NOT restarted: it picks up the session guard at its next start"
echo "(update.sh --restart, or the next 09:00 ET start). Check the guard later with:"
echo "  journalctl -u trading-live -n 20 --no-pager"
echo "Remove the schedule: bash deploy/install_live_schedule.sh --disable"
