#!/usr/bin/env python3
"""collect-linux.py -- reference collector for the rprobe agent payload.

Use it for three things:

1. **Dry-run on any Linux box** to see exactly what your probe would report, before
   wiring anything into an application:
       python3 collect-linux.py --id myhost
2. **Send once** to prove a token + the payload shape in one shot:
       python3 collect-linux.py --id myhost --server https://rprobe.example --token <TOK> --send
3. **Reference implementation** when the language you need is not Node or Go: the
   cgroup-vs-/proc decisions below are the ones that actually matter inside Docker.

Why cgroup-first: inside a container, /proc/meminfo, /proc/stat, /proc/uptime and
/proc/loadavg describe the HOST, not the container. A probe that reads them reports
tens of GB of memory and a 21-day uptime for a 6 GiB container. So memory, CPU,
swap and uptime come from cgroup; only loadavg is unavoidably host-wide (report it
and say so).

--root lets you point at a captured tree (handy for testing, or for reading a
container's /proc from the host); it defaults to "/".
"""
import argparse
import json
import os
import platform
import socket
import sys
import time
import urllib.error
import urllib.request

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:
    pass

CLK_TCK = 100.0          # USER_HZ on every mainstream Linux; only used for PID-1 starttime


def _read(root, path):
    try:
        with open(os.path.join(root, path.lstrip("/")), "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return None


def _num(txt):
    if txt is None:
        return None
    try:
        return int(txt.strip().split()[0])
    except Exception:
        return None


def cgroup_version(root):
    return "2" if _read(root, "/sys/fs/cgroup/cgroup.controllers") is not None else "1"


def cgroup_limits(root):
    """memory.max / cpu.max (v2) with v1 fallbacks. Returns (mem_bytes, cpu_cores)."""
    mem = _num(_read(root, "/sys/fs/cgroup/memory.max"))
    cpu = None
    raw = _read(root, "/sys/fs/cgroup/cpu.max")
    if raw:
        parts = raw.split()
        if parts and parts[0] != "max":
            quota = float(parts[0])
            period = float(parts[1]) if len(parts) > 1 else 100000.0
            if quota > 0 and period > 0:
                cpu = quota / period
    if mem is None:
        mem = _num(_read(root, "/sys/fs/cgroup/memory/memory.limit_in_bytes"))
    if cpu is None:
        quota = _num(_read(root, "/sys/fs/cgroup/cpu/cpu.cfs_quota_us"))
        period = _num(_read(root, "/sys/fs/cgroup/cpu/cpu.cfs_period_us"))
        if quota and period and quota > 0 and period > 0:
            cpu = quota / period
    # v2 "no limit" is the literal "max", which _num() returns None for; v1 uses a
    # huge sentinel. Anything above 1 PiB means "unlimited".
    if mem is not None and mem > 1 << 50:
        mem = None
    return mem, cpu


def cgroup_usage(root):
    v2 = cgroup_version(root) == "2"
    mem = _num(_read(root, "/sys/fs/cgroup/memory.current")) if v2 else \
        _num(_read(root, "/sys/fs/cgroup/memory/memory.usage_in_bytes"))
    swap = _num(_read(root, "/sys/fs/cgroup/memory.swap.current")) if v2 else \
        _num(_read(root, "/sys/fs/cgroup/memory/memory.memsw.usage_in_bytes"))
    swap_max = None
    if v2:
        raw = _read(root, "/sys/fs/cgroup/memory.swap.max")
        if raw and raw.strip() != "max":
            swap_max = _num(raw)
    cpu_usec = None
    if v2:
        stat = _read(root, "/sys/fs/cgroup/cpu.stat")
        if stat:
            for line in stat.splitlines():
                if line.startswith("usage_usec"):
                    cpu_usec = int(line.split()[1])
    else:
        ns = _num(_read(root, "/sys/fs/cgroup/cpu/cpuacct.usage"))
        if ns is not None:
            cpu_usec = ns // 1000
    return {"mem_used": mem, "swap_used": swap, "swap_total": swap_max, "cpu_usec": cpu_usec}


def host_progress(root):
    """CPU samples from /proc/stat (fallback only)."""
    txt = _read(root, "/proc/stat")
    if not txt:
        return None
    f = txt.splitlines()[0].split()[1:]
    try:
        vals = [int(x) for x in f]
    except Exception:
        return None
    if len(vals) < 4:
        return None
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return {"total": sum(vals), "idle": idle}


def net_totals(root):
    txt = _read(root, "/proc/net/dev")
    if not txt:
        return None
    rx = tx = 0
    for line in txt.splitlines()[2:]:
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        if name.strip() == "lo":
            continue
        f = rest.split()
        if len(f) >= 9:
            rx += int(f[0])
            tx += int(f[8])
    return {"rx": rx, "tx": tx}


def count_rows(root, path):
    txt = _read(root, path)
    if not txt:
        return 0
    return max(0, len([l for l in txt.splitlines() if l.strip()]) - 1)


def container_uptime(root):
    """PID 1 starttime + btime. /proc/uptime is the HOST's uptime inside a container."""
    stat = _read(root, "/proc/stat") or ""
    btime = None
    for line in stat.splitlines():
        if line.startswith("btime"):
            btime = int(line.split()[1])
            break
    p1 = _read(root, "/proc/1/stat")
    if btime is None or not p1:
        return None
    try:
        tail = p1[p1.rindex(")") + 2:].split()
        start_ticks = int(tail[19])
    except Exception:
        return None
    start = btime + start_ticks / CLK_TCK
    up = time.time() - start
    return up if 0 < up < 3600 * 24 * 365 * 10 else None


def virtual_mem(root):
    txt = _read(root, "/proc/meminfo") or ""
    out = {}
    for line in txt.splitlines():
        k, _, v = line.partition(":")
        parts = v.split()
        if parts:
            try:
                out[k.strip()] = int(parts[0]) * 1024
            except Exception:
                pass
    return out


def virtualization(root):
    if _read(root, "/proc/user_beancounters"):
        return "openvz7"
    if _read(root, "/proc/vz"):
        return "openvz"
    if cgroup_version(root) == "2":
        return "cgroup2"
    return "none"


def cpu_model(root):
    txt = _read(root, "/proc/cpuinfo") or ""
    for line in txt.splitlines():
        if line.lower().startswith("model name"):
            return line.split(":", 1)[1].strip()
    return ""


def build(root, agent_id, group=None, prev=None):
    """Return (hello, report, state). state carries the counters the next call needs."""
    mem_limit, cpu_limit = cgroup_limits(root)
    use = cgroup_usage(root)
    vm = virtual_mem(root)

    if not os.path.isdir(root) or root == "/":
        hostname = socket.gethostname()
        kernel = platform.release()
    else:
        hostname = (_read(root, "/proc/sys/kernel/hostname") or "container").strip()
        kernel = (_read(root, "/proc/sys/kernel/osrelease") or "").strip()

    mem_total = mem_limit or vm.get("MemTotal") or 0
    hello = {"type": "hello", "hello": {
        "agent_id": agent_id,
        "agent_version": "0.1.0",
        "cgroup_cpu_limit_cores": cpu_limit or 0,
        "cgroup_memory_limit_bytes": mem_limit or 0,
        "cpu_cores": int(round(cpu_limit)) if cpu_limit else os.cpu_count() or 1,
        "cpu_model": cpu_model(root),
        "group": group,
        "hostname": hostname,
        "kernel": kernel,
        "memory_total_bytes": mem_total,
        "os": "linux",
        "protocol_version": 1,
        "virtualization": virtualization(root),
    }}

    prev = prev or {}
    now = int(time.time())

    # CPU%: prefer cgroup cpu.stat deltas (container scope), fall back to /proc/stat.
    cpu_pct = 0.0
    if use["cpu_usec"] is not None and prev.get("cpu_usec") is not None:
        dt_ns = (use["cpu_usec"] - prev["cpu_usec"]) * 1000
        dt_s = max(1.0, time.time() - prev["cpu_at"])
        cpu_pct = max(0.0, min(100.0 * (os.cpu_count() or 1), (dt_ns / 1e9) / dt_s * 100.0))
    else:
        cur = host_progress(root)
        if cur and prev.get("stat"):
            dt = cur["total"] - prev["stat"]["total"]
            di = cur["idle"] - prev["stat"]["idle"]
            if dt > 0:
                cpu_pct = max(0.0, min(100.0, (1 - di / dt) * 100.0))

    net = net_totals(root) or {"rx": 0, "tx": 0}
    rx_rate = tx_rate = 0.0
    if prev.get("net") is not None:
        dt = max(1.0, time.time() - prev["net_at"])
        rx_rate = max(0.0, (net["rx"] - prev["net"]["rx"]) / dt)
        tx_rate = max(0.0, (net["tx"] - prev["net"]["tx"]) / dt)

    load = (_read(root, "/proc/loadavg") or "").split()
    try:
        l1, l5, l15 = (float(load[0]), float(load[1]), float(load[2]))
    except Exception:
        l1 = l5 = l15 = 0.0

    try:
        st = os.statvfs(root if os.path.isdir(root) else "/")
        disk_total = st.f_blocks * st.f_frsize
        disk_used = (st.f_blocks - st.f_bfree) * st.f_frsize
    except Exception:
        disk_total = disk_used = 0

    procs = 0
    try:
        procs = len([d for d in os.listdir(os.path.join(root, "proc"))
                     if d.isdigit()]) if os.path.isdir(os.path.join(root, "proc")) else 0
    except Exception:
        pass

    up = container_uptime(root)
    if up is None:
        up = float((_read(root, "/proc/uptime") or "0").split()[0] or 0)

    report = {"type": "report", "report": {
        "collected_at": now,
        "cpu_percent": round(cpu_pct, 2),
        "disk_total_bytes": disk_total,
        "disk_used_bytes": disk_used,
        "load1": l1, "load5": l5, "load15": l15,
        "memory_limit_bytes": mem_total,
        "memory_used_bytes": use["mem_used"] if use["mem_used"] is not None
        else max(0, (vm.get("MemTotal") or 0) - (vm.get("MemAvailable") or 0)),
        "process_count": procs,
        "rx_bytes_per_sec": int(rx_rate),
        "rx_bytes_total": net["rx"],
        "swap_total_bytes": use["swap_total"] if use["swap_total"] is not None
        else vm.get("SwapTotal", 0),
        "swap_used_bytes": use["swap_used"] if use["swap_used"] is not None
        else max(0, vm.get("SwapTotal", 0) - vm.get("SwapFree", 0)),
        "tcp_connections": count_rows(root, "/proc/net/tcp") + count_rows(root, "/proc/net/tcp6"),
        "tx_bytes_per_sec": int(tx_rate),
        "tx_bytes_total": net["tx"],
        "udp_connections": count_rows(root, "/proc/net/udp") + count_rows(root, "/proc/net/udp6"),
        "uptime_secs": int(up),
    }}
    state = {"cpu_usec": use["cpu_usec"], "cpu_at": time.time(),
             "stat": host_progress(root), "net": net, "net_at": time.time()}
    return hello, report, state


def post(server, token, agent_id, payload, timeout=15):
    req = urllib.request.Request(
        server.rstrip("/") + "/api/report", data=json.dumps(payload).encode(),
        method="POST",
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + token,
                 "X-Agent-Id": agent_id})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, ""
    except urllib.error.HTTPError as e:
        return e.code, (e.read() or b"")[:300].decode("utf-8", "replace")
    except Exception as e:                                    # noqa: BLE001
        return -1, "%s: %s" % (type(e).__name__, e)


