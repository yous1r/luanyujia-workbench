/**
 * rprobe-probe.js -- embeddable rprobe agent for Node apps inside containers.
 *
 * Use this when the target cannot run a persistent systemd unit (Pterodactyl-style
 * game panels, PaaS, "one process, no root" containers). It reports over plain HTTP
 * on an interval, so it needs no WebSocket client and no extra dependency.
 *
 *   const { createProbe } = require('./rprobe-probe');
 *   const probe = createProbe({
 *     url: 'https://rprobe.example',      // server base URL, no trailing /api
 *     id: 'nodaroo-node',                // must match the token's name exactly
 *     token: '…64 hex…',
 *     intervalSec: 5,
 *     logFile: '/home/container/probe.log',  // optional; failures land here
 *     log: (level, msg) => {},           // optional sink into your own logger
 *   });
 *   probe.start();      // fire-and-forget, never throws
 *   probe.stop();       // idempotent
 *   probe.snapshot();   // { hello, report } for local debugging, no network
 *
 * Design rules that matter (each one is a bug we actually hit):
 *  - Never throw, never reject into the host app. A monitoring probe must not be
 *    able to take the application down.
 *  - Inside a container /proc/meminfo, /proc/stat, /proc/uptime describe the HOST.
 *    Memory, CPU and uptime therefore come from cgroup first, /proc only as a
 *    fallback. Reporting host numbers under a container's id is the classic bug.
 *  - The report struct is strict: a missing field is rejected with 422 and the
 *    server names it. Keep every field below.
 *  - collected_at must be ~now in seconds; a stale clock gets 400.
 *  - Authorization AND X-Agent-Id must both be sent, and the id must equal the
 *    token's name, otherwise 401 even with a valid token.
 */

'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const http = require('http');
const https = require('https');

const CLK_TCK = 100;

function readText(p) {
  try { return fs.readFileSync(p, 'utf8'); } catch (e) { return null; }
}
function readNum(p) {
  const t = readText(p);
  if (t === null) return null;
  const n = Number(String(t).trim().split(/\s+/)[0]);
  return Number.isFinite(n) ? n : null;
}

// ---------------------------------------------------------------- collectors

function cgroupVersion() {
  return readText('/sys/fs/cgroup/cgroup.controllers') !== null ? '2' : '1';
}

function cgroupLimits() {
  let mem = readNum('/sys/fs/cgroup/memory.max');
  let cpu = null;
  const cpuMax = readText('/sys/fs/cgroup/cpu.max');
  if (cpuMax) {
    const p = String(cpuMax).trim().split(/\s+/);
    if (p[0] !== 'max') {
      const quota = Number(p[0]);
      const period = Number(p[1] || 100000);
      if (quota > 0 && period > 0) cpu = quota / period;
    }
  }
  if (mem === null) mem = readNum('/sys/fs/cgroup/memory/memory.limit_in_bytes');
  if (cpu === null) {
    const q = readNum('/sys/fs/cgroup/cpu/cpu.cfs_quota_us');
    const per = readNum('/sys/fs/cgroup/cpu/cpu.cfs_period_us');
    if (q !== null && q > 0 && per > 0) cpu = q / per;
  }
  if (mem !== null && mem > 1099511627776) mem = null;   // v1 "unlimited" sentinel
  return { mem, cpu };
}

function cgroupUsage() {
  const v2 = cgroupVersion() === '2';
  const mem = v2
    ? readNum('/sys/fs/cgroup/memory.current')
    : readNum('/sys/fs/cgroup/memory/memory.usage_in_bytes');
  const swap = v2
    ? readNum('/sys/fs/cgroup/memory.swap.current')
    : readNum('/sys/fs/cgroup/memory/memory.memsw.usage_in_bytes');
  let swapMax = null;
  if (v2) {
    const raw = readText('/sys/fs/cgroup/memory.swap.max');
    if (raw && raw.trim() !== 'max') swapMax = readNum('/sys/fs/cgroup/memory.swap.max');
  }
  let cpuUsec = null;
  if (v2) {
    const st = readText('/sys/fs/cgroup/cpu.stat');
    if (st) {
      const m = /^usage_usec\s+(\d+)$/m.exec(st);
      if (m) cpuUsec = Number(m[1]);
    }
  } else {
    const ns = readNum('/sys/fs/cgroup/cpu/cpuacct.usage');
    if (ns !== null) cpuUsec = Math.floor(ns / 1000);
  }
  return { v2, mem, swap, swapMax, cpuUsec };
}

