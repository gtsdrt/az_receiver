# NetTool Azure 接收端 · 交接文档（Handoff）

> 目的：让后续接手的人（包括未来的自己）在 10 分钟内知道**现状、怎么用、怎么改、坑在哪**。
> 快速上手看 [USAGE.md](USAGE.md)，设计/接口细节看 [README.md](README.md)。

最后更新：2026-12-06 · 仓库：<https://github.com/gtsdrt/az_receiver>

---

## 1. 当前状态（TL;DR）

- macOS 上的 **NetTool** 通过 **TCP 直连** Azure Container Apps 的公网端口 `9000`；
- 容器内解析 NetTool 的 20 字节 `NTK1` 测试头，按会话聚合统计；
- 同一个容器通过 HTTPS 提供 **同源 Web 仪表盘**（无需密钥、无 CORS）；
- 已用真实 NetTool 完成 **500MB** 测试，链路正常；
- Function App / 中继 / Static Web App 方案已从仓库移除（Azure 侧旧资源可能还在，见 §4）；
- CI：Python 3.12 下 38 个测试 + shell 静态检查 + `docker build`，全部通过。

核心链路：

```text
NetTool (macOS GUI/CLI) --TCP--> <FQDN>:9000
                                   └── 容器 server/main.py（解析 NTK1 + 内存聚合）
                                   └── HTTPS https://<FQDN>/（同源仪表盘）
```

---

## 2. 关键决策（为什么是现在这样）

| 决策 | 原因 |
| --- | --- |
| 不用 Function App | Functions 只收 HTTP/443，不能收裸 TCP；实测每次请求约 5.2s 首字节，无法用于带宽/时延测量 |
| 用 Container Apps | 支持公网 TCP 端口；容器可同时跑监听与 Web |
| 单容器内同时跑 TCP + Web | 避免中继、避免两套服务共享统计的问题 |
| VNet 注入环境 | Azure 规定：**外部附加 TCP 端口**只能用于 VNet 注入环境 |
| 固定 1 副本（min=max=1） | 统计在内存；多副本会各存一份，仪表盘看到的数字会分裂 |
| 仪表盘同源、无密钥 | 容器自己托管页面；避免 CORS 和密钥泄露 |
| NetTool 不改 | 保持「任意地址/端口、UDP/TCP、限速、分段」等原有能力，只把目标指向容器 |
| 延迟口径含攒批 | 服务端按批写入统计（TCP 500 条/0.25s，UDP 50ms），方便高吞吐；测真实 RTT 要小流量 |

---

## 3. 仓库文件地图

```text
azure-receiver/
  server/main.py              ★ 核心：TCP/UDP 监听、HTTP API、静态文件服务
  server/__main__.py          python -m server 入口
  nettool_ingest/
    protocol.py               NTK1 头解析（magic/seq/时间戳/长度）
    stats.py                  会话聚合、丢包/乱序/延迟/抖动、资源上限
    api.py                    与框架无关的 HTTP 处理（health/stats/reset/delete）
  web/
    index.html / styles.css   仪表盘页面
    app.js                    直连自动检测、会话列表/详情、走势图、自动刷新
  deploy/containerapp.yaml    Container Apps 定义（HTTP 入口 + 附加 TCP 9000）
  scripts/deploy-containerapp.sh  一键部署（VNet/ACR/环境/应用）
  Dockerfile                  python:3.12-slim + 纯标准库
  tests/test_server.py        本地端到端：TCP/UDP 直连 + 静态页
  tests/test_protocol.py      解析
  tests/test_stats.py         聚合/API
  .github/workflows/ci.yml    测试 + shell 检查 + docker build
  README.md / USAGE.md        设计 / 操作
  HANDOFF.md                  本文
```

运行时没有第三方 Python 依赖；唯一要求是 Python 3.10+（镜像用 3.12）。

---

## 4. Azure 资源清单

### 4.1 正在使用（资源组 `azreceiver`，West Europe）

