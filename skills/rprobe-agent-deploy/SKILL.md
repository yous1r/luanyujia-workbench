---
name: rprobe-agent-deploy
description: >
  Deploy rprobe agent probes onto Linux VPS hosts and inside Docker/Pterodactyl
  containers, and register them with a self-hosted rprobe-server. Use this skill
  whenever a machine or container needs to show up in an rprobe dashboard, when a
  host shows "offline", when an agent token must be issued or rotated, when a probe
  reports the WRONG numbers (huge memory, 21-day uptime, odd disk for a small
  container), or when writing/debugging code that POSTs CPU/memory/swap/net metrics
  to rprobe. Also use it when the user says 接入探针, 加监控, 上报资源, rprobe, probe.log,
  探针不上报, 容器指标不对 — even if they never name the protocol. The skill carries the
  exact HTTP contract (endpoints, headers, required fields, error codes) and the
  container-vs-host /proc traps discovered by trial and error, so no one has to
  rediscover them.
---

# rprobe 探针接入（VPS + Docker 容器）

把一台机器或一个容器接入自建 rprobe 监控。核心只有一句话：**agent 定时把资源快照 POST 到服务端 `/api/report`，token 决定它是谁。**

```
  VPS 主机                       Docker/Pterodactyl 容器
  ┌───────────────┐              ┌──────────────────────────┐
  │ rprobe-agent  │              │ 你的应用内嵌探针          │
  │ (Go, systemd) │              │ (Node/Python 模块)        │
  └──────┬────────┘              └───────────┬──────────────┘
         │ HTTPS POST /api/report            │
         └──────────────┬────────────────────┘
                        ▼
              rprobe-server (监听 127.0.0.1:8080)
                   ↑ 由 cloudflared 隧道暴露成 https://rprobe.<domain>
                        │
              agents.tokens（启动时读，改了必须重启）
```

两条部署路线的选择标准：**能不能常驻一个进程**。能（有 root、有 systemd）就用 Go agent；不能（面板型容器、只有一个主进程、没有 root）就在应用里嵌一个上报模块。两条路走同一个 HTTP 协议。

## 适用场景

- 新买/新开一台 VPS，要出现在 rprobe 面板里
- 给 Pterodactyl/Nodaroo 这类面板容器加资源上报（无 root、无 systemd，只有一个 Node 主进程）
- 面板上某台机器 `offline`，或数据看着不对（内存几万 MB、uptime 好几天、磁盘几百 GB）
- 签发新 token、轮换泄露的 token
- 在别的语言里重写探针（协议表 + 采集口径都在 `references/protocol.md`）

**不适用于**：从零部署 rprobe-server 本身（前置条件里假定它已经在跑）；非 Linux 目标（探针读 `/proc` 与 cgroup，`enabled` 会为 false）。

## 前置条件

| 项 | 要求 | 如何确认 |
|---|---|---|
| 服务端 | rprobe-server 已部署并 `active`，数据库可写 | `ssh <server> 'systemctl is-active rprobe-server'` |
| 公网入口 | agent 能访问 `https://rprobe.<domain>`（服务端只听 127.0.0.1，必须有隧道/反代） | `curl -o /dev/null -w '%{http_code}\n' https://rprobe.<domain>/api/overview` → **401** 是正常的（未带 token） |
| admin token | 读取验证需要：服务端 `/etc/rprobe/admin.token` | `ssh <server> 'sudo cat /etc/rprobe/admin.token'` |
| 服务端 ssh | 本机能免密 ssh + 免密 sudo 到服务端 | `ssh <server> 'sudo -n true'` |
| 目标主机 root | 走 VPS 路线需要 root；容器路线不需要 | — |
| 本机工具 | `bash`、`python3`(3.8+)、`node`(16+，仅容器路线) | — |

服务端如果只监听回环，**agent 必须用隧道域名**而不是 `http://127.0.0.1:8080`（那是同机 agent 才能用的地​址）。

## 参数