function procStat() {
  const t = readText('/proc/stat');
  if (!t) return null;
  const f = (t.split('\n')[0] || '').trim().split(/\s+/).slice(1).map(Number);
  if (f.length < 4 || f.some(n => !Number.isFinite(n))) return null;
  const idle = f[3] + (f[4] || 0);
  return { total: f.reduce((a, b) => a + b, 0), idle };
}

function netTotals() {
  const t = readText('/proc/net/dev');
  if (!t) return null;
  let rx = 0;
  let tx = 0;
  for (const line of t.split('\n').slice(2)) {
    const i = line.indexOf(':');
    if (i < 0) continue;
    if (line.slice(0, i).trim() === 'lo') continue;
    const f = line.slice(i + 1).trim().split(/\s+/).map(Number);
    if (f.length >= 9 && Number.isFinite(f[0]) && Number.isFinite(f[8])) { rx += f[0]; tx += f[8]; }
  }
  return { rx, tx };
}

function countRows(file) {
  const t = readText(file);
  if (!t) return 0;
  return Math.max(0, t.split('\n').filter(l => l.trim()).length - 1);
}

// /proc/uptime is the HOST's uptime inside a container; PID 1 starttime is ours.
function containerUptime() {
  const st = readText('/proc/stat');
  const btime = st ? /^btime\s+(\d+)$/m.exec(st) : null;
  const p1 = readText('/proc/1/stat');
  if (!btime || !p1) return null;
  const close = p1.lastIndexOf(')');
  if (close < 0) return null;
  const f = p1.slice(close + 2).trim().split(/\s+/);
  const ticks = Number(f[19]);
  if (!Number.isFinite(ticks)) return null;
  const up = Date.now() / 1000 - (Number(btime[1]) + ticks / CLK_TCK);
  return up > 0 && up < 315360000 ? up : null;
}

function meminfo() {
  const t = readText('/proc/meminfo');
  const out = {};
  if (!t) return out;
  for (const line of t.split('\n')) {
    const m = /^(\w+):\s+(\d+)/.exec(line);
    if (m) out[m[1]] = Number(m[2]) * 1024;
  }
  return out;
}

function cpuModel() {
  const t = readText('/proc/cpuinfo');
  if (!t) return '';
  const m = /^model name\s*:\s*(.+)$/m.exec(t) || /^Model\s*:\s*(.+)$/m.exec(t);
  return m ? m[1].trim() : '';
}

function virtualization() {
  if (readText('/proc/user_beancounters')) return 'openvz7';
  if (readText('/proc/vz')) return 'openvz';
  if (cgroupVersion() === '2') return 'cgroup2';
  return 'none';
}

// ---------------------------------------------------------------- probe

