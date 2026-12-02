#!/usr/bin/env bash
# install-agent.sh -- install the rprobe agent as a hardened systemd unit on a Linux host.
#
# Run this ON the target host (as root), not from your workstation. It is safe to
# re-run: an existing unit/token is replaced in place, and the service is restarted.
#
# Usage:
#   sudo ./install-agent.sh --id u3-vps --server https://rprobe.example --token <TOK>
#   sudo ./install-agent.sh --id web-1 --server https://rprobe.example \
#        --binary-from u2-vps:/opt/rprobe/rprobe-agent --token <TOK>
#   sudo ./install-agent.sh ... --dry-run          # print, change nothing
#
# Options:
#   --id NAME            agent id; MUST equal the token's name (server checks it)
#   --server URL         server base URL (no /api)
#   --token TOK          token from `issue-token.sh --print-token`
#   --token-file PATH    read the token from a file instead (keeps it out of argv)
#   --binary PATH        agent binary on this host (default /opt/rprobe/rprobe-agent)
#   --binary-from SPEC   copy the binary from ssh-alias:/path first
#   --user NAME          service user (default rprobe-agent)
#   --interval N         report interval seconds, 1-60 (default 5)
#   --group NAME         optional group label
#   --dry-run            show what would be written
#
# Why the unit is so locked down: the agent only needs to read /proc and cgroup and
# make one outbound HTTPS connection. ProtectSystem/ProtectHome/PrivateDevices keep a
# compromised or buggy agent from touching the host; MemoryMax/CPUQuota keep a
# monitoring tool from becoming the reason a small VPS dies.
set -euo pipefail

AGENT_ID=""
SERVER=""
TOKEN=""
TOKEN_FILE_IN=""
BINARY="/opt/rprobe/rprobe-agent"
BINARY_FROM=""
SVC_USER="rprobe-agent"
INTERVAL="5"
GROUP=""
DRY_RUN=0

UNIT_PATH="/etc/systemd/system/rprobe-agent.service"
TOKEN_DIR="/etc/rprobe-agent"
TOKEN_PATH="$TOKEN_DIR/agent.token"

# Print the action, marking it clearly when nothing is actually done. A dry-run that
# says "creating system user" without the marker reads like it really did it.
act() {
  if [ "$DRY_RUN" -eq 1 ]; then say "[dry-run] would $*"; else say "$*"; fi
}

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --id)          AGENT_ID="$2"; shift 2 ;;
    --server)      SERVER="$2"; shift 2 ;;
    --token)       TOKEN="$2"; shift 2 ;;
    --token-file)  TOKEN_FILE_IN="$2"; shift 2 ;;
    --binary)      BINARY="$2"; shift 2 ;;
    --binary-from) BINARY_FROM="$2"; shift 2 ;;
    --user)        SVC_USER="$2"; shift 2 ;;
    --interval)    INTERVAL="$2"; shift 2 ;;
    --group)       GROUP="$2"; shift 2 ;;
    --dry-run)     DRY_RUN=1; shift ;;
    -h|--help)     sed -n '2,30p' "$0"; exit 0 ;;
    *)             die "unknown argument: $1" ;;
  esac
done

[ -n "$AGENT_ID" ] || die "--id is required"
[ -n "$SERVER" ] || die "--server is required"
if [ -z "$TOKEN" ] && [ -n "$TOKEN_FILE_IN" ]; then
  TOKEN="$(tr -d ' \r\n' < "$TOKEN_FILE_IN")"
fi
[ -n "$TOKEN" ] || die "--token or --token-file is required"
[ "${#TOKEN}" -eq 64 ] || die "token must be 64 hex chars (got ${#TOKEN})"

case "$AGENT_ID" in
  *[!A-Za-z0-9._-]*) die "--id must match [A-Za-z0-9._-]" ;;
esac
case "$INTERVAL" in
  ''|*[!0-9]*) die "--interval must be a number" ;;
esac
[ "$INTERVAL" -ge 1 ] && [ "$INTERVAL" -le 60 ] || die "--interval must be 1..60"

# --- root check (unless dry-run) ----------------------------------------------------
if [ "$DRY_RUN" -eq 0 ] && [ "$(id -u)" -ne 0 ]; then
  die "run as root: sudo $0 $*"
