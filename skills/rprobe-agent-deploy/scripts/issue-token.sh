#!/usr/bin/env bash
# issue-token.sh -- issue (or rotate) an rprobe agent token on the server host.
#
# Run this from your workstation; it shells out over ssh. The token lives in
# /etc/rprobe/agents.tokens as "name=<64 hex>", one per line, and the server only
# reads that file AT STARTUP -- verified 2026-12: appending a token and posting
# without a restart returns 401. So this script always restarts the service.
#
# Usage:
#   ./issue-token.sh AGENT_ID                 # new token, masked output
#   ./issue-token.sh AGENT_ID --print-token   # new token, print it (for pasting into DEPLOY)
#   ./issue-token.sh AGENT_ID --rotate        # replace an existing agent's token
#   ./issue-token.sh AGENT_ID --dry-run       # show what would change, touch nothing
#
# Options:
#   --ssh ALIAS      ssh config alias of the rprobe server host (default: u2-vps)
#   --service NAME   systemd unit (default: rprobe-server)
#   --file PATH      tokens file (default: /etc/rprobe/agents.tokens)
#   --group NAME     accepted for symmetry; group is set by the agent, not the token
set -euo pipefail

SSH_ALIAS="u2-vps"
SERVICE="rprobe-server"
TOKENS_FILE="/etc/rprobe/agents.tokens"
ROTATE=0
PRINT_TOKEN=0
DRY_RUN=0
AGENT_ID=""

die() { printf 'error: %s\n' "$*" >&2; exit 1; }
say() { printf '%s\n' "$*"; }

while [ $# -gt 0 ]; do
  case "$1" in
    --ssh)          SSH_ALIAS="$2"; shift 2 ;;
    --service)      SERVICE="$2"; shift 2 ;;
    --file)         TOKENS_FILE="$2"; shift 2 ;;
    --rotate)       ROTATE=1; shift ;;
    --print-token)  PRINT_TOKEN=1; shift ;;
    --dry-run)      DRY_RUN=1; shift ;;
    --group)        shift 2 ;;                     # group is not part of the token
    -h|--help)      sed -n '2,25p' "$0"; exit 0 ;;
    -*)             die "unknown option: $1" ;;
    *)              [ -z "$AGENT_ID" ] || die "only one AGENT_ID allowed"; AGENT_ID="$1"; shift ;;
  esac
done

[ -n "$AGENT_ID" ] || die "AGENT_ID required (e.g. nodaroo-node, u3-vps)"

# Agent ids end up in URLs and JSON keys; keep them boring so they never need escaping.
case "$AGENT_ID" in
  *[!A-Za-z0-9._-]*) die "AGENT_ID must match [A-Za-z0-9._-] (got: $AGENT_ID)" ;;
esac

say "server host : $SSH_ALIAS"
say "agent id    : $AGENT_ID"
say "tokens file : $TOKENS_FILE"
say "service     : $SERVICE"

# --- preflight: can we reach the host and escalate? ---------------------------------
if [ "$DRY_RUN" -eq 0 ]; then
  ssh -o BatchMode=yes -o ConnectTimeout=10 "$SSH_ALIAS" "sudo -n true" 2>/dev/null \
    || die "cannot ssh to '$SSH_ALIAS' with passwordless sudo (check ~/.ssh/config and sudoers)"
fi

# --- does the agent id already exist? ----------------------------------------------
EXISTING="$(ssh -o BatchMode=yes -o ConnectTimeout=10 "$SSH_ALIAS" \
  "sudo grep -c '^${AGENT_ID}=' '$TOKENS_FILE' 2>/dev/null || true" | tr -d '\r\n')"
EXISTING="${EXISTING:-0}"

if [ "$EXISTING" != "0" ] && [ "$ROTATE" -eq 0 ]; then
  die "agent '$AGENT_ID' already has a token; pass --rotate to replace it, or pick a new id"
fi

if [ "$DRY_RUN" -eq 1 ]; then
  if [ "$EXISTING" != "0" ]; then
    say "[dry-run] would replace the existing '${AGENT_ID}=' line (backup first), then restart $SERVICE"
  else
    say "[dry-run] would append '${AGENT_ID}=<64 hex>' (backup first), then restart $SERVICE"
  fi
  exit 0
fi

# --- issue --------------------------------------------------------------------------
# openssl on the server keeps the secret out of this machine's process table and logs.
TOKEN="$(ssh -o BatchMode=yes "$SSH_ALIAS" \
  "sudo openssl rand -hex 32" | tr -d '\r\n')"
[ "${#TOKEN}" -eq 64 ] || die "expected a 64-hex token from the server, got ${#TOKEN} chars"

BACKUP="${TOKENS_FILE}.bak-$(ssh -o BatchMode=yes "$SSH_ALIAS" 'date +%s' | tr -d '\r\n')"
ssh -o BatchMode=yes "$SSH_ALIAS" "sudo cp -p '$TOKENS_FILE' '$BACKUP'" \
  || die "failed to back up $TOKENS_FILE"

if [ "$EXISTING" != "0" ]; then
  # sed with a delimiter that cannot appear in the id or the token
  ssh -o BatchMode=yes "$SSH_ALIAS" \
    "sudo sed -i 's|^${AGENT_ID}=.*|${AGENT_ID}=${TOKEN}|' '$TOKENS_FILE'" \
    || die "failed to rotate the token line"
  say "rotated existing token line"
else
  ssh -o BatchMode=yes "$SSH_ALIAS" \
    "printf '%s=%s\n' '$AGENT_ID' '$TOKEN' | sudo tee -a '$TOKENS_FILE' >/dev/null" \
    || die "failed to append the token line"
  say "appended new token line"
fi

ssh -o BatchMode=yes "$SSH_ALIAS" "sudo chmod 600 '$TOKENS_FILE'" || true

# --- restart so the server re-reads the file ---------------------------------------
ssh -o BatchMode=yes "$SSH_ALIAS" "sudo systemctl restart '$SERVICE'" \
  || die "failed to restart $SERVICE"

STATE=""
for _ in 1 2 3 4 5 6 7 8 9 10; do
  STATE="$(ssh -o BatchMode=yes "$SSH_ALIAS" "systemctl is-active '$SERVICE' 2>/dev/null || true" | tr -d '\r\n')"
  [ "$STATE" = "active" ] && break
  sleep 1
done
[ "$STATE" = "active" ] || die "$SERVICE is '$STATE' after restart -- check: ssh $SSH_ALIAS 'sudo journalctl -u $SERVICE -n 40'"

say "service restarted (backup: $BACKUP)"
say ""
if [ "$PRINT_TOKEN" -eq 1 ]; then
  say "TOKEN=$TOKEN"
  say ""
  say "Reminder: restarting $SERVICE dropped every other agent's connection too."
  say "They reconnect within ~2 report intervals (10s at interval=5)."
else
  say "TOKEN=${TOKEN:0:8}...${TOKEN: -4}  (use --print-token to reveal; you need it on the agent side)"
fi
say ""
say "Next: verify the token BEFORE deploying it ->"
say "  python rprobe.py smoke --id $AGENT_ID --token <TOKEN>"
