# rprobe HTTP 契约（实测版）

本文所有行为都在 2026-12 对运行中的 `rprobe-server`（`/opt/rprobe/rprobe-server`）逐条验证过，不是从文档推断的。凡是"实测"标注的条目，重新验证时请注意版本差异。

## 端点总览

| 方法 | 路径 | 鉴权 | 用途 |
|---|---|---|---|
| POST | `/api/report` | agent token + `X-Agent-Id` | 上报 hello / report，**唯一需要的写入端点** |
| GET | `/api/overview` | **admin** token | 全部主机的最新 hello + report + online |
| GET | `/api/events` | admin token | 事件流 |
| GET | `/api/groups` | admin token | 分组列表 |
| GET | `/ws/agent` | agent token + `X-Agent-Id` | WebSocket 通道（Go agent 优先用，失败退回 HTTP） |
| GET | `/` | 无 | 内置 HTML 面板 |

`GET /api/hosts/<id>` **不存在**（实测 404）。要看单机就从 `/api/overview` 里筛。

## 鉴权

```
Authorization: Bearer <64-hex>
X-Agent-Id: <agent id>
```

两个头**必须同时存在**，且 `X-Agent-Id` 必须等于 token 在 `agents.tokens` 里的键名。

实测：
- 缺 `Authorization` → **401**
- token 不存在 → **401**
- token 存在但 `X-Agent-Id` 用了别的名字 → **401**（即使 token 有效）
- 用 agent token 读 `/api/overview` → **401**（agent token 与 admin token 是两套凭据）
- 读 `/api/overview` 不带任何 token → **401**（`curl -o /dev/null -w '%{http_code}'` 探活时应期望 401）

响应头带 `Cache-Control: no-store`、`x-frame-options: DENY` 等安全头；服务本身无 CORS。

## hello（首次／每次启动）

```json
{"type":"hello","hello":{
  "agent_id":"nodaroo-node",
  "agent_version":"0.1.0",
  "cgroup_cpu_limit_cores":2.0,
  "cgroup_memory_limit_bytes":6764572672,
  "cpu_cores":2,
  "cpu_model":"Intel(R) Core(TM) i9-9900K CPU @ 3.60GHz",
  "group":null,
  "hostname":"dee57371-0111-4836-aec6-c2952b5e0040",
  "kernel":"6.8.0-146-generic",
  "memory_total_bytes":6764572672,
  "os":"linux",
  "protocol_version":1,
  "virtualization":"cgroup2"
}}
```

| 字段 | 类型 | 说明 | 取值建议 |
|---|---|---|---|
| `agent_id` | string | 唯一标识 | 与 token 同名 |
| `agent_version` | string | 自由文本 | `0.1.0` 即可 |
| `cgroup_cpu_limit_cores` | float | 容器 CPU 配额（核） | `cpu.max` 的 `quota/period`；无限制填 0 |
| `cgroup_memory_limit_bytes` | int | cgroup 内存上限 | `memory.max`；`max` 时填 0 |
| `cpu_cores` | int | 呈现给面板的核数 | 有配额取配额四舍五入，否则 `os.cpu_count()` |
| `cpu_model` | string | `/proc/cpuinfo` 的 model name | 读不到填空串 |
| `group` | string\|null | 分组标签 | 可空 |
| `hostname` | string | 主机名 | `os.hostname()` |
| `kernel` | string | 内核版本 | `os.release()` |
| `memory_total_bytes` | int | 面板显示的总内存 | **容器场景用 cgroup 上限**，不是 `MemTotal` |
| `os` | string | 固定 `"linux"` | 探针按 Linux 实现 |
| `protocol_version` | int | 固定 `1` | — |
| `virtualization` | string | 虚拟化类型 | 见下 |

`virtualization` 面板认识的取值：`cgroup2`、`none`、`openvz`、`openvz7`、`container_or_vm`。判定顺序（与 Go agent 一致）：有 `/proc/user_beancounters` → `openvz7`；有 `/proc/vz` → `openvz`；有 `/sys/fs/cgroup/cgroup.controllers` → `cgroup2`；否则 `none`。

**hello 按 `agent_id` 覆盖。** 实测：对已在线 agent 的 id 再发一次 hello，主机名/cpu_cores/memory_total 会被新值替换，且该 agent 只在**启动时**发 hello，所以错误会一直留着，直到它重启。这就是 `rprobe.py smoke` 需要 `--no-hello` 的原因。

## report（每个间隔）

