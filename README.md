# NetTool Azure Function 接收端

把 NetTool 产生的 TCP/UDP 测试数据送到 **Azure Function App**，在云端解析 20 字节
`NTK1` 测试头，实时聚合包数、字节、丢包、乱序、重复、延迟与抖动，并提供查询接口。

> 本目录既可以放在工具仓库的 `azure-receiver/` 下，也可以作为**独立仓库**（例如
> <https://github.com/gtsdrt/az_receiver>）的根目录。下文命令按工具仓库根目录书写；
> 若在独立仓库根目录执行，去掉路径里的 `azure-receiver/` 前缀即可。
>
> **要直接上手使用，请看 [USAGE.md](USAGE.md)**（部署、取密钥、中继、发送、查询、排错）。

```
┌──────────────┐   UDP/TCP    ┌────────────────────┐   HTTPS POST    ┌──────────────────────┐
│  NetTool     │ ───────────► │ nettool_azure_relay │ ──────────────► │ Azure Function App   │
│ GUI / CLI    │  裸报文       │ （中继，批量+重试）  │  二进制 NTK1 批次 │ POST /api/ingest     │
└──────────────┘              └────────────────────┘                 │ 内存聚合 + 查询接口    │
                                                                     └──────────────────────┘
```

## 直连模式（Container Apps，推荐）

不经过中继，NetTool 直接连一个 Container Apps 暴露的 TCP 端口；同一容器提供 Web 仪表盘：

```text
NetTool(macOS) --TCP--> Container Apps :9000 ── 同源 Web（无需密钥）
```

```bash
az login
RG=azreceiver LOCATION=westeurope bash scripts/deploy-containerapp.sh
# 完成后：Web https://<FQDN>，NetTool 目标 <FQDN>:9000
```

- NetTool **无需改动**，继续支持任意地址/端口、UDP/TCP、限速、分段、负载类型；
- Container Apps 入口**只支持 TCP，不支持 UDP**（UDP 用 VM）；
- 公网附加 TCP 端口要求 **VNet 注入环境**；脚本会自动建 VNet/子网并创建
  `nettool-env-vnet`；出网受限时用 `ENABLE_NAT=1` 重跑；
- 固定 1 副本，统计在内存中；附加 TCP 端口公网可访问。

逐步说明见 [USAGE.md](USAGE.md) 第 0 节。Function App + Static Web App 方案仍保留在
本仓库（`function_app.py`），但不再推荐。

## 为什么需要中继（Function App 模式）

Azure Functions **只提供 HTTP 触发器**，不能监听任意 UDP/TCP 端口；而 NetTool 发送的是
裸 TCP/UDP 报文，直接把测试流量打到函数应用的 443 端口会被 HTTP 栈拒绝（400 / 断连）。

因此接收端由两部分组成：

1. **`relay/nettool_azure_relay.py`**：像 NetTool 接收页 / `Tests/peer_receiver.py`
   一样监听端口，把记录攒成批次，用 `application/octet-stream` 上传到函数；
2. **`function_app.py`**：函数应用本身，解析批次并聚合统计。

中继只需要 Python 3 标准库，和 App 跑在同一台机器或任意能访问 Azure 的机器上。
它主动出站连接 443，所以不需要公网 IP / 端口映射，NAT 后面也能用。

**吞吐边界**：中继是单线程「收包 → 攒批 → 同步 POST」，实际能转发多少取决于上行带宽、
函数处理能力和请求数限制。它适合**功能验证与低到中等速率**（比如几十 MB/s 以内的
长稳测试、跨公网/跨地域连通性验证）；要压满 500 MB/s 或精确测量 UDP 丢包，请在本机用
NetTool 内置接收端（`Tests/peer_receiver.py` 同理）。UDP 测试若中继处理不过来，
内核接收缓冲溢出会表现为"丢包"，这不代表链路真的在丢包——先看中继终端的
「本地 vs 服务端」包数是否一致。

**已验证环境**：Flex Consumption + Python 3.14 上完成了部署、单实例统计与真实
NetTool 端到端（300 包 / 420000 字节 / 丢包 0）。该环境存在每请求约 5 秒的首字节
延迟（函数本身仅执行数毫秒），会限制中继吞吐，见「故障排查」。

## 目录结构