| 参数 | 说明 | 从哪来 |
|---|---|---|
| `AGENT_ID` | 面板上的唯一标识，`[A-Za-z0-9._-]`。**必须与 token 同名**，否则 401 | 自己定，如 `u3-vps`、`nodaroo-node` |
| `TOKEN` | 64 位 hex，绑定 `AGENT_ID` | `issue-token.sh --print-token` |
| `SERVER_URL` | `https://rprobe.<domain>`，不带 `/api` | 隧道域名 |
| `ADMIN_TOKEN` | 仅用于验证/查看 | 服务端 `/etc/rprobe/admin.token` |
| `INTERVAL` | 上报间隔 1–60 秒，默认 5 | 与 `RPROBE_REPORT_INTERVAL_SECS`、`OFFLINE_AFTER_SECS`(默认 30) 匹配 |
| `GROUP` | 可选分组标签 | 面板分组名，如 `ascs` |

## 完整操作顺序

### 步骤 0 —— 判断目标类型

| 目标 | 特征 | 走 |
|---|---|---|
| VPS / 有 root 的云主机 | 能 `systemctl`，能装二进制 | **路线 A**：Go agent + systemd |
| Docker / Pterodactyl 容器 | 只有一个主进程（如 `node index.js`），无 root，重启即重置 | **路线 B**：应用内嵌模块 |

两条路线都从步骤 1 开始，步骤 1–2 完全相同。

### 步骤 1 —— 签发 token（在服务端）

```bash
cd skills/rprobe-agent-deploy/scripts
./issue-token.sh <AGENT_ID> --print-token            # 新 agent
./issue-token.sh <AGENT_ID> --print-token --rotate   # 已有 agent，换 token
./issue-token.sh <AGENT_ID> --dry-run                # 只看会改什么
```

脚本做的事：`/etc/rprobe/agents.tokens` 追加 `name=<64hex>`（先备份为 `.bak-<ts>`）→ **重启 `rprobe-server`** → 等 `active`。

> **必须重启。** 实测：直接追加后上报返回 401，重启后才 200/202。服务端只在启动时读这个文件。
>
> 重启会让**其他所有 agent** 短暂离线，2 个间隔（≈10s）内自动恢复。恢复不了的那台，是它自己的 agent 挂了，见排错表。

### 步骤 2 —— 先验证 token，再碰目标机器

```bash
python rprobe.py smoke --id <AGENT_ID> --token <TOKEN>
```

期望：`hello -> 202 OK`、`report -> 202 OK`，退出码 0。

这一步把"token 错""服务端没重启""字段缺""时钟偏"在**部署之前**区分开（错误码含义见排错表）。不要在没跑通这一步时去装 agent，否则你会同时面对两个未知数。

> ⚠️ **副作用**：token 与 id 强绑定，所以 smoke 必然写这个 id 的 `hello`。如果这个 id 是**已经在线**的 agent，它的主机名/cpu_cores/memory_total 会被 smoke 的占位值覆盖，直到该 agent 重启（agent 只在启动时发 hello）。
> 对已有 agent 复测请加 `--no-hello`：只发 report，不动元数据。
> 已经覆盖了怎么办：重启那个 agent（VPS：`systemctl restart rprobe-agent`；容器：重启应用进程）。
>
> 另外，smoke 的 report 也会成为该 id 的"最新报文"，面板上会短暂显示测试值（128 MiB 内存、600s uptime…），
> 下一个真实上报（约一个间隔）就恢复。`--no-hello` 只保护元数据，不保护这一条。所以拿已有 id 做冒烟后，
> 等 6 秒再 `verify`，否则会看到自己刚发的假数据。

### 步骤 3A —— VPS：安装 Go agent

把二进制从服务端拷到目标机，然后**在目标机上**执行：

```bash
# 1) 取二进制（agent 与 server 同一个发布产物）
scp <server>:/opt/rprobe/rprobe-agent /tmp/rprobe-agent

# 2) 安装（在目标机上，root）
sudo ./install-agent.sh \
  --id <AGENT_ID> \
  --server https://rprobe.<domain> \
  --token <TOKEN> \
  --interval 5

# 想先看会写什么：
sudo ./install-agent.sh --id <AGENT_ID> --server ... --token ... --dry-run

# 二进制不在本机时可直接从服务端拉：
sudo ./install-agent.sh --id <AGENT_ID> --server ... --token ... \
  --binary-from <server>:/opt/rprobe/rprobe-agent
```

脚本做的事：建系统用户 `rprobe-agent`（nologin）→ `/etc/rprobe-agent/agent.token`(0600, root:rprobe-agent) → 写加固过的 unit → `daemon-reload && enable --now` → 打印前几行日志。

