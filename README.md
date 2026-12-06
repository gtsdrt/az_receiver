# NetTool 直连接收端（Azure Container Apps）

macOS 上的 **NetTool** 直接把 TCP 测试流量发到 Azure Container Apps 的公网端口；容器解析
NetTool 的 20 字节 `NTK1` 测试头并聚合统计，同时通过 HTTPS 提供同源的 Web 仪表盘。

不需要中继、Function App、函数密钥或 CORS。

> 接手/运维请先看 [HANDOFF.md](HANDOFF.md)（现状、资源清单、坑与后续计划）。

```
NetTool (macOS) --TCP 直连--> Container Apps :9000（容器内解析 + 聚合）
                                    └── HTTPS  https://<FQDN>（同源 Web 仪表盘）
```

## 特性

- NetTool 原有能力不变：任意地址/端口、大小、次数、时长、总量、限速、分段、负载类型；
- 服务端统计：包数、字节、丢包、乱序、重复、延迟 min/avg/max、抖动、瞬时/平均速率；
- Web 仪表盘：会话列表、协议/端口、详情、速率走势、重置/删除/下载 JSON、自动刷新；
- 容器只依赖 Python 标准库，镜像小、启动快；
- 部署脚本自动创建 VNet/子网、ACR（远程构建）、VNet 注入的 Container Apps 环境和应用，
  可重复执行（更新镜像/应用）。

## 快速开始

### 1. 部署

```bash
az login
cd azure-receiver

# 默认资源组 azreceiver / 区域 westeurope
RG=azreceiver LOCATION=westeurope bash scripts/deploy-containerapp.sh
```

首次创建 VNet 环境通常需要 **5–10 分钟**。脚本会输出：

```text
Web 仪表盘   https://<FQDN>
NetTool TCP  <FQDN>:9000
```

> 公网附加 TCP 端口要求 **VNet 注入环境**，脚本会自动创建：
> VNet `nettool-vnet`（10.20.0.0/16）、子网 `aca-subnet`（10.20.0.0/24，委派
> `Microsoft.App/environments`）、环境 `nettool-env-vnet`、应用 `nettool-receiver`。
> 旧的普通环境 `nettool-env` 无法改类型，可删除：`az containerapp env delete -n nettool-env -g azreceiver --yes`。
>
> 如果镜像拉取失败（出网受限），用 `ENABLE_NAT=1` 重跑，脚本会创建 NAT 网关（约 $33/月）。

### 2. 取地址

```bash
FQDN=$(az containerapp show -n nettool-receiver -g azreceiver \
  --query properties.configuration.ingress.fqdn -o tsv)
echo "Web: https://$FQDN"
echo "TCP: $FQDN:9000"
```

### 3. 用 NetTool 发送

```bash
# 1000 个 1400 字节包，限速 500 包/秒
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 1400 --count 1000 --rate 500

# 500MB 大包，目标 50 MB/s
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 65536 --volume 500 --bandwidth 50
```

图形界面：发送页地址 `<FQDN>`、端口 `9000`、协议 `TCP`、**附加测试头开启**，
源端口/绑定留空。

### 4. 看结果

浏览器打开 `https://<FQDN>`：页面自动同源连接，无需填地址和密钥。
会话名形如 `direct-tcp-<来源IP>-<来源端口>`，端口列显示 9000。

### 5. 清理

```bash
az containerapp delete -n nettool-receiver -g azreceiver --yes
az containerapp env delete -n nettool-env-vnet -g azreceiver --yes
az acr delete -n <ACR_NAME> -g azreceiver --yes
az group delete -n azreceiver --yes   # 整组删除时用这一条即可
```

## 端口与协议

| 项 | 说明 |
| --- | --- |
| 公网 TCP | `9000`（`deploy/containerapp.yaml` 的 `additionalPortMappings`） |
| Web/API | HTTPS 443 → 容器 8000 |
| UDP | **Container Apps 入口不支持 UDP**；本地运行或 Azure VM 可用 |
| 测试头 | 必须开启（服务端按 NTK1 切分记录） |
| 多端口 | 在 `deploy/containerapp.yaml` 的 `additionalPortMappings` 里追加（端口需在环境内唯一） |

会话按来源（IP:端口）区分；一次 NetTool 发送通常对应一个会话。

## HTTP 接口

无鉴权（页面与接口同源；公网 TCP 端口本身也无鉴权，注意测试完关闭或加限制）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查（`mode: direct`、端口、会话数、上限） |
| GET | `/api/stats?session=<名>` | 单个会话详情 |
| GET | `/api/stats?full=1` | 所有会话完整快照（仪表盘使用） |
| POST | `/api/reset?session=<名>` / `?all=1` | 统计归零，保留会话 |
| DELETE | `/api/stats?session=<名>` / `?all=1` | 删除会话 |