function createProbe(opts) {
  const o = opts || {};
  const url = String(o.url || '').replace(/\/+$/, '');
  const id = String(o.id || '');
  const token = String(o.token || '');
  const intervalSec = Math.min(60, Math.max(1, Number(o.intervalSec) || 5));
  const group = o.group || null;
  const logFile = o.logFile || '';
  const logSink = typeof o.log === 'function' ? o.log : null;
  const timeoutMs = Number(o.timeoutMs) || 8000;
  const helloEveryMs = Number(o.helloEveryMs) || 300000;

  const enabled = !!(url && id && token) && process.platform === 'linux';
  const state = {
    timer: null, ok: 0, fails: 0, lastErr: '', warned: false,
    helloSentAt: 0, prevCpuUsec: null, prevCpuAt: 0, prevStat: null, prevNet: null,
  };

  const say = (level, msg) => {
    if (logSink) { try { logSink(level, msg); } catch (e) { /* ignore */ } }
    if (!logFile) return;
    try {
      let cur = '';
      try { cur = fs.readFileSync(logFile, 'utf8'); } catch (e) { /* first write */ }
      const lines = (cur + new Date().toISOString() + ' [' + level + '] ' + msg + '\n')
        .split('\n').slice(-200);
      fs.writeFileSync(logFile, lines.join('\n'));
    } catch (e) { /* a broken log path must not break anything */ }
  };

  function buildHello() {
    const cg = cgroupLimits();
    const mi = meminfo();
    return {
      type: 'hello',
      hello: {
        agent_id: id,
        agent_version: '0.1.0',
        cgroup_cpu_limit_cores: cg.cpu || 0,
        cgroup_memory_limit_bytes: cg.mem || 0,
        cpu_cores: cg.cpu ? Math.max(1, Math.round(cg.cpu)) : os.cpus().length,
        cpu_model: cpuModel(),
        group,
        hostname: os.hostname(),
        kernel: os.release(),
        memory_total_bytes: cg.mem || mi.MemTotal || os.totalmem(),
        os: 'linux',
        protocol_version: 1,
        virtualization: virtualization(),
      },
    };
  }

  function buildReport() {
    const now = Math.floor(Date.now() / 1000);
    const cg = cgroupLimits();
    const use = cgroupUsage();
    const mi = meminfo();
    const st = procStat();
    const net = netTotals();

    // CPU%: cgroup delta is the container's own CPU; /proc/stat is the host's.
    let cpuPercent = 0;
    if (use.cpuUsec !== null) {
      if (state.prevCpuUsec !== null) {
        const dU = use.cpuUsec - state.prevCpuUsec;
        const dt = Math.max(1, (Date.now() - state.prevCpuAt) / 1000);
        if (dU >= 0) cpuPercent = (dU / 1e6) / dt * 100;
      }
      state.prevCpuUsec = use.cpuUsec;
      state.prevCpuAt = Date.now();
    } else if (st && state.prevStat) {
      const dt = st.total - state.prevStat.total;
      const di = st.idle - state.prevStat.idle;
      if (dt > 0) cpuPercent = Math.max(0, Math.min(100, (1 - di / dt) * 100));
    }
    if (st) state.prevStat = st;

    let rxRate = 0;
    let txRate = 0;
    if (net && state.prevNet) {
      const dt = Math.max(1, now - state.prevNet.at);
      rxRate = Math.max(0, (net.rx - state.prevNet.rx) / dt);
      txRate = Math.max(0, (net.tx - state.prevNet.tx) / dt);
    }
    if (net) state.prevNet = { rx: net.rx, tx: net.tx, at: now };

    const la = String(readText('/proc/loadavg') || '').trim().split(/\s+/).map(Number);
    let diskTotal = 0;
    let diskUsed = 0;
    try {
      const s = fs.statfsSync('/');
      diskTotal = s.bsize * s.blocks;
      diskUsed = s.bsize * (s.blocks - s.bfree);
    } catch (e) { /* statfsSync needs Node 18.15+; older kernels/paths */ }

    let procs = 0;
    try { procs = fs.readdirSync('/proc').filter(x => /^\d+$/.test(x)).length; } catch (e) { /* ignore */ }

    const upContainer = containerUptime();
    const upHost = Number(String(readText('/proc/uptime') || '0').trim().split(/\s+/)[0]) || 0;

    return {
      type: 'report',
      report: {
        collected_at: now,
        cpu_percent: Math.round(cpuPercent * 100) / 100,
        disk_total_bytes: diskTotal,
        disk_used_bytes: diskUsed,
        load1: Number.isFinite(la[0]) ? la[0] : 0,
        load5: Number.isFinite(la[1]) ? la[1] : 0,
        load15: Number.isFinite(la[2]) ? la[2] : 0,
        memory_limit_bytes: cg.mem || mi.MemTotal || os.totalmem(),
        memory_used_bytes: use.mem !== null ? use.mem
          : Math.max(0, (mi.MemTotal || 0) - (mi.MemAvailable || 0)),
        process_count: procs,
        rx_bytes_per_sec: Math.round(rxRate),
        rx_bytes_total: net ? net.rx : 0,
        swap_total_bytes: use.swapMax !== null ? use.swapMax : (mi.SwapTotal || 0),
        swap_used_bytes: use.swap !== null ? use.swap
          : Math.max(0, (mi.SwapTotal || 0) - (mi.SwapFree || 0)),
        tcp_connections: countRows('/proc/net/tcp') + countRows('/proc/net/tcp6'),
        tx_bytes_per_sec: Math.round(txRate),
        tx_bytes_total: net ? net.tx : 0,
        udp_connections: countRows('/proc/net/udp') + countRows('/proc/net/udp6'),
        uptime_secs: Math.round(upContainer !== null ? upContainer : upHost),
      },
    };
  }

  function post(payload) {
    return new Promise(resolve => {
      let u;
      try { u = new URL(url + '/api/report'); } catch (e) {
        return resolve({ ok: false, err: 'bad url' });
      }
      const body = JSON.stringify(payload);
      const lib = u.protocol === 'http:' ? http : https;
      const req = lib.request({
        hostname: u.hostname,
        port: u.port || (u.protocol === 'http:' ? 80 : 443),
        path: u.pathname + u.search,
        method: 'POST',
        timeout: timeoutMs,
        headers: {
          'Content-Type': 'application/json',
          'Content-Length': Buffer.byteLength(body),
          Authorization: 'Bearer ' + token,
          'X-Agent-Id': id,
          'User-Agent': 'rprobe-node-probe/0.1.0',
        },
      }, res => {
        let out = '';
        res.on('data', d => { out += d; });
        res.on('end', () => resolve({
          ok: res.statusCode >= 200 && res.statusCode < 300,
          code: res.statusCode,
          body: out.slice(0, 200),
        }));
      });
      req.on('timeout', () => { try { req.destroy(new Error('timeout')); } catch (e) { /* ignore */ } });
      req.on('error', e => resolve({ ok: false, err: String((e && e.message) || e) }));
      req.end(body);
    });
  }

  async function tick() {
    if (!enabled || state.stopped) return;
    try {
      if (!state.helloSentAt || Date.now() - state.helloSentAt > helloEveryMs) {
        const r = await post(buildHello());
        if (r.ok) state.helloSentAt = Date.now();
        else state.lastErr = r.err || ('hello HTTP ' + r.code);
      }
      const r = await post(buildReport());
      if (r.ok) {
        state.ok += 1;
        state.warned = false;
        if (state.ok === 1) say('info', 'connected to ' + url + ' as ' + id);
      } else {
        state.fails += 1;
        state.lastErr = r.err || ('report HTTP ' + r.code + ' ' + (r.body || ''));
        // Log every failure: a silent probe is indistinguishable from a dead host.
        say(state.fails >= 5 ? 'warn' : 'debug', 'report failed (' + state.fails + '): ' + state.lastErr);
      }
    } catch (e) {
      state.fails += 1;
      state.lastErr = String((e && e.message) || e);
      say('warn', 'tick threw: ' + state.lastErr);
    }
  }

  return {
    enabled,
    start() {
      if (!enabled || state.timer) return false;
      state.stopped = false;
      state.timer = setInterval(tick, intervalSec * 1000);
      if (state.timer.unref) state.timer.unref();      // never hold the process open
      tick();
      return true;
    },
    stop() {
      state.stopped = true;
      if (state.timer) { clearInterval(state.timer); state.timer = null; }
    },
    snapshot() {
      return { hello: buildHello(), report: buildReport() };
    },
    status() {
      return {
        enabled,
        ok: state.ok,
        fails: state.fails,
        lastError: state.lastErr,
        lastHelloAt: state.helloSentAt,
        running: !!state.timer,
      };
    },
  };
}

module.exports = { createProbe };

// Allow `node rprobe-probe.js --url … --id … --token … --once` for a quick check
// without touching the host application.
if (require.main === module) {
  const arg = (name, def) => {
    const i = process.argv.indexOf('--' + name);
    return i >= 0 && process.argv[i + 1] ? process.argv[i + 1] : def;
  };
  const probe = createProbe({
    url: arg('url', process.env.RPROBE_URL || ''),
    id: arg('id', process.env.RPROBE_ID || os.hostname()),
    token: arg('token', process.env.RPROBE_TOKEN || ''),
    intervalSec: Number(arg('interval', '5')),
    logFile: arg('log', ''),
    log: (lvl, msg) => console.log('[' + lvl + '] ' + msg),
  });
  const snap = probe.snapshot();
  console.log(JSON.stringify({ enabled: probe.enabled, hello: snap.hello.hello, report: snap.report.report },
    null, 2));
  if (process.argv.includes('--send')) {
    probe.start();
    setTimeout(() => {
      console.log(JSON.stringify(probe.status()));
      probe.stop();
      process.exit(probe.status().ok > 0 ? 0 : 1);
    }, Number(arg('wait-ms', '1500')));
  }
}