加固不是装饰：agent 只需要读 `/proc`+cgroup 和发一个出站 HTTPS，所以给了 `ProtectSystem=strict`、`PrivateDevices`、`MemoryMax=64M`、`CPUQuota=10%`。监控工具不该成为小 VPS 挂掉的原因。

### 步骤 3B —— 容器：嵌入上报模块

把 `scripts/rprobe-probe.js` 放进容器项目（例如 `/home/container/rprobe-probe.js`），在主进程里启动：

```js
const { createProbe } = require('./rprobe-probe');

const probe = createProbe({
  url: 'https://rprobe.<domain>',
  id: '<AGENT_ID>',
  token: '<TOKEN>',
  intervalSec: 5,
  logFile: '/home/container/probe.log',   // 失败原因写这里，面板文件管理器能看
});
probe.start();          // 立刻返回，永不抛异常
// 进程退出时：
probe.stop();
```

面板型容器通常不能设环境变量，所以把 `url/id/token` 写成常量（和项目里 `DEPLOY` 那套一致）。判断是否生效：

- `probe.enabled === true`（非 Linux 或参数缺失时是 false）
- `probe.status()` 里 `ok` 在涨、`lastError` 为空
- `tail /home/container/probe.log` 无 `report failed`

模块内建了最容易踩的坑：cgroup 优先、容器 uptime、`swap_*` 必填字段、失败不抛。**不要**为了省事改成读 `/proc/meminfo`——那会报宿主机的数字（详见 `references/containers.md`）。

没有 Node 就用 `scripts/collect-linux.py` 当参考实现（Python/Go 都照抄它的 cgroup 取值顺序），也可以直接拿它做一次性上报。

### 步骤 4 —— 验证（三档，逐档确认）

```bash
# ① 服务端认得这个 agent 吗（元数据 + 是否在线 + 字段体检）
python rprobe.py verify --id <AGENT_ID> --admin-token-file ~/.rprobe-admin
```

退出码 0 且全部 `[ok]` 才算完成。它会额外校验"数值像不像这个容器"：

- `memory within limit` —— 用了超过 cgroup 上限 → 探针读的是宿主机
- `uptime plausible` —— 大于 60 天 → 读的是宿主机 `/proc/uptime`
- `report fresh` —— `age` 超过 30s → agent 没在跑

```bash
# ② 连续上报（等两个间隔，age 应一直是 0~2s）
sleep 12; python rprobe.py verify --id <AGENT_ID> --admin-token-file ~/.rprobe-admin
```

```bash
# ③ VPS 路线额外看一眼 unit
ssh <target> 'systemctl status rprobe-agent --no-pager | head -5'
```

### 步骤 5 —— 收尾

- 记录 `AGENT_ID` 与 token 存放位置（容器里是常量，VPS 上是 `/etc/rprobe-agent/agent.token`）
- token **不要**写进 git 或聊天记录；容器常量随部署文件走，注意仓库可见性
- 更新项目的 agent 清单（见下方"交接最小上下文"）

## 脚本清单

| 脚本 | 在哪跑 | 作用 | 典型用法 |
|---|---|---|---|
| `issue-token.sh` | 工作站（ssh 到服务端） | 签发/轮换 token，备份 + 重启服务 | `./issue-token.sh web-1 --print-token` |
| `rprobe.py smoke` | 工作站 | 部署前验证 token 与报文结构 | `python rprobe.py smoke --id web-1 --token $T` |
| `rprobe.py verify` | 工作站 | 查 `/api/overview` + 字段体检 | `python rprobe.py verify --id web-1 --admin-token-file ~/.rprobe-admin` |
| `install-agent.sh` | 目标 VPS（root） | 装 Go agent + 加固 systemd | `sudo ./install-agent.sh --id web-1 --server ... --token ...` |
| `rprobe-probe.js` | 容器内应用 | 内嵌上报模块 | `createProbe({...}).start()` |
| `collect-linux.py` | 任意 Linux | 参考实现 / 一次性上报 / dry-run | `python3 collect-linux.py --id web-1` |
| `selftest.sh` | 任意 | 一条命令确认这套脚本没坏（离线；`--live` 加真机校验） | `./selftest.sh --live --id web-1 --token-file ~/.rprobe-web1 --admin-token-file ~/.rprobe-admin` |