| 资源 | 名称 | 说明 |
| --- | --- | --- |
| 资源组 | `azreceiver` | 用户创建 |
| 虚拟网络 | `nettool-vnet`（10.20.0.0/16） | ACA 基础设施 |
| 子网 | `aca-subnet`（10.20.0.0/24） | 委派 `Microsoft.App/environments` |
| 容器注册表 | `nettoolacr<月日时分>`（示例 `nettoolacr12060119`） | 镜像 `nettool-receiver:v1`；脚本会复用已有 `nettoolacr*` |
| Container Apps 环境 | `nettool-env-vnet` | **VNet 注入**，外部（有公网入口） |
| Container App | `nettool-receiver` | HTTP 入口（容器 8000）+ 公网附加 TCP 9000 |

取实际地址（FQDN 会变，不要硬编码）：

```bash
FQDN=$(az containerapp show -n nettool-receiver -g azreceiver \
  --query properties.configuration.ingress.fqdn -o tsv)
```

### 4.2 旧方案遗留（建议清理，确认后执行）

| 资源 | 位置 | 说明 |
| --- | --- | --- |
| Function App `azreceiver` | 资源组 `ai-api` | 旧 HTTP 接收端，已从仓库删除代码 |
| Static Web App `nettool-dash` | 资源组 `ai-api` | 旧仪表盘（如建过） |
| Container Apps 环境 `nettool-env` | 资源组 `azreceiver` | 早期非 VNet 环境，无法改类型，已无用 |

```bash
az functionapp delete -g ai-api -n azreceiver --yes
az staticwebapp delete -n nettool-dash -g ai-api --yes
az containerapp env delete -n nettool-env -g azreceiver --yes
```

GitHub 仓库里可能还残留旧的 Secrets（已不被任何工作流使用）：

```bash
gh secret delete AZUREAPPSERVICE_PUBLISHPROFILE_15B33A5E465448F1AA43E64401045C5F --repo gtsdrt/az_receiver
gh secret delete AZURE_STATIC_WEB_APPS_API_TOKEN --repo gtsdrt/az_receiver
```

> 交接时请核对订阅 ID、资源组归属：本机 `az` 默认订阅为
> `ebb9caf4-…`（名称 `no-eastconsultingnetwork-ls-client-test`），但不要写死到脚本里。

---

## 5. 部署 / 更新

```bash
az login
cd azure-receiver
RG=azreceiver LOCATION=westeurope bash scripts/deploy-containerapp.sh
```

脚本行为（幂等，可反复执行）：

1. 复用/创建 ACR（`nettoolacr*`），用 `az acr build` **远程构建**（不需要本机 Docker）；
2. 创建/复用 VNet、子网（委派）；
3. 创建/复用 **VNet 注入**环境 `nettool-env-vnet`（首次 5–10 分钟）；
4. 创建/更新应用（`az containerapp create/update --yaml`）；
5. 输出 Web 地址与 NetTool 目标。

常用变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `RG` / `LOCATION` | `azreceiver` / `westeurope` | 资源组/区域 |
| `ENV_NAME` | `nettool-env-vnet` | 环境名 |
| `APP_NAME` | `nettool-receiver` | 应用名 |
| `ACR_NAME` | 自动复用/生成 | 仓库名 |
| `VNET_NAME` / `SUBNET_NAME` | `nettool-vnet` / `aca-subnet` | 网络 |
| `ENABLE_NAT` | `0` | `1` 时建 NAT 网关（镜像拉取受出网限制时用，约 $33/月） |

**改代码后发布**：直接重跑脚本（会 rebuild 镜像并更新应用）。

**注意**：`scripts/*.sh` 里不要写「变量紧跟中文标点」（如 `$RG（`），
macOS bash 3.2 会把它并进变量名；CI 已有检查。

---

## 6. 日常操作