```
azure-receiver/
  function_app.py                      Azure Functions v2 入口（HTTP 路由）
  host.json                            函数宿主配置
  requirements.txt                     azure-functions
  local.settings.json.example          本地开发配置示例（复制为 local.settings.json）
  .github/workflows/ci.yml              push / PR 时运行测试
  scripts/publish.sh                    发布到 Flex/经典计划（ARM token + /api/publish）
  scripts/relay.sh                      任意端口/协议的测试入口（自动处理 sudo 提示）
  web/                                  仪表盘（由直连容器同源提供）
  USAGE.md                              使用说明（部署 / 中继 / 发送 / 查询 / 排错）
  nettool_ingest/
    protocol.py                        NTK1 批次解析（二进制 / JSON）
    stats.py                           session 聚合与资源上限
    api.py                             与框架无关的 HTTP 处理层
  relay/
    nettool_azure_relay.py             UDP/TCP → HTTPS 中继
  tests/                               单元 + 端到端测试（46 个）
  deploy.sh                            一键创建资源并部署
```

## 快速开始

> 完整操作步骤（含参数速查与排错）见 [USAGE.md](USAGE.md)。下面是最短路径。

### 1. 部署

已有函数应用（Flex Consumption / 经典计划）：

```bash
bash azure-receiver/scripts/publish.sh --app <APP> --rg <RG>
```

从零创建（经典消费计划，默认 Python 3.11，可用 `PYTHON_VERSION=3.14` 覆盖）：

```bash
APP=my-nettool-recv RG=my-rg LOCATION=eastasia bash azure-receiver/deploy.sh
```

Flex 应用的域名通常不是 `<APP>.azurewebsites.net`，用命令取准确值：

```bash
HOST=$(az functionapp show -g <RG> -n <APP> --query defaultHostName -o tsv)
echo "https://$HOST"
```

取函数密钥：

```bash
KEY=$(az functionapp keys list -g <RG> -n <APP> --query functionKeys.default -o tsv)
```

旧版 CLI 报 API 版本错误时，用 `az rest` 调用 `host/default/listkeys`（见
[USAGE.md](USAGE.md) 第 4 节）。

### 2. 启动中继并发送

```bash
# 终端 A：中继监听 UDP 9000
export NETTOOL_FUNCTION_ENDPOINT="https://<HOST>/api/ingest"
export NETTOOL_FUNCTION_KEY="$KEY"
python3 azure-receiver/relay/nettool_azure_relay.py \
  --proto udp --port 9000 --session demo-1

# 终端 B：NetTool 发送（GUI 发送页填 127.0.0.1:9000 也一样）
build/nettool --send --host 127.0.0.1 --port 9000 \
  --size 1400 --count 10000 --rate 2000
```

两端「附加测试头」设置要一致：发送端默认带测试头；若用了 `--no-header`，
中继也要加 `--no-header`（此时服务端只能统计包数/字节）。

中继终端会实时打印 **本地** 与 **服务端** 两份统计：

```
[   1.2s] 本地 500 包  700.00 KB  421 包/s  4.7 Mbps  | 服务端 丢失 0 (0.00%)  乱序 0  重复 0
          延迟 2.079/71.950/230.313 ms  抖动 0.304 ms
```

### 3. 查询结果

```bash
curl -s "https://<HOST>/api/stats?session=demo-1&code=$KEY"
curl -s "https://<HOST>/api/stats?code=$KEY"   # 所有会话
curl -s "https://<HOST>/api/health"            # 匿名探活
```

## 部署（Flex Consumption / 经典计划）

### 已有函数应用：发布脚本（推荐）

```bash
bash azure-receiver/scripts/publish.sh --app <APP> --rg <RG>
```

脚本会先确保包内文件可读（`chmod a+rX`），再用 `az` 的 ARM token 调用 SCM 的
`/api/publish`（与 `func azure functionapp publish` 等价），等待远程构建完成并做健康检查。
多订阅时加 `--subscription <SUB>`。打包清单固定为 `function_app.py`、`host.json`、
`requirements.txt`、`nettool_ingest/`，新增顶层代码目录时需同步修改脚本。

> **Flex Consumption 注意**：SCM 基本认证默认关闭，publish profile / Kudu zipdeploy
> 会返回 `401`；门户「部署中心」生成的 publish-profile 工作流在 Flex 上同样失败。
> 请使用本脚本、Core Tools，或基于 OIDC 的 GitHub Actions。

