#!/usr/bin/env bash
# selftest.sh -- check that this skill's scripts are intact and behave as documented.
#
# Offline by default: syntax checks, help text, and a fake-/proc run of the collector
# that proves the cgroup-first logic (the whole reason this skill exists).
#
# Usage:
#   ./selftest.sh                                    # offline, no network, no secrets
#   ./selftest.sh --live --id web-1 --token-file ~/.rprobe-web1 --admin-token-file ~/.rprobe-admin
#                                                    # also smoke + verify against the real server
#
# Exit code 0 = everything checked out.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
FAIL=0
pass() { printf '  ok   %s\n' "$*"; }
fail() { printf '  FAIL %s\n' "$*"; FAIL=$((FAIL + 1)); }

LIVE=0
AGENT_ID=""
TOKEN_FILE=""
ADMIN_FILE=""

while [ $# -gt 0 ]; do
  case "$1" in
    --live)             LIVE=1; shift ;;
    --id)               AGENT_ID="$2"; shift 2 ;;
    --token-file)       TOKEN_FILE="$2"; shift 2 ;;
    --admin-token-file) ADMIN_FILE="$2"; shift 2 ;;
    *) printf 'unknown argument: %s\n' "$1" >&2; exit 2 ;;
  esac
done

echo "== syntax =="
for f in "$HERE"/issue-token.sh "$HERE"/install-agent.sh "$HERE"/selftest.sh; do
  if bash -n "$f" 2>/dev/null; then pass "$(basename "$f")"; else fail "$(basename "$f") bash -n"; fi
done
for f in "$HERE"/rprobe.py "$HERE"/collect-linux.py; do
  if python -c 'import ast,sys; ast.parse(open(sys.argv[1],encoding="utf-8").read())' "$f" 2>/dev/null; then
    pass "$(basename "$f")"
  else
    fail "$(basename "$f") ast.parse"
  fi
done
if command -v node >/dev/null 2>&1; then
  if node --check "$HERE"/rprobe-probe.js 2>/dev/null; then pass "rprobe-probe.js"; else fail "rprobe-probe.js node --check"; fi
else
  printf '  skip rprobe-probe.js (node not installed)\n'
fi

echo "== usage text =="
for f in issue-token.sh install-agent.sh; do
  if bash "$HERE/$f" --help 2>&1 | grep -qi "usage"; then pass "$f --help"; else fail "$f --help"; fi
done
if python "$HERE"/rprobe.py --help 2>&1 | grep -q smoke; then pass "rprobe.py --help"; else fail "rprobe.py --help"; fi

echo "== collector uses cgroup, not host /proc =="
ROOT="$(mktemp -d)"
trap 'rm -rf "$ROOT"' EXIT
python - "$ROOT" <<'PY'
import os, sys, time
R = sys.argv[1]
def w(p, s):
    full = os.path.join(R, p.lstrip('/'))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    open(full, 'w').write(s)