```bash
# 地址
az containerapp show -n nettool-receiver -g azreceiver --query properties.configuration.ingress.fqdn -o tsv

# 健康
curl -sS "https://$FQDN/api/health"

# 全部会话（含完整统计）
curl -sS "https://$FQDN/api/stats?full=1" | python3 -m json.tool

# 单个会话
curl -sS "https://$FQDN/api/stats?session=<名>"

# 重置 / 删除
curl -sS -X POST   "https://$FQDN/api/reset?session=<名>"
curl -sS -X DELETE "https://$FQDN/api/stats?session=<名>"

# 副本/状态
az containerapp revision list -n nettool-receiver -g azreceiver -o table

# CPU/内存（测试期间观察瓶颈）
APPID=$(az containerapp show -n nettool-receiver -g azreceiver --query id -o tsv)
az monitor metrics list --resource "$APPID" \
  --metric CpuPercentage MemoryPercentage --interval PT1M -o table
```

**日志**：部署时用了 `--logs-destination none`，没有接 Log Analytics，`az containerapp logs show`
可能拿不到日志。需要日志时把环境改成接 Log Analytics，或临时用 `az containerapp exec` 进入容器。

**容器规格/端口**：改 `deploy/containerapp.yaml`（`cpu`/`memory`、`additionalPortMappings`、
`scale`）后重跑部署脚本。多端口需要 `server/main.py` 同时监听对应端口。

---

## 7. NetTool 测试流程（macOS）

图形界面：`make run` → 发送页

| 字段 | 值 |
| --- | --- |
| 地址 | `<FQDN>` |
| 端口 | `9000` |
| 协议 | TCP |
| 源端口 / 绑定 | **留空** |
| 附加测试头 | **开启** |
| 大小 | 1400（冒烟）/ 65536（带宽） |
| 发送方式 | 按次数 / 按总量 |
| 限速 | 包/秒 或 带宽 |

命令行：

```bash
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 1400 --count 1000 --rate 500

build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 65536 --volume 500 --bandwidth 50
```

结果：发送端打印汇总；浏览器 `https://<FQDN>` 看会话（自动连接，无需配置）。

---

## 8. 指标口径与测量偏差

- **丢包**：`期望 = max(seq)-min(seq)+1`，`丢失 = max(0, 期望-去重数)`；TCP 下应为 0；
- **延迟**：解析时刻 − 报文发送时间戳；**含服务端攒批**（TCP 500 条/0.25s、UDP 50ms）；
  测真实 RTT 用小流量（`--count 100 --rate 20`）；
- **抖动**：RFC 3550，同批内差异；
- **速率**：最近 2 秒窗口 `pps/bytes_per_second`，`avg_*` 为会话平均；
- 线路开销：1400B 包约 2.9%，64KB <0.1%；
- 绝对延迟需两端 NTP 同步（macOS `sudo sntp -sS time.apple.com`）。

**已知测量偏差**：批量测试的延迟被攒批拉高；如需精确逐包延迟，可改 `BatchCollector`
在解析时记录接收时间，并让 `stats.apply` 接收逐条时间（见 §11）。

---

## 9. 已知问题与历史修复（避免重复踩坑）

| 问题 | 根因 | 处理 |
| --- | --- | --- |
| Function App 每次请求 ~5.2s | Flex Consumption 平台首字节延迟（函数执行仅 ms） | 弃用 Function App，改 Container Apps |
| 部署后宿主 `host.json ... denied` | zip 内文件权限 0600，Flex 只读挂载 | 打包前 `chmod a+rX`；已不适用 |
| 每次请求落到不同实例、统计丢失 | Functions/Flex 多实例 + 缩容 | 固定 1 副本；Function App 时代设 max=1 + always-ready |
| 外部附加 TCP 端口报 `AdditionalPortMappingsRequiresVnet` | ACA 规定外部附加端口必须 VNet 注入 | 脚本建 VNet/子网 + VNet 环境 |
| macOS bash 3.2 `$RG（` unbound variable | 全角标点被当成变量名 | 所有脚本改 `${RG}（`；CI 增加检查 |
| 仪表盘从不自动刷新 | `Number(localStorage.getItem(...))` 把 `null` 变 `0`（=不刷新） | 已修复并部署；默认 5 秒 |
| 本机测试 `Connection refused` | 中继未启动/端口不一致 | 已不再需要中继；直连 9000 |
| 源端口填 9000 报占用 | 与目标端口冲突 | 源端口留空 |