def main():
    ap = argparse.ArgumentParser(description="rprobe reference collector (Linux/cgroup aware)")
    ap.add_argument("--id", default=socket.gethostname(), help="agent id (must match the token)")
    ap.add_argument("--root", default="/", help="filesystem root to read /proc and cgroup from")
    ap.add_argument("--group", default=None)
    ap.add_argument("--server", default="", help="e.g. https://rprobe.example")
    ap.add_argument("--token", default=os.environ.get("RPROBE_TOKEN", ""))
    ap.add_argument("--send", action="store_true", help="POST hello+report instead of printing")
    ap.add_argument("--interval", type=float, default=5.0, help="with --send: repeat forever")
    ap.add_argument("--once", action="store_true", help="with --send: send one pair and exit")
    a = ap.parse_args()

    prev = None
    hello = report = None
    for _ in range(2 if a.send and not a.once else 1):
        hello, report, state = build(a.root, a.id, a.group, prev)
        prev = state
        if a.send and not a.once:
            time.sleep(0.0)   # second sample gives a real cpu/rate delta
    if not a.send:
        print(json.dumps({"hello": hello["hello"], "report": report["report"]},
                         indent=2, ensure_ascii=False))
        return 0

    if not a.server or not a.token:
        print("--send needs --server and --token (or $RPROBE_TOKEN)", file=sys.stderr)
        return 2

    first = True
    while True:
        if first:
            code, body = post(a.server, a.token, a.id, hello)
            print("hello  -> %s %s" % (code, body))
            first = False
        # refresh the report each round so collected_at stays current
        _, report, prev = build(a.root, a.id, a.group, prev)
        code, body = post(a.server, a.token, a.id, report)
        print("report -> %s %s" % (code, body))
        if a.once:
            return 0 if code in (200, 202, 204) else 1
        time.sleep(a.interval)


if __name__ == "__main__":
    sys.exit(main())