## 统计口径

与 NetTool 内置接收端一致：

| 指标 | 定义 |
| --- | --- |
| 丢包 | `期望 = max(seq) - min(seq) + 1`，`丢失 = max(0, 期望 - 去重数)` |
| 乱序 | 序号小于当前最大序号的记录数（重复也计入） |
| 重复 | 已见过的序号再次出现 |
| 延迟 | 服务端解析时刻 − 报文发送时间戳（两端需 NTP 同步） |
| 抖动 | RFC 3550 到达间隔变化 |
| 速率 | 最近 2 秒滑动窗口 `pps` / `bytes_per_second`；`avg_*` 为会话平均 |

**延迟包含服务端攒批时间**：TCP 每 500 条或 0.25 秒聚合一次，UDP 每 50 毫秒聚合一次。
大批量测试时延迟会被攒批拉高，测真实 RTT 请用小流量（如 `--count 100 --rate 20`）。
TCP 是可靠传输，`lost` 应为 0；`lost` 非 0 通常意味着会话重启或序号复用。

## 资源上限

环境变量（容器内）：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `HTTP_PORT` / `TCP_PORT` / `UDP_PORT` | 8000 / 9000 / 9001 | `UDP_PORT=0` 关闭 |
| `WEB_DIR` | `/app/web` | 静态仪表盘目录 |
| `NETTOOL_SESSION_PREFIX` | `direct` | 会话名前缀 |
| `NETTOOL_MAX_SESSIONS` | 20 | 会话数上限 |
| `NETTOOL_SESSION_TTL_SECONDS` | 1800 | 空闲会话清理 |
| `NETTOOL_MAX_TRACKED_SEQS` | 200000 | 每会话去重集合上限 |

容器规格为 1 vCPU / 2Gi，固定 1 副本（`minReplicas=maxReplicas=1`），统计在内存中，
重启/重新部署会清零。

## 本地开发与测试

```bash
# 直接本地运行（TCP 9000 / UDP 9001 / Web 8000）
HTTP_PORT=8000 TCP_PORT=9000 UDP_PORT=9001 WEB_DIR=web python3 -m server

# 另一个终端：直连本地接收端
build/nettool --send --host 127.0.0.1 --port 9000 --proto tcp --size 1400 --count 100
```

```bash
# 测试（标准库，无第三方依赖）
python3 -m unittest discover -s tests -t . -v

# 构建镜像（本机有 Docker 时）
docker build -t nettool-receiver .
```

## 目录结构

```
azure-receiver/
  server/                    直连接收端：TCP/UDP 监听 + HTTP API + 静态仪表盘
  nettool_ingest/            NTK1 解析、会话聚合、HTTP 处理层
  web/                       Web 仪表盘（由容器同源提供）
  deploy/containerapp.yaml   Container Apps 定义（HTTP + 附加 TCP 9000）
  scripts/deploy-containerapp.sh
  Dockerfile
  tests/                     单元 + 本地端到端测试
```

## 故障排查

| 现象 | 处理 |
| --- | --- |
| `nc -vz <FQDN> 9000` 不通 | 确认环境是 VNet 注入、附加端口为 external；查 `az containerapp show` 的 ingress |
| 容器启动失败/拉镜像失败 | 出网受限时 `ENABLE_NAT=1` 重跑；查 ACR 凭据与镜像 tag |
| 页面打不开 | 用 `https://<FQDN>`；`curl https://<FQDN>/api/health` 应返回 `mode: direct` |
| 页面不刷新 | 自动刷新默认 5 秒；旧缓存可 ⌘⇧R 强刷 |
| 收到数据但无延迟 | 发送端「附加测试头」必须开启 |
| TCP 丢包非 0 | 服务端会话被重启/复用；用新会话重新发送 |
| Web 统计与发送端不一致 | 以服务端 `bytes`/`packets` 为准；注意会话按来源端口区分 |
| 带宽上不去 | 依次排查：发送端限速、本机上行、1 vCPU/包速瓶颈、ACA 入口代理；大包测带宽、小包测包速 |

## 从 Function App 迁移

旧方案的 `function_app.py`、`host.json`、`requirements.txt`、中继脚本等已从本仓库移除。
删除旧资源：

```bash
az functionapp delete -g ai-api -n azreceiver --yes
az staticwebapp delete -n nettool-dash -g ai-api --yes   # 如果建过
```