---

## 10. 限制与风险

- **UDP 不支持**：Container Apps 入口只有 TCP/HTTP；UDP 用 Azure VM（同一份 `server/` 可直接跑）；
- **单副本**：不能水平扩容（否则统计分裂）；
- **内存统计**：重启/重新部署清零，会话 TTL 30 分钟、最多 20 个；
- **公网无鉴权**：TCP 9000 与 Web 都可公开访问；测试完删除应用或加网络限制；
- **吞吐上限**：1 vCPU/2Gi + Python 解析 + ACA 入口代理，几百 Mbps 量级；要压满链路用 VM；
- **日志**：当前未接 Log Analytics；
- **ACR 凭据**：容器以 ACR 管理员账号拉镜像，凭据在临时 YAML 中使用后删除；轮换 ACR 密码后重跑部署即可。

---

## 11. 后续可做（优先级从高到低）

1. **补一次 500MB 的量化分析**：整理发送端汇总 + `/api/stats?full=1` + CPU/内存曲线，判断瓶颈；
2. **精确延迟**：把接收时间按记录写入统计，去掉攒批对延迟的影响；
3. **UDP**：加一台 Azure VM（或改用带 UDP 的 VM 方案），复用 `server/`；
4. **多端口**：按需在 YAML 增加 `additionalPortMappings`，并让服务端监听多个端口；
5. **持久化**：把会话写入 Blob/Redis，支持重启保留、跨副本汇总；
6. **访问控制**：给 Web 加简单 token / 前置 Entra 认证；TCP 端口按 IP 限制（NSG/环境限制）；
7. **可观测性**：环境接 Log Analytics，给容器加健康探针（当前 ACA 默认探活页面 `/`）；
8. **CI 自动部署**：配置 OIDC + `azure/login` 后自动跑 `scripts/deploy-containerapp.sh`（当前 CI 只做测试/构建）。

---

## 12. 交接检查清单

- [ ] `az account show` 订阅正确，能访问资源组 `azreceiver`
- [ ] `git pull` 到最新（CI 绿）
- [ ] `az containerapp show -n nettool-receiver -g azreceiver` 状态 Running
- [ ] `curl https://<FQDN>/api/health` 返回 `mode: direct`
- [ ] `nc -vz <FQDN> 9000` 通
- [ ] NetTool 发送 1000 包，Web 出现会话、丢包 0
- [ ] 旧资源（Function App / SWA / `nettool-env`）是否已清理
- [ ] 仓库 Secrets 是否已清理
- [ ] 记录当前 ACR 名称、FQDN、最近一次镜像 tag 到团队文档

---

## 13. 速查

### 接口

| 方法 | 路径 |
| --- | --- |
| GET | `/api/health` |
| GET | `/api/stats?session=<名>` / `?full=1` |
| POST | `/api/reset?session=<名>` / `?all=1` |
| DELETE | `/api/stats?session=<名>` / `?all=1` |

### 环境变量（容器）

`HTTP_PORT=8000`、`TCP_PORT=9000`、`UDP_PORT=9001`、`WEB_DIR=/app/web`、
`NETTOOL_SESSION_PREFIX=direct`、`NETTOOL_MAX_SESSIONS=20`、
`NETTOOL_SESSION_TTL_SECONDS=1800`、`NETTOOL_MAX_TRACKED_SEQS=200000`。

### 本地运行

```bash
HTTP_PORT=8000 TCP_PORT=9000 UDP_PORT=9001 WEB_DIR=web python3 -m server
python3 -m unittest discover -s tests -t . -v
docker build -t nettool-receiver .
```