`collect-linux.py --root <dir>` 可以指向一个抓下来的 `/proc`+cgroup 目录做离线调试，这也是验证采集口径的推荐方式（不需要真有容器）。

## 排错

| 症状 | 原因 | 动作 |
|---|---|---|
| `401` | token 错 / id 不匹配 / **服务端没重启** | 先 `issue-token.sh --rotate`，再 `smoke` |
| `400`（空 body） | `collected_at` 与服务端时钟差太大 | 用 `time.time()` 现取；检查目标机时钟 |
| `422` + `missing field \`x\`` | 报文缺字段 | 对照 `references/protocol.md` 补齐（`swap_total_bytes`/`swap_used_bytes` 最常漏） |
| `/api/overview` 401 | 用了 agent token | 这里要 **admin** token |
| 面板存活但数字离谱（内存几十 GB / uptime 21 天 / 磁盘几百 GB） | 容器内读了宿主机 `/proc` | 改成 cgroup 优先；`verify` 会标出是哪一项 |
| `offline`，`age` 一直涨 | agent 进程没跑 | VPS：`systemctl status rprobe-agent`；容器：看 `probe.log`、`probe.status()` |
| 重启服务端后某些机器掉线 | 它们自己就挂了 | 到那台机器上 `systemctl is-active rprobe-agent`；主机都 ssh 不通说明主机没了 |
| 删了 token 但面板还有这台机器 | 删除 token 只是让它离线 | 历史行保留；需要清理由服务端 DB 处理（不在本技能范围） |
| 容器里 `probe.enabled === false` | 非 Linux / 参数缺失 | `probe.status()` + 检查 `url/id/token` 三者都有 |

## 维护

```bash
# 轮换 token（服务端 + agent 两边都要换）
./issue-token.sh web-1 --print-token --rotate
#   → VPS：重新跑 install-agent.sh（会覆盖 agent.token 并重启）
#   → 容器：改常量后重启应用

# 暂停上报
ssh web-1 'sudo systemctl disable --now rprobe-agent'
#   容器：注释掉 probe.start()

# 升级 agent 二进制
scp <server>:/opt/rprobe/rprobe-agent /tmp/rprobe-agent && \
ssh web-1 'sudo install -m 750 /tmp/rprobe-agent /opt/rprobe/rprobe-agent && sudo systemctl restart rprobe-agent'
```

## 交接最小上下文

接手的人/AI 只需要知道这些就能继续维护：

- **服务端**：`u2-vps`（ssh alias），服务 `/opt/rprobe/rprobe-server`，只监听 `127.0.0.1:8080`，由 cloudflared 暴露为 `https://rprobe.721721.xyz`
- **服务端凭据/状态**：`/etc/rprobe/agents.tokens`（`name=<64hex>` 每行一个，**启动时读**）、`/etc/rprobe/admin.token`、DB `/var/lib/rprobe/rprobe.sqlite`
- **服务端常量**：`OFFLINE_AFTER_SECS=30`、`REPORT_INTERVAL_SECS=5`
- **协议**：先 `POST /api/report {"type":"hello",...}`，之后每间隔 `{"type":"report",...}`；头 `Authorization: Bearer` + `X-Agent-Id` 必须同时带且 id 与 token 同名
- **已在线的 agent**：`u2-vps`、`u3-vps`、`ascs-vps-3`、`nodaroo-node`（Docker 容器，Node 内嵌探针，日志 `/home/container/probe.log`）
- **已下线**：`ascs-vps`、`ascs-vps-2`（主机本身 ssh 不通，不是探针问题）、`skilltest`（历史测试行）
- **项目耦合点**：`D:/Packages/luanyujia-workbench/index_now.js` 的 `DEPLOY` 块里的 `PROBE_SERVER`/`PROBE_ID`/`PROBE_TOKEN`/`PROBE_INTERVAL`，关闭方法是把这四项清空
- **不要做的事**：不要把 `/proc/meminfo` 的数字当容器内存；不要在没重启服务端的情况下断言 token 无效；不要用 agent token 读 `/api/overview`

## 参考文件

- `references/protocol.md` —— HTTP 契约全文：端点、头、`hello`/`report` 全字段表、错误码、实测行为（重启/热加载/id 绑定/hello 覆盖）
- `references/containers.md` —— 容器内 `/proc` 与 cgroup 的差异、逐字段取值口径、为什么 load 只能是宿主机口径
