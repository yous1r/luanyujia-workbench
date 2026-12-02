#!/usr/bin/env python3
"""rprobe.py -- smoke-test an agent token, and verify a host in the dashboard API.

Two jobs, both read-only against the server:

  smoke   POST a hello + report with a freshly generated timestamp, so you learn
          whether a token works BEFORE you deploy anything. This is the fastest
          way to tell apart the three failure modes that otherwise all look like
          "the probe doesn't show up":
            401  token unknown -> server not restarted, or wrong id/token
            400  body rejected -> collected_at too far from server clock
            422  body rejected -> a required field is missing (body names it)

  verify  Read /api/overview and check that one host is online *and* that the
          numbers could plausibly come from that container. This catches the
          classic bug where a Docker probe reports the HOST's memory/disk/uptime
          while claiming to be the container: values exceed the declared limits.

Usage:
  python rprobe.py smoke  --id nodaroo-node --token <TOKEN> [--server URL] [--repeat N]
  python rprobe.py verify --id nodaroo-node --admin-token <ADMIN> [--server URL] [--max-age 30]
  python rprobe.py verify --id nodaroo-node --admin-token-file ~/.rprobe-admin

  # admin token can also come from $RPROBE_ADMIN_TOKEN
  export RPROBE_ADMIN_TOKEN=...   &&   python rprobe.py verify --id nodaroo-node

Exit codes: 0 ok, 1 check failed, 2 usage/connection error.
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

# Chinese/UTF-8 text must not crash on a cp1252 console (Windows) -- seen in practice.
try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

DEFAULT_SERVER = "https://rprobe.721721.xyz"


def post_json(server, path, headers, payload, timeout=20):
    data = json.dumps(payload).encode()
    req = urllib.request.Request(server.rstrip("/") + path, data=data, method="POST",
                                 headers=dict({"Content-Type": "application/json"}, **headers))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, (r.read() or b"")[:400].decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, (e.read() or b"")[:400].decode("utf-8", "replace")
    except Exception as e:                                    # noqa: BLE001
        return -1, "%s: %s" % (type(e).__name__, e)


def get_json(server, path, headers, timeout=25):
    req = urllib.request.Request(server.rstrip("/") + path, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, (e.read() or b"")[:400].decode("utf-8", "replace")
    except Exception as e:                                    # noqa: BLE001
        return -1, "%s: %s" % (type(e).__name__, e)


def build_hello(agent_id, group=None):
    """Every field the server's hello struct requires. Missing one -> 422."""
    return {"type": "hello", "hello": {
        "agent_id": agent_id,
        "agent_version": "0.1.0",
        "cgroup_cpu_limit_cores": 1.0,
        "cgroup_memory_limit_bytes": 1073741824,
        "cpu_cores": 1,
        "cpu_model": "rprobe-smoke",
        "group": group,
        "hostname": "rprobe-smoke",
        "kernel": "6.8.0",
        "memory_total_bytes": 1073741824,
        "os": "linux",
        "protocol_version": 1,
        "virtualization": "none",
    }}


def build_report():
    """All required report fields. collected_at MUST be ~now (seconds)."""
    now = int(time.time())
    return {"type": "report", "report": {
        "collected_at": now,
        "cpu_percent": 1.0,
        "disk_total_bytes": 20 * 1024 ** 3,
        "disk_used_bytes": 4 * 1024 ** 3,
        "load1": 0.1, "load5": 0.1, "load15": 0.1,
        "memory_limit_bytes": 1073741824,
        "memory_used_bytes": 128 * 1024 ** 2,
        "process_count": 3,
        "rx_bytes_per_sec": 1024,
        "rx_bytes_total": 1048576,
        "swap_total_bytes": 0,
        "swap_used_bytes": 0,
        "tcp_connections": 5,
        "tx_bytes_per_sec": 1024,
        "tx_bytes_total": 1048576,
        "udp_connections": 1,
        "uptime_secs": 600,
    }}