### Core Tools 方式

```bash
brew tap azure/functions && brew install azure-functions-core-tools@4
func azure functionapp publish <APP>
```

### GitHub Actions（OIDC）

仓库的 `.github/workflows/ci.yml` 只做测试。Flex 的自动部署必须用 **OIDC 联合凭据**
（不要用 publish profile）：

1. 创建 Entra 应用/服务主体，并为该仓库添加 federated credential
   （subject `repo:<owner>/<repo>:ref:refs/heads/main`，issuer GitHub）；
2. 授予函数应用所在资源组的 `Website Contributor`；
3. 配置仓库变量：`AZURE_CLIENT_ID`、`AZURE_TENANT_ID`、`AZURE_SUBSCRIPTION_ID`、
   `AZURE_RESOURCE_GROUP`、`AZURE_FUNCTIONAPP_NAME`；
4. 工作流设置 `permissions: id-token: write`，先 `azure/login@v2`，再执行
   `bash scripts/publish.sh --app "$AZURE_FUNCTIONAPP_NAME" --rg "$AZURE_RESOURCE_GROUP"`。

> 当前仓库未配置 OIDC，因此 CI 不会自动部署；门户生成的 `main_azreceiver.yml`
> （publish-profile 方式）已移除，避免每次 push 都失败。

> 运行时版本：`requirements.txt` 会按 Python 版本自动选择 `azure-functions` 1.x/2.x
>（3.13+ 用 2.x）；CI 的 `PYTHON_VERSION` 应与函数应用运行时一致（本例 3.14）。

## HTTP 接口

除 `/api/health` 为匿名外，其余都要求函数密钥：`x-functions-key: <key>` 头或
`?code=<key>` 查询参数（与 Azure Functions 标准行为一致）。

### `POST /api/ingest`

| 请求头 | 必填 | 说明 |
| --- | --- | --- |
| `x-nettool-session` | 是 | 会话名，1–128 字符，`[A-Za-z0-9._:-]`，字母/数字开头 |
| `x-nettool-proto` | 否 | `udp` / `tcp`，仅用于展示 |
| `x-nettool-batch` | 否 | 批次号（整数），用于**幂等重试**：同号批次不会重复计数 |
| `x-nettool-peer` | 否 | 来源地址，仅用于展示（每会话最多保留 8 个） |
| `x-nettool-header` | 否 | `1`（默认，带测试头）或 `0`（纯字节流） |
| `x-nettool-packets` | 视情况 | `header=0` 时必填，告知本批包数 |
| `Content-Type` | 否 | `application/octet-stream`（默认）或 `application/json` |

**二进制批次**：多条 NTK1 记录首尾相接，按每条头的 `declared` 长度切分。中继默认
使用这个格式，没有额外编码开销。

**JSON 批次**（便于 curl / 其他语言接入）：

```json
{"header": true, "records": [[1, 1700000000000000000, 1400],
                             [2, 1700000000000100000, 1400]]}
```

```json
{"header": false, "packets": 100, "bytes": 140000}
```

响应（200）：

```json
{
  "ok": true,
  "duplicate": false,
  "batch": {"id": 3, "packets": 200, "bytes": 280000, "invalid": 0, "trailing_bytes": 0},
  "totals": {
    "session": "demo-1",
    "proto": "udp",
    "header": true,
    "peers": ["192.168.1.20:54321"],
    "created_at": 1760000000.123,
    "last_seen": 1760000005.456,
    "elapsed": 5.333,
    "packets": 1000,
    "bytes": 1400000,
    "unique": 1000,
    "duplicates": 0,
    "out_of_order": 0,
    "bad_packets": 0,
    "batches": 5,
    "last_batch": 5,
    "seq_min": 1,
    "seq_max": 1000,
    "expected": 1000,
    "lost": 0,
    "loss_rate": 0.0,
    "latency_ms": {"min_ms": 0.9, "avg_ms": 3.2, "max_ms": 41.0},
    "jitter_ms": 0.42,
    "pps": 187.4,
    "bytes_per_second": 262360.0,
    "avg_pps": 187.5,
    "avg_bytes_per_second": 262530.0,
    "approx": false
  },
  "instance": "3f8a1c2b7d90",
  "server_time": 1760000005.456
}
```

