# 容器里的采集口径（Docker / Pterodactyl）

在容器里写探针，**最大的坑不是协议，是 `/proc`**。Docker 默认不隔离 `/proc/meminfo`、`/proc/stat`、`/proc/uptime`、`/proc/loadavg`：它们描述的是**宿主机**。于是一个 6 GiB 的容器会报"用了 52 GB 内存、开机 21 天、磁盘 700 GB"。

这类错误不报错、不上报失败，只是数字全错——所以 `rprobe.py verify` 专门做了体检：

```
[!!] memory within limit    used 52209 MiB / limit 6451 MiB  -> probe is reading HOST meminfo, not cgroup
[!!] uptime plausible       1810562s (503.0 h)               -> probe is reading HOST /proc/uptime
```

看到上面两行，就是这个文件要解决的问题。

## 逐字段口径

| 字段 | ❌ 不要用 | ✅ 应该用 | 说明 |
|---|---|---|---|
| `memory_used_bytes` | `/proc/meminfo` 的 `MemTotal-MemAvailable` | cgroup v2 `memory.current`<br>cgroup v1 `memory/memory.usage_in_bytes` | 容器真实占用（含 page cache） |
| `memory_limit_bytes` | `MemTotal` | cgroup v2 `memory.max`<br>cgroup v1 `memory/memory.limit_in_bytes` | `memory.max` 字面值是 `max` 表示不限 → 回落 `MemTotal` |
| `memory_total_bytes`（hello） | `MemTotal` | 同上 cgroup 上限 | 面板显示的总量要对得上配额 |
| `cpu_percent` | `/proc/stat` 两帧差值 | cgroup v2 `cpu.stat` 的 `usage_usec` 差值<br>v1 `cpuacct.usage`（纳秒） | `/proc/stat` 是全宿主机 CPU |
| `cgroup_cpu_limit_cores` | — | v2 `cpu.max` → `quota/period`<br>v1 `cpu.cfs_quota_us/cfs_period_us` | `max` 或 `-1` 表示不限 → 填 0 |
| `swap_*` | `/proc/meminfo` 的 `SwapTotal` | v2 `memory.swap.max` / `memory.swap.current` | `max` 表示不限 → 宿主机 swap 或 0 |
| `uptime_secs` | `/proc/uptime` | `/proc/1/stat` 第 22 字段（starttime）+ `/proc/stat` 的 `btime` | 见下方公式 |
| `load1/5/15` | — | `/proc/loadavg` | **没法修**：容器没有自己的 loadavg，这是宿主机负载。面板会显示，属已知口径 |
| `disk_total/used` | — | `statvfs('/')` | 返回宿主文件系统；容器配额面板知道，探针不知道 |
| `process_count` | — | `/proc` 下纯数字目录数 | PID 命名空间隔离时是正确的 |
| `rx/tx_bytes_total` | 全部接口相加 | 排除 `lo` | 否则本地回环流量会把曲线抬高 |

### 容器 uptime 公式

```
starttime_sec = btime + (PID1 的 starttime 字段 / 100)     # USER_HZ 通常是 100
uptime        = now - starttime_sec
```

解析 `/proc/1/stat` 要用**最后一个** `)` 之后的字段，因为 comm 字段里可能有空格或括号：

```js
const close = stat.lastIndexOf(')');
const f = stat.slice(close + 2).trim().split(/\s+/);
const startTicks = Number(f[19]);          // 第 22 个字段 → 索引 19
```

合理性检查：`0 < uptime < 10 年`，否则认为解析失败、回落 `/proc/uptime`。

## cgroup v1 vs v2 判定

```js
const v2 = fs.existsSync('/sys/fs/cgroup/cgroup.controllers');
```

两者路径完全不同，**都要实现**。Pterodactyl/Nodaroo 这类是新内核 → v2；老 OpenVZ/LXC 可能还是 v1。

| | v2 路径 | v1 路径 |
|---|---|---|
| 内存上限 | `/sys/fs/cgroup/memory.max` | `/sys/fs/cgroup/memory/memory.limit_in_bytes` |
| 内存用量 | `/sys/fs/cgroup/memory.current` | `/sys/fs/cgroup/memory/memory.usage_in_bytes` |
| swap | `/sys/fs/cgroup/memory.swap.max` `.current` | `/sys/fs/cgroup/memory/memory.memsw.*` |
| CPU 配额 | `/sys/fs/cgroup/cpu.max`（`"200000 100000"`） | `/sys/fs/cgroup/cpu/cpu.cfs_quota_us` + `cpu.cfs_period_us` |
| CPU 用量 | `/sys/fs/cgroup/cpu.stat` → `usage_usec` | `/sys/fs/cgroup/cpu/cpuacct.usage`（**纳秒**） |

v1 的 `memory.limit_in_bytes` 在"不限"时是一个巨大哨兵值（约 9.2e18）。判定：`> 1 PiB` 视为不限。

## 已验证的容器实测值（Nodaroo / Pterodactyl, 2026-12）

面板显示 6 GiB / 2 核，探针修正后：

```
virt=cgroup2  cpu_cores=2  mem_total=6451 MiB
cpu=5.64%  mem=238 MiB/6451 MiB  swap=0/6144 MiB  uptime=77s
```

修正前（读 `/proc`）同一台机器报的是：

```
mem_used=52209 MiB / limit 6451 MiB     ← 自相矛盾
uptime=1810562s (21 天)                  ← 宿主机的
cpu=50.53%                               ← 16 核宿主机的
```

## 探针模块的工程约束

`scripts/rprobe-probe.js` 里有几条硬约束，改写时别丢：

1. **永不抛异常**。`start()` 立刻返回，`tick()` 内部全包 try/catch。监控不能把业务搞挂。
2. **`timer.unref()`**。否则探针会吊住 Node 进程，容器就不会退出了。
3. **失败要留痕**。每 5 次失败升级成 warn，并写 `probe.log`（最多 200 行）。静默的探针和死掉的机器在面板上没法区分。
4. **hello 定期重发**（默认 5 分钟）。容器重启后元数据会变（新 hostname、新配额），只发一次会永远停在第一次的值。
5. **换行/编码**：文件用 LF + UTF-8；Windows 上用 CRLF 部署到 Linux 会让 Node 仍能跑，但 `#!/usr/bin/env` 脚本会报 `bad interpreter`。

## 部署到面板型容器的注意事项

这类容器（Pterodactyl `MAIN_FILE` + 一个主进程）通常：

- **不能设环境变量** → 配置写成代码里的常量
- **重启会重置容器层** → 模块文件要跟应用一起上传，不要放 `/tmp`
- **只有一个入口文件** → 探针要么 `require` 进来，要么直接内联进主文件（内联时注意别和已有的 `probe()` 之类函数重名，本项目就因为 `const probe` 与已有的 `function probe` 撞名而启动失败）
- **没有持久日志** → 写文件到应用可写目录（如 `/home/container/probe.log`），面板文件管理器能直接看

## 离线自测（不需要真容器）

`collect-linux.py` 支持指向一个假的根目录：

```bash
python3 collect-linux.py --id demo --root /path/to/captured-root
```

构造一棵假的树就能验证口径：塞一个 `MemTotal` 很大的 `/proc/meminfo`、一个 21 天的 `/proc/uptime`，再加一个 6 GiB 的 cgroup 配额。正确实现对前者**视而不见**，只报 cgroup 的数字。本技能就是这样做自检的（示例见 `SKILL.md` 的验证章节）。