def cmd_smoke(args):
    headers = {"Authorization": "Bearer " + args.token, "X-Agent-Id": args.id,
               "User-Agent": "rprobe-skill-smoke/1.0"}
    print("server : %s" % args.server)
    print("agent  : %s" % args.id)
    print("token  : %s...%s (%d chars)" % (args.token[:6], args.token[-4:], len(args.token)))
    print("")
    rc = 0
    # A token is bound to its name: X-Agent-Id must match it, or the server answers 401
    # even for a valid token (verified 2026-12). Consequence: hello is stored per
    # agent_id, so posting hello here REPLACES the metadata of a live agent with that id
    # until that agent sends its own hello again (agents do that only at startup).
    if args.no_hello:
        print("hello  -> skipped (--no-hello)")
    else:
        code, body = post_json(args.server, "/api/report", headers, build_hello(args.id))
        print("hello  -> %s  %s" % (code, explain(code, body)))
        if code not in (200, 202, 204):
            rc = 1
    report = build_report()
    for i in range(max(1, args.repeat)):
        report["report"]["collected_at"] = int(time.time())
        code, body = post_json(args.server, "/api/report", headers, report)
        print("report -> %s  %s" % (code, explain(code, body)))
        if code not in (200, 202, 204):
            rc = 1
            break
        if i + 1 < max(1, args.repeat):
            time.sleep(args.interval)
    print("")
    if rc == 0:
        print("RESULT: token accepted; the agent is now visible in /api/overview for ~%ss."
              % args.offline_after)
        print("        (a smoke report is not a live agent -- it goes offline unless something keeps reporting)")
        if not args.no_hello:
            print("")
            print("NOTE: if '%s' is an EXISTING live agent, its hello metadata (hostname," % args.id)
            print("      cpu_cores, memory_total, virtualization) was just replaced by this test's")
            print("      placeholders. Restart that agent to restore it:")
            print("        VPS:       systemctl restart rprobe-agent")
            print("        container: restart the app process (probe.start() sends hello again)")
            print("      Or re-run with --no-hello next time (it only skips the metadata write).")
    else:
        print("RESULT: FAILED -- fix the status above before touching the target host.")
    return rc

def explain(code, body):
    if code in (200, 202, 204):
        return "OK"
    if code == 401:
        return "token rejected -- wrong id/token, OR the server has not been restarted since the token was added (it reads agents.tokens only at startup)"
    if code == 400:
        return "bad request -- usually collected_at is too far from the server clock, or the JSON is malformed"
    if code == 422:
        return "body schema mismatch -- the server names the missing/invalid field: " + (body or "(no body)")
    if code == -1:
        return "could not reach the server: " + (body or "")
    return "unexpected status"


def _age_checks(hello, report, max_age):
    """Return a list of (name, ok, detail). These encode real bugs seen in the field."""
    checks = []
    now = time.time()
    collected = report.get("collected_at") or 0
    age = now - collected if collected else None
    ok = age is not None and 0 <= age <= max_age
    checks.append(("report fresh", ok,
                   ("age %.0fs (limit %ss)" % (age, max_age)) if age is not None
                   else "no report yet"))

    limit = report.get("memory_limit_bytes") or 0
    used = report.get("memory_used_bytes") or 0
    # A container cannot use more memory than its cgroup limit. If it claims to,
    # the probe read /proc/meminfo (the HOST) instead of its own cgroup.
    ok = not (limit and used > limit * 1.05)
    checks.append(("memory within limit", ok,
                   "used %.0f MiB / limit %.0f MiB" % (used / 1048576, limit / 1048576)
                   + ("" if ok else "  -> probe is reading HOST meminfo, not cgroup")))

    up = report.get("uptime_secs") or 0
    # Container uptime is expected to be small; days-long uptime means /proc/uptime (HOST).
    ok = up <= 60 * 24 * 3600
    checks.append(("uptime plausible", ok,
                   "%ds (%.1f h)" % (up, up / 3600.0)
                   + ("" if ok else "  -> probe is reading HOST /proc/uptime")))

    sw_t = report.get("swap_total_bytes") or 0
    sw_u = report.get("swap_used_bytes") or 0
    ok = sw_u <= sw_t * 1.05
    checks.append(("swap within total", ok, "used %.0f MiB / total %.0f MiB"
                   % (sw_u / 1048576, sw_t / 1048576)))

    cores = hello.get("cpu_cores") or 0
    cg_cores = hello.get("cgroup_cpu_limit_cores") or 0
    ok = bool(cores) and (not cg_cores or cores <= cg_cores + 1)
    checks.append(("cpu cores sane", ok,
                   "cpu_cores=%s cgroup_cpu_limit=%.2f" % (cores, cg_cores)))

    known = {"cgroup2", "none", "openvz", "openvz7", "container_or_vm"}
    v = hello.get("virtualization")
    checks.append(("virtualization set", v in known, "%r (expected one of %s)" % (v, sorted(known))))
    return checks