错误码：`400` 请求/批次不合法（`missing_session`、`invalid_batch`、`invalid_request`）、
`401/403` 密钥错误、`404` 会话不存在、`413` 批次超过 `NETTOOL_MAX_BODY_BYTES`、
`500` 内部错误（查看函数日志）。响应里的 `instance` 是函数实例短 ID，便于识别多实例。

### `GET /api/health`

匿名，返回 `{"ok": true, "sessions": 1, "tracked_sequences": 1000, "limits": {...}}`。

### `GET /api/stats`

* `?session=<名>`：返回该会话完整统计；
* 不带参数：返回所有会话的简要列表（`{"count": n, "sessions": [...]}`）。

### `POST /api/reset`

`?session=<名>` 重置单个会话；`?all=1` 重置全部。**不删除**会话本身。

### `DELETE /api/stats`

`?session=<名>` 删除单个会话；`?all=1` 删除全部。

## 图形界面

直连模式下，接收端容器在 HTTP 入口直接托管 `web/`，浏览器访问 `https://<FQDN>` 即可：

- 同一来源，**无需填写地址和函数密钥**；
- 会话列表显示协议/端口、包数、字节、丢包率；
- 详情含延迟 min/avg/max、抖动、速率走势，可重置/删除/下载 JSON；
- 每 5 秒自动刷新（可调，默认值已修复）。

旧的「Function App + Static Web App」方案仍保留代码（`function_app.py`），
但已不在推荐路径；清理方式见 [USAGE.md](USAGE.md) 第 0.4 节。

## 统计口径

与 NetTool 接收端、`Tests/peer_receiver.py` 完全一致：

| 指标 | 定义 |
| --- | --- |
| 丢包 | `期望数 = max(seq) - min(seq) + 1`，`丢失 = max(0, 期望数 - 去重数)` |
| 乱序 | 序号小于当前最大序号的记录数（重复报文也计入） |
| 重复 | 已见过的序号再次出现 |
| 延迟 | 服务端接收时刻 − 报文里的发送时间戳（两端需 NTP 同步） |
| 抖动 | RFC 3550 到达间隔变化：`jitter += (|Δ| - jitter) / 16` |
| pps / bytes_per_second | 最近 2 秒滑动窗口速率 |
| avg_* | 会话开始至今的平均速率 |

**延迟精度受攒批间隔限制**：服务端在整批 HTTP 到达后才解析，因此测到的延迟 =
真实网络延迟 + 中继攒批等待（默认 `--flush-ms 500`）。想测更精确的端到端延迟，
把小批量 / 短间隔调小（如 `--flush-ms 20 --batch-packets 50`），代价是请求数变多。
只看趋势和抖动时默认值就够。

**丢包是"观测区间"口径**：序号从 1 开始连续发送时准确；发送端中途重启（序号从 1
重来）或复用同一 session 名继续发，会出现偏差，此时换新 session。

## 资源上限与多实例

| 环境变量 | 默认 | 含义 |
| --- | --- | --- |
| `NETTOOL_MAX_SESSIONS` | 20 | 最多保留的会话数，超出淘汰最久未用的 |
| `NETTOOL_SESSION_TTL_SECONDS` | 1800 | 会话空闲多久后自动清理 |
| `NETTOOL_MAX_TRACKED_SEQS` | 200000 | 每会话去重集合上限；超出后清空并标记 `approx: true` |
| `NETTOOL_MAX_BODY_BYTES` | 8388608 | 单个请求体上限（字节） |
| `NETTOOL_MAX_BATCH_RECORDS` | 200000 | 单批记录数上限 |

修改方式：

```bash
az functionapp config appsettings set -g <RG> -n <APP> \
  --settings NETTOOL_MAX_SESSIONS=50 NETTOOL_SESSION_TTL_SECONDS=3600
```

**统计是"每实例"的内存数据**：

* 函数实例被回收/重启后统计清零；进程不会自动持久化任何测试数据。
* 消费计划可能横向扩容。中继是**串行上传**（同时最多 1 个请求），通常不会触发扩容；
  但为严格保证 ingest 与 stats 落在同一份内存，建议把实例数固定为 1：
  * Flex Consumption：把「最大实例数」设为 1（门户「缩放」，或 ARM
    `functionAppConfig.scaleAndConcurrency.maximumInstanceCount=1`）。
    Flex 默认允许 100 个实例且会缩到 0，实测同一应用的相邻请求可能落到不同实例，
    内存统计会丢；如需降低冷启动可再配置 1 个 **always-ready** 实例（有常驻费用），
    但它不一定能消除平台侧首字节延迟；
  * Premium：`az functionapp plan update ... --maximum-instance-count 1`；
  * 或忽略该问题，用响应里的 `instance` 手工分辨。