# Deliberately host-like values: 64 GiB RAM, 21-day uptime, load 7, 16 cores.
w('/proc/meminfo', 'MemTotal: 67108864 kB\nMemAvailable: 33554432 kB\nSwapTotal: 268435456 kB\nSwapFree: 260000000 kB\n')
w('/proc/uptime', '1810246.00 20000000.00\n')
w('/proc/loadavg', '7.15 7.10 7.19 3/1000 12345\n')
w('/proc/stat', 'cpu  1000 0 1000 8000 0 0 0 0 0 0\nbtime %d\n' % (int(time.time()) - 90))
tail = ['S'] + ['0'] * 49
w('/proc/1/stat', '1 (node) ' + ' '.join(tail) + '\n')
w('/proc/net/dev', 'Inter-| Receive | Transmit\n face |bytes packets errs drop fifo frame compressed multicast|bytes packets errs drop fifo colls carrier compressed\n  eth0: 5000000 100 0 0 0 0 0 0 4000000 90 0 0 0 0 0 0\n    lo: 9 1 0 0 0 0 0 0 9 1 0 0 0 0 0 0\n')
w('/proc/net/tcp', ' sl\n 0: a a 0A\n 1: b b 0A\n')
w('/proc/net/tcp6', ' sl\n')
w('/proc/net/udp', ' sl\n 0: c c 07\n')
w('/proc/net/udp6', ' sl\n')
w('/proc/sys/kernel/hostname', 'fake-container\n')
w('/proc/sys/kernel/osrelease', '6.8.0-fake\n')
w('/proc/cpuinfo', 'model name\t: Fake CPU\n')
w('/sys/fs/cgroup/cgroup.controllers', 'cpu memory\n')
w('/sys/fs/cgroup/memory.max', str(6 * 1024**3) + '\n')
w('/sys/fs/cgroup/memory.current', str(200 * 1024**2) + '\n')
w('/sys/fs/cgroup/memory.swap.max', str(6 * 1024**3) + '\n')
w('/sys/fs/cgroup/memory.swap.current', str(1024**2) + '\n')
w('/sys/fs/cgroup/cpu.max', '200000 100000\n')
w('/sys/fs/cgroup/cpu.stat', 'usage_usec 1\n')
PY
OUT="$(python "$HERE"/collect-linux.py --id selftest --root "$ROOT" 2>&1)"
if printf '%s' "$OUT" | python -c '
import json, sys
d = json.load(sys.stdin)
h, r = d["hello"], d["report"]
problems = []
if h["virtualization"] != "cgroup2":      problems.append("virtualization=%r (want cgroup2)" % h["virtualization"])
if h["cgroup_cpu_limit_cores"] != 2.0:    problems.append("cpu_limit=%r (want 2.0)" % h["cgroup_cpu_limit_cores"])
if r["memory_limit_bytes"] != 6*1024**3:  problems.append("mem_limit=%r (want 6 GiB from cgroup, not 64 GiB MemTotal)" % r["memory_limit_bytes"])
if r["memory_used_bytes"] != 200*1024**2: problems.append("mem_used=%r (want 200 MiB from cgroup)" % r["memory_used_bytes"])
if not (0 < r["uptime_secs"] < 600):      problems.append("uptime=%r (want ~90s from PID1, not 1810246 from /proc/uptime)" % r["uptime_secs"])
if r["rx_bytes_total"] != 5000000:        problems.append("rx_total=%r (want 5000000, lo excluded)" % r["rx_bytes_total"])
if problems:
    print("\n".join("    " + p for p in problems)); sys.exit(1)
'; then
  pass "cgroup values win over host /proc"
else
  fail "collector reported host values instead of cgroup"
fi

if [ "$LIVE" -eq 1 ]; then
  echo "== live (needs --id, --token-file, --admin-token-file) =="
  [ -n "$AGENT_ID" ] && [ -n "$TOKEN_FILE" ] && [ -n "$ADMIN_FILE" ] || {
    fail "--live needs all of --id/--token-file/--admin-token-file"; exit 1; }
  TOKEN="$(tr -d ' \r\n' < "$TOKEN_FILE")"
  if python "$HERE"/rprobe.py smoke --id "$AGENT_ID" --token "$TOKEN" --no-hello >/dev/null 2>&1; then
    pass "token accepted (smoke --no-hello)"
  else
    fail "token rejected: run  python rprobe.py smoke --id $AGENT_ID --token <T>  to see why"
  fi
  # The smoke report briefly becomes the host's latest report, so a live agent's real
  # numbers only come back after its next tick. Wait one interval before judging.
  sleep 6
  if python "$HERE"/rprobe.py verify --id "$AGENT_ID" --admin-token-file "$ADMIN_FILE" >/dev/null 2>&1; then
    pass "host healthy in /api/overview"
  else
    fail "verify found a problem: run it without redirection to see the checklist"
  fi
fi

echo ""
if [ "$FAIL" -eq 0 ]; then
  echo "SELFTEST PASS"
  exit 0
fi
echo "SELFTEST FAILED ($FAIL)"
exit 1