```json
{"type":"report","report":{
  "collected_at":1796146562,
  "cpu_percent":5.64,
  "disk_total_bytes":972101357568,
  "disk_used_bytes":751984422912,
  "load1":7.15,"load5":7.10,"load15":7.19,
  "memory_limit_bytes":6764572672,
  "memory_used_bytes":238,
  "process_count":5,
  "rx_bytes_per_sec":1460,
  "rx_bytes_total":492031599,
  "swap_total_bytes":6442450944,
  "swap_used_bytes":0,
  "tcp_connections":52,
  "udp_connections":1,
  "tx_bytes_per_sec":1447,
  "tx_bytes_total":430282976,
  "uptime_secs":77
}}
```

全部 19 个字段**都是必填**。少任何一个 → **422**，body 直接点名，例如：

```
Failed to deserialize the JSON body into the target type: missing field `swap_used_bytes`
```

| 字段 | 单位 | 说明 |
|---|---|---|
| `collected_at` | 秒（Unix） | **必须是当前时间**。实测时间戳过期 → **400**（空 body） |
| `cpu_percent` | % | 0–100（按核数归一，不是 0–400） |
| `disk_total_bytes` / `disk_used_bytes` | 字节 | `statvfs('/')` |
| `load1/5/15` | — | `/proc/loadavg`（容器内是**宿主机**口径，见 `containers.md`） |
| `memory_limit_bytes` / `memory_used_bytes` | 字节 | 容器用 cgroup；宿主机用 `MemTotal`/`MemTotal-MemAvailable` |
| `process_count` | 个 | `/proc` 下的数字目录数 |
| `rx_bytes_per_sec` / `tx_bytes_per_sec` | 字节/秒 | 两次采样差值 ÷ 间隔 |
| `rx_bytes_total` / `tx_bytes_total` | 字节 | 累计，排除 `lo` |
| `swap_total_bytes` / `swap_used_bytes` | 字节 | v2 用 `memory.swap.max/current`；`max` 表示不限，填 0 或宿主机 swap |
| `tcp_connections` / `udp_connections` | 个 | `/proc/net/tcp{,6}` / `udp{,6}` 行数 |
| `uptime_secs` | 秒 | 容器场景用 PID 1 starttime，不是 `/proc/uptime` |

可选字段 `openvz_beancounters`（map）：OpenVZ 容器才有，非必需。

## 成功响应

实测 `POST /api/report` 成功返回 **`202 Accepted`，body 为空**。
所以判成功用 `200 <= code < 300`，不要因为 body 为空就当失败（也别指望拿到 JSON）。

## 服务端读取接口

`GET /api/overview`（admin token）返回：

```json
{"hosts":[
  {"hello":{...}, "report":{...}, "online":true},
  ...
]}
```

- `online` 由服务端按 `OFFLINE_AFTER_SECS`（默认 30）判定，不要自己用 `collected_at` 猜
- `report` 可能为 `{}`（只发过 hello 的 agent）——算 `age` 时要防 0
- 顺序不保证，按 `hello.agent_id` 自己排

`GET /api/groups` 返回 `[{"id","name","parent_id","sort","color"}]`。

## token 文件

`/etc/rprobe/agents.tokens`，权限 600，一行一个：

```
u2-vps=<64 hex>
nodaroo-node=<64 hex>
```

- 键名即 `agent_id`，值 64 位 hex
- **只在服务端启动时读取**（实测：追加后不重启 → 401；重启后 → 202）
- 删掉一行只会让那台 agent 变 `offline`，历史行仍留在 DB 里（`/var/lib/rprobe/rprobe.sqlite`）

## 与 Go agent 的关系

Go agent（`/opt/rprobe/rprobe-agent`）先试 `GET /ws/agent`（WebSocket），失败才退回 `POST /api/report`。抓包确认过它两种都会走，且退回时打日志：

```
rprobe-agent: websocket unavailable; trying HTTP fallback
```

本技能的容器模块只实现 HTTP 这条，因为容器里通常没有 WS 客户端依赖，而服务端两种都接受。

CLI：

```
Usage: rprobe-agent --server <https://host> --id <agent-id> --token-file <0600-file> \
       [--group <name>] [--interval <1-60 seconds>]
```

## 复现验证（不带任何项目代码）

```bash
# 期望 401（证明可达且需要鉴权）
curl -s -o /dev/null -w '%{http_code}\n' https://rprobe.<domain>/api/overview

# 用本技能脚本做一次完整往返
python rprobe.py smoke --id <AGENT_ID> --token <TOKEN>
python rprobe.py verify --id <AGENT_ID> --admin-token-file ~/.rprobe-admin
```