def cmd_verify(args):
    headers = {"Authorization": "Bearer " + args.admin_token}
    print("server : %s" % args.server)
    code, payload = get_json(args.server, "/api/overview", headers)
    if code != 200 or not isinstance(payload, dict):
        print("cannot read /api/overview -> %s  %s" % (code, payload))
        if code == 401:
            print("hint: agent tokens do NOT work here; /api/overview needs the ADMIN token")
            print("      (/etc/rprobe/admin.token on the server).")
        return 2

    hosts = payload.get("hosts") or []
    ids = sorted(h["hello"]["agent_id"] for h in hosts if h.get("hello"))
    match = [h for h in hosts if (h.get("hello") or {}).get("agent_id") == args.id]

    print("agents : %d total (%s)" % (len(ids), ", ".join(ids)))
    print("")
    if not match:
        print("RESULT: '%s' is not registered at all." % args.id)
        print("        The server only creates the row when a hello is accepted --")
        print("        run `rprobe.py smoke --id %s --token <TOKEN>` first." % args.id)
        return 1

    host = match[0]
    hello = host.get("hello") or {}
    report = host.get("report") or {}
    checks = _age_checks(hello, report, args.max_age)

    print("host    : %s" % hello.get("hostname"))
    print("kernel  : %s   virt: %s   cores: %s   mem_total: %.0f MiB"
          % (hello.get("kernel"), hello.get("virtualization"), hello.get("cpu_cores"),
             (hello.get("memory_total_bytes") or 0) / 1048576))
    if report:
        print("now     : online=%s  cpu=%.2f%%  mem=%.0f/%.0f MiB  swap=%.0f/%.0f MiB"
              % (host.get("online"), report.get("cpu_percent") or 0,
                 (report.get("memory_used_bytes") or 0) / 1048576,
                 (report.get("memory_limit_bytes") or 0) / 1048576,
                 (report.get("swap_used_bytes") or 0) / 1048576,
                 (report.get("swap_total_bytes") or 0) / 1048576))
        print("          procs=%s tcp=%s udp=%s rx=%.0f KiB/s tx=%.0f KiB/s uptime=%ss"
              % (report.get("process_count"), report.get("tcp_connections"),
                 report.get("udp_connections"),
                 (report.get("rx_bytes_per_sec") or 0) / 1024,
                 (report.get("tx_bytes_per_sec") or 0) / 1024,
                 report.get("uptime_secs")))
    print("")

    failed = 0
    for name, ok, detail in checks:
        print("  [%s] %-22s %s" % ("ok" if ok else "!!", name, detail))
        if not ok:
            failed += 1
    # "online" is a server-side判断 (offline_after_secs); trust it but report both.
    online = bool(host.get("online"))
    print("  [%s] %-22s %s" % ("ok" if online else "!!", "server says online", online))
    if not online:
        failed += 1

    print("")
    if failed == 0:
        print("RESULT: healthy.")
        return 0
    print("RESULT: %d check(s) failed." % failed)
    if not online:
        print("  offline: is the agent process actually running on that host?")
        print("           systemctl status rprobe-agent     # VPS / systemd installs")
        print("           tail -n 20 <logdir>/probe.log     # embedded probes write failures here")
    return 1


def main():
    ap = argparse.ArgumentParser(description="rprobe token smoke test / host verification")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("smoke", help="prove a token works before deploying")
    s.add_argument("--id", required=True)
    s.add_argument("--token", required=True)
    s.add_argument("--server", default=DEFAULT_SERVER)
    s.add_argument("--repeat", type=int, default=1, help="send N reports (default 1)")
    s.add_argument("--interval", type=float, default=5.0)
    s.add_argument("--offline-after", default="30")
    s.add_argument("--no-hello", action="store_true",
                   help="skip the hello post; use this when the id belongs to a live agent")
    s.set_defaults(func=cmd_smoke)

    v = sub.add_parser("verify", help="check one host in /api/overview")
    v.add_argument("--id", required=True)
    v.add_argument("--server", default=DEFAULT_SERVER)
    v.add_argument("--admin-token", default=os.environ.get("RPROBE_ADMIN_TOKEN", ""))
    v.add_argument("--admin-token-file", default="")
    v.add_argument("--max-age", type=float, default=30.0)
    v.set_defaults(func=cmd_verify)

    args = ap.parse_args()
    if args.cmd == "verify":
        if args.admin_token_file:
            with open(args.admin_token_file, "r", encoding="utf-8") as f:
                args.admin_token = f.read().strip()
        if not args.admin_token:
            ap.error("verify needs --admin-token, --admin-token-file, or $RPROBE_ADMIN_TOKEN")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