fi

# --- binary -------------------------------------------------------------------------
if [ -n "$BINARY_FROM" ]; then
  act "copy binary from $BINARY_FROM -> $BINARY"
  if [ "$DRY_RUN" -eq 0 ]; then
    mkdir -p "$(dirname "$BINARY")"
    scp -q "$BINARY_FROM" "$BINARY.tmp" || die "scp failed; is ssh set up for ${BINARY_FROM%%:*}"
    mv "$BINARY.tmp" "$BINARY"
    chmod 0750 "$BINARY"
  fi
fi
if [ "$DRY_RUN" -eq 0 ]; then
  [ -x "$BINARY" ] || die "agent binary not executable: $BINARY
  Get it from the server host:  scp u2-vps:/opt/rprobe/rprobe-agent $BINARY && chmod 750 $BINARY
  Or pass --binary-from u2-vps:/opt/rprobe/rprobe-agent"
fi

# --- service user -------------------------------------------------------------------
# A system account with no shell and no home: the agent never needs either.
if ! id "$SVC_USER" >/dev/null 2>&1; then
  act "create system user $SVC_USER"
  if [ "$DRY_RUN" -eq 0 ]; then
    useradd --system --no-create-home --shell /usr/sbin/nologin "$SVC_USER" \
      || die "failed to create $SVC_USER"
  fi
else
  say "system user $SVC_USER already exists"
fi

# --- token --------------------------------------------------------------------------
act "write token to $TOKEN_PATH (0600, owned by root:${SVC_USER})"
if [ "$DRY_RUN" -eq 0 ]; then
  install -d -m 0750 -o root -g "$SVC_USER" "$TOKEN_DIR"
  umask 077
  printf '%s\n' "$TOKEN" > "$TOKEN_PATH"
  chown root:"$SVC_USER" "$TOKEN_PATH"
  chmod 0600 "$TOKEN_PATH"
fi

# --- unit ---------------------------------------------------------------------------
act "write $UNIT_PATH"
EXEC="/opt/rprobe/rprobe-agent --server ${SERVER} --id ${AGENT_ID} --token-file ${TOKEN_PATH} --interval ${INTERVAL}"
[ -n "$GROUP" ] && EXEC="$EXEC --group ${GROUP}"
# Use the configured --binary path, not a hardcoded one.
EXEC="${EXEC/\/opt\/rprobe\/rprobe-agent/$BINARY}"

UNIT="[Unit]
Description=rprobe agent for ${AGENT_ID}
Wants=network-online.target
After=network-online.target
StartLimitIntervalSec=60
StartLimitBurst=5

[Service]
Type=simple
User=${SVC_USER}
Group=${SVC_USER}
ExecStart=${EXEC}
Restart=always
RestartSec=5
TimeoutStopSec=10
UMask=0077
LimitNOFILE=128
MemoryMax=64M
CPUQuota=10%
TasksMax=16
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true

[Install]
WantedBy=multi-user.target"

if [ "$DRY_RUN" -eq 1 ]; then
  say ""
  say "----- would write $UNIT_PATH -----"
  printf '%s\n' "$UNIT"
  say "-----------------------------------"
  say "[dry-run] no changes made"
  exit 0
fi

printf '%s\n' "$UNIT" > "$UNIT_PATH"
systemctl daemon-reload

# --- start --------------------------------------------------------------------------
systemctl enable --now rprobe-agent >/dev/null 2>&1 || true
systemctl restart rprobe-agent || die "failed to start rprobe-agent"

sleep 3
STATE="$(systemctl is-active rprobe-agent 2>/dev/null || true)"
say ""
say "service: $STATE"
if [ "$STATE" != "active" ]; then
  say "--- last log lines ---"
  journalctl -u rprobe-agent -n 20 --no-pager || true
  die "agent is not running"
fi

# --- local self-check ---------------------------------------------------------------
# The unit's own log is the only place the agent explains itself; surface the first lines
# so a 401/400 is visible without asking for a second command.
say ""
say "--- first log lines ---"
journalctl -u rprobe-agent -n 5 --no-pager 2>/dev/null || true
say ""
say "Next, from your workstation:"
say "  python rprobe.py verify --id $AGENT_ID --admin-token <ADMIN>"