* `az functionapp deploy`（预览命令）在部分旧版 CLI 上对 Flex 返回 415，请用
  `scripts/publish.sh` 或 Core Tools。
* 生产上需要跨实例/跨重启的汇总，请把 `nettool_ingest/stats.py` 的聚合结果写入
  Blob/Table，或直接接管 `SessionStore`。

## 本地开发与测试

```bash
cd azure-receiver
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp local.settings.json.example local.settings.json
func start            # 需要 Azure Functions Core Tools

# 另一个终端：本地中继打到本地函数
python3 relay/nettool_azure_relay.py \
  --endpoint http://localhost:7071/api/ingest --session local --port 9000
```

不装 Core Tools 也可以直接跑测试（只依赖标准库）：

```bash
cd azure-receiver
python3 -m unittest discover -s tests -t . -v
```

测试覆盖：NTK1 批次解析（含截断/脏数据）、JSON 批次、丢包/乱序/重复/延迟/抖动、
批次幂等、会话 TTL 与容量淘汰、HTTP 处理层、中继端到端（伪函数端点 + 真实 UDP 报文）。

## 故障排查

| 现象 | 原因与处理 |
| --- | --- |
| `401 Unauthorized` | 密钥缺失或错误；用 `az functionapp keys list` 取 `functionKeys.default`（旧版 CLI 可改用 `az rest` 调 `host/default/listkeys`），通过 `x-functions-key` 传入 |
| `404` + HTML | 路由不对；地址应为 `https://<APP>.azurewebsites.net/api/ingest`（中继会自动补 `/api/ingest`） |
| `400 invalid_batch` | 发送端没开测试头：中继加 `--no-header`；或数据被代理改写 |
| `413 body_too_large` | 调小 `--batch-bytes` / `--batch-packets`，或调大 `NETTOOL_MAX_BODY_BYTES`（函数侧上限 100 MB） |
| 服务端统计一直是 0 | 中继只在收到数据后上传；确认发送端目标指向中继而不是原接收端。用 `curl /api/health` 确认函数在跑 |
| 丢包率高但中继无失败 | 可能是 UDP 本身丢包，或 `--flush-ms` 期间中继侧 socket 缓冲不足；提高 `SO_RCVBUF`、降低发送速率，或改用 TCP |
| 延迟数值很大 | 攒批等待 + 冷启动；调小 `--flush-ms`，或预热函数（先发几包） |
| 统计突然清零 | 函数实例被回收/重启（消费计划空闲会缩容），属预期；需要保留请接持久化 |
| 部署后宿主不启动，日志 `host.json ... denied` | zip 内文件权限为 `0600`，Flex 只读挂载下宿主读不到；`chmod a+rX` 后重新打包（`scripts/publish.sh` 已处理） |
| 每次请求 `instance` 都不同、统计对不上 | Flex 多实例；把最大实例数设为 1 |
| 请求隔次超时 / 首字节约 5 秒 | 首次是冷启动；之后若仍稳定 5 秒，属于已观察到的 Flex 平台行为（函数执行仅 ms）。可配置 always-ready、换区域/计划，或开 Azure 支持工单 |
| `az functionapp deploy` 返回 415 | 旧版 az CLI 的 Flex 支持不完整；改用 `scripts/publish.sh` 或 Core Tools |
| Kudu `/api/settings` 返回 401 | Flex 禁用 SCM 基本认证；不要用 publish profile，改用 ARM token 的 `/api/publish` |

## 与 App 的默认值对照

| 项 | NetTool 默认 | 中继/函数默认 |
| --- | --- | --- |
| 测试头 | 开启 | 开启（`--no-header` 关闭） |
| UDP 单包上限 | 9216 字节（系统参数） | 透传，不限制 |
| 记录切分 | `declared` 长度 | 同左 |
| 去重上限 | 200 万序号 | 20 万序号（可配） |
