# NetTool Azure 接收端 · 使用说明

本文面向**实际使用**：从部署、取密钥、启动中继，到在 NetTool 里发流量、查统计、排错。
设计与接口细节见 [README.md](README.md)，本文不重复展开。

```text
NetTool（GUI/CLI） --UDP/TCP--> nettool_azure_relay.py --HTTPS--> Azure Function App
                                                                   /api/ingest 收数据
                                                                   /api/stats  查统计
```

---

## 0. 直连模式（Container Apps，推荐）

不经过中继、也不经过 Function App：NetTool 直接连 Container Apps 暴露的 TCP 端口，
同一个容器同时提供 Web 仪表盘。

```text
NetTool (macOS) --TCP 直连--> Container Apps :9000（接收端）
                                    └── 同源 Web /api/stats（仪表盘，无需密钥）
```

### 0.1 部署（一次性）

```bash
az login
cd azure-receiver
RG=azreceiver LOCATION=westeurope bash scripts/deploy-containerapp.sh
```

脚本会创建 ACR、VNet/子网、**VNet 注入**的 Container Apps 环境（`nettool-env-vnet`）与应用
（HTTP 入口 + 公网附加 TCP 9000），完成后打印：

```text
Web 仪表盘   https://<FQDN>
NetTool TCP  <FQDN>:9000
```

### 0.2 用 NetTool 直连（现有功能不变）

```bash
# NetTool 仍支持任意地址/端口、UDP/TCP、限速、分段、负载类型
build/nettool --send --host <FQDN> --port 9000 \
  --proto tcp --size 1400 --count 1000

# 接收端不要求测试头以外的任何东西；默认带测试头即可
```

发送后打开 `https://<FQDN>`，页面会自动同源连接，无需填写地址/密钥；
会话名为 `direct-tcp-<来源IP>-<来源端口>`，端口列显示 9000。

### 0.3 限制

- **Container Apps 入口只支持 TCP，不支持 UDP**；UDP 请用 Azure VM。
- 接收端固定 1 副本（`minReplicas=maxReplicas=1`），统计在内存中，重启/重新部署会清零。
- **外部附加 TCP 端口要求 VNet 注入环境**；脚本会自动创建 VNet/子网（委派
  `Microsoft.App/environments`）。旧的普通环境 `nettool-env` 无法改造，需删除或忽略。
- 环境首次创建通常 5–10 分钟；如果镜像拉取失败（出网受限），加 `ENABLE_NAT=1` 重跑，
  脚本会创建 NAT 网关（约 $33/月）。
- 附加 TCP 端口是公网可访问的；测试完删除应用，或按需改成随机端口/加 IP 限制。
- 带宽/时延受 Container Apps 入口代理与容器规格影响；要压满链路请用 VM。

### 0.4 删除（含旧 Function App）

```bash
# 旧 Function App（如果还留着）
az functionapp delete -g ai-api -n azreceiver --yes

# 旧的 Static Web App（可选；容器自带 Web 后不再需要）
az staticwebapp delete -n nettool-dash -g ai-api --yes

# 本次 Container Apps 资源
az containerapp delete -n nettool-receiver -g <RG> --yes
az containerapp env delete -n nettool-env-vnet -g <RG> --yes
az acr delete -n <ACR_NAME> -g <RG> --yes
```

---

## 1. 能做什么、不能做什么

**能**：把 NetTool 发出的测试数据（UDP/TCP、带或不带 20 字节测试头）批量上传到 Azure，
在云端按 session 统计包数、字节、丢包、乱序、重复、延迟、抖动，并可通过 HTTP 查询。

**不能**：

- Azure Functions 不能监听裸 TCP/UDP 端口，所以**必须经中继**（`relay/` 里的脚本）；
- 不适合跑满带宽：中继是单线程「收包 → 攒批 → 同步上传」，适合功能验证和低/中速率；
- 统计只存在函数实例内存里，**实例回收/重新部署后清零**；
- 多实例运行时统计会分散，需把函数应用固定为 **1 个实例**（见第 9 节）。

---

## 2. 准备

| 需要 | 说明 |
| --- | --- |
| Azure 订阅 + 已建函数应用 | Flex Consumption 或经典计划均可 |
| Azure CLI（`az`） | 已 `az login`，且对函数应用所在资源组有部署权限 |
| Python 3 | 中继只依赖标准库 |
| `zip`、`curl` | 发布脚本和调试用 |
| NetTool | 仓库根的 `build/nettool` 或 `build/NetTool.app`（先 `make build`） |

```bash
az login
az account show --query '{name:name,id:id}' -o table
```

---

## 3. 部署 / 更新代码

### 3.1 已有函数应用（推荐）

```bash
# 仓库根目录执行
bash scripts/publish.sh --app <APP> --rg <RG>
```

脚本会：确保包内文件可读 → 用 `az` 的 ARM token 调 SCM 的 `/api/publish` →
等待远程构建 → 健康检查。多订阅时加 `--subscription <SUB>`。

打包清单固定为 `function_app.py`、`host.json`、`requirements.txt`、`nettool_ingest/`；
新增顶层代码目录时需同步修改脚本。

> **Flex Consumption 不能用 publish profile**（SCM 基本认证默认关闭，会 401）。
> 门户「部署中心」生成的 publish-profile 工作流在 Flex 上必然失败，请用本脚本、
> Core Tools 或 OIDC 工作流。

### 3.2 从零创建函数应用

```bash
APP=my-nettool-recv RG=my-rg LOCATION=eastasia bash deploy.sh
```

会创建资源组、存储账户、**经典消费计划** Linux 应用（默认 Python 3.11，
可用 `PYTHON_VERSION=3.14` 覆盖），部署后打印上传地址和密钥。

### 3.3 GitHub 自动部署（可选，OIDC）

Flex 只支持 OIDC 联合凭据，不支持 publish profile。配置要点见
[README.md](README.md)。仓库当前只跑 CI 测试。

### 3.4 拿到实际访问地址

Flex 应用的域名通常不是 `<APP>.azurewebsites.net`，而是带区域后缀的形式
（例如 `xxxx.westeurope-01.azurewebsites.net`）。用命令取准确值：

```bash
HOST=$(az functionapp show -g <RG> -n <APP> --query defaultHostName -o tsv)
echo "https://$HOST"
```

本文后续统一用 `<HOST>` 表示这个域名。

---

## 4. 取函数密钥

```bash
KEY=$(az functionapp keys list -g <RG> -n <APP> \
  --query functionKeys.default -o tsv)
```

部分旧版 CLI 会因 API 版本报错，用 ARM 接口兜底：

```bash
SUB=$(az account show --query id -o tsv)
KEY=$(az rest --method post \
  --url "https://management.azure.com/subscriptions/$SUB/resourceGroups/<RG>/providers/Microsoft.Web/sites/<APP>/host/default/listkeys?api-version=2024-11-01" \
  --query 'functionKeys.default' -o tsv)
```

以后所有请求用 `?code=$KEY` 或请求头 `x-functions-key: $KEY`。
**只把密钥放在环境变量或 Secrets 里，不要提交到仓库。**

---

## 5. 启动中继

中继在本机（或任意能访问 Azure 的机器）监听端口，把 NetTool 的流量转成 HTTPS：

```bash
export NETTOOL_FUNCTION_ENDPOINT="https://<HOST>/api/ingest"
export NETTOOL_FUNCTION_KEY="$KEY"

python3 relay/nettool_azure_relay.py \
  --proto udp --port 9000 --session demo-1
```

启动后会打印：

```text
监听 UDP 0.0.0.0:9000 → https://<HOST>/api/ingest
会话 demo-1（Ctrl-C 结束并打印汇总）
```

> 中继是主动出站 443，不需要公网 IP 或端口映射；但本机防火墙要允许**入站**到
> `--port`（9000），因为 NetTool 要连它。

### 5.1 三种常见用法

```bash
# UDP（默认）
python3 relay/nettool_azure_relay.py --proto udp --port 9000 --session udp-1

# TCP
python3 relay/nettool_azure_relay.py --proto tcp --port 9000 --session tcp-1

# 发送端没开测试头（服务端只能统计包数/字节）
python3 relay/nettool_azure_relay.py --proto udp --port 9000 --session raw-1 --no-header
```

两端设置必须一致：发送端默认**带测试头**，中继默认也按带测试头解析。

### 5.1.1 测试任意端口 / 协议（推荐用 `scripts/relay.sh`）

中继监听哪个端口，NetTool 就发往哪个端口；Azure 侧始终走 HTTPS/443，与测试端口无关。

```bash
export NETTOOL_FUNCTION_ENDPOINT="https://<HOST>/api/ingest"
export NETTOOL_FUNCTION_KEY="<KEY>"

# 任意非特权端口
bash scripts/relay.sh --proto tcp --port 8080 --session tcp-8080
bash scripts/relay.sh --proto udp --port 5353 --session udp-5353

# 特权端口（<1024）需要 root，加 --sudo 会提示输入密码
bash scripts/relay.sh --proto tcp --port 53 --session dns-tcp-53 --sudo
```

然后让 NetTool 发往 `127.0.0.1:<port>`（中继在另一台机器时用那台机器的 IP）。

- 同时测多个端口/协议：开多个 `relay.sh`，每个用不同 `--session`；
- 中继会把**监听端口**上报给函数应用，仪表盘和 `/api/stats` 里都能看到；
- 端口 <1024 绑定失败时，先检查是否被占用：`sudo lsof -nP -iTCP:<port> -sTCP:LISTEN`；
- macOS 上 **UDP 5353 被 mDNSResponder 占用**，不要选它，换 5354 或 9999 等；
- TCP 和 UDP 需要分别启动中继（同一个端口号可以同时有 TCP 和 UDP 两个会话）。

> **重要**：Azure Function App 本身只接受 HTTP/HTTPS（443），不能直接作为 TCP/UDP 端口的
> 接收端。真正监听你指定端口的是本机中继，它再把数据通过 HTTPS 送到 Function App。

### 5.2 中继参数

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--endpoint` | 环境变量 `NETTOOL_FUNCTION_ENDPOINT` | 可只填应用根地址，自动补 `/api/ingest` |
| `--key` | `NETTOOL_FUNCTION_KEY` | 函数密钥 |
| `--session` | `relay-<时间>-<随机>` | 会话名；**每次测试用新名字**，否则序号从 1 重来会算成丢包 |
| `--proto` | `udp` | `udp` / `tcp` |
| `--bind` | `0.0.0.0` | 只支持 IPv4；`::` 会报错 |
| `--port` | `9000` | 监听端口；会随批次上报到服务端/仪表盘 |
| `--duration` | `0` | 监听时长（秒），0 = 一直运行 |
| `--no-header` | 关 | 发送端未附加测试头时开启 |
| `--batch-packets` | `1000` | 每批最多包数 |
| `--batch-bytes` | `4000000` | 每批最大字节数 |
| `--flush-ms` | `500` | 最长攒批时间；**影响测得的延迟和上传频率** |
| `--timeout` | `10` | 单次 HTTP 超时（秒） |
| `--retries` | `3` | 失败重试次数（同批次幂等） |
| `--dry-run` | 关 | 只本地统计、不上传，用于联调 |
| `--quiet` | 关 | 不打印周期统计 |

`Ctrl-C` 结束会打印汇总并上传最后一批。

---

## 6. 发送测试流量

### 6.1 图形界面

发送页填：

| 字段 | 值 |
| --- | --- |
| 地址 | 中继所在机器 IP（本机测试用 `127.0.0.1`） |
| 端口 | 中继的 `--port`，如 `9000` |
| 协议 | 与中继一致的 UDP / TCP |
| 大小 / 次数 / 时长 / 限速 | 按测试目标设置 |
| 附加测试头 | 保持开启（与中继一致） |

点「开始发送」，中继终端会实时显示本地与服务端统计。

### 6.2 命令行

```bash
# UDP：10000 个 1400 字节包，限速 2000 包/秒
build/nettool --send --host 127.0.0.1 --port 9000 \
  --size 1400 --count 10000 --rate 2000

# TCP：200 条 64 KB 记录
build/nettool --send --host 127.0.0.1 --port 9000 \
  --proto tcp --size 65536 --count 200

# 无测试头（中继也要 --no-header）
build/nettool --send --host 127.0.0.1 --port 9000 \
  --size 512 --count 100 --no-header
```

---

## 7. 查看结果

### 7.1 中继终端（最直观）

```text
[   1.2s] 本地 500 包  700.00 KB  421 包/s  4.7 Mbps  | 服务端 丢失 0 (0.00%)  乱序 0  重复 0
         延迟 2.079/71.950/230.313 ms  抖动 0.304 ms
```

「本地」是中继收到的，「服务端」是函数聚合的。两者包数不一致时，先怀疑中继侧
接收缓冲/上传能力，而不是链路。

### 7.2 curl

```bash
# 单个会话完整统计
curl -s "https://<HOST>/api/stats?session=demo-1&code=$KEY" | python3 -m json.tool

# 所有会话
curl -s "https://<HOST>/api/stats?code=$KEY" | python3 -m json.tool

# 匿名探活
curl -s "https://<HOST>/api/health"

# 重置会话（保留会话，统计归零）
curl -s -X POST "https://<HOST>/api/reset?session=demo-1&code=$KEY"

# 删除会话
curl -s -X DELETE "https://<HOST>/api/stats?session=demo-1&code=$KEY"
```

### 7.3 字段含义

| 字段 | 含义 |
| --- | --- |
| `packets` / `bytes` | 收到的记录数与总字节 |
| `unique` / `duplicates` | 去重后的记录数 / 重复序号次数 |
| `out_of_order` | 序号小于当前最大值的次数（重复也计入） |
| `lost` / `loss_rate` | 由序号区间推算的丢包数 / 比例 |
| `latency_ms` | min / avg / max，含中继攒批等待 |
| `jitter_ms` | RFC 3550 到达间隔变化 |
| `pps` / `bytes_per_second` | 最近 2 秒滑动窗口速率 |
| `avg_pps` / `avg_bytes_per_second` | 会话平均速率 |
| `approx` | `true` 表示序号去重集合已达上限，丢包为近似值 |
| `instance` | 函数实例短 ID；同一会话应始终相同 |

---

## 8. 典型场景

**局域网设备 → 云端汇总**

```bash
# 中继跑在能访问 Azure 的笔记本上
python3 relay/nettool_azure_relay.py --proto udp --port 9000 --session lab-run-01
# 被测设备用 NetTool 指向笔记本 IP:9000
```

**快速冒烟（不启动 NetTool）**

```bash
curl -s -X POST "https://<HOST>/api/ingest?code=$KEY" \
  -H "Content-Type: application/json" -H "x-nettool-session: smoke" \
  -d '{"header":true,"records":[[1,0,1400],[2,0,1400],[4,0,1400]]}'
# 期望 totals.packets=3, lost=1
```

**先本地演练、不产生云端数据**

```bash
python3 relay/nettool_azure_relay.py --dry-run --proto udp --port 9000
```

---

## 9. 调优

### 9.1 延迟 vs 吞吐

服务端在整批到达后才解析，因此：

```text
测得延迟 ≈ 真实网络延迟 + 攒批等待（最多 --flush-ms）+ 上传耗时
```

- **想要更准的延迟**：`--flush-ms 50 --batch-packets 50`（请求变多）；
- **想要更高吞吐**：`--batch-bytes 4000000 --flush-ms 1000`（延迟变大）；
- 只看趋势/抖动，用默认值即可。

### 9.2 固定单实例

Flex 默认最多 100 实例且会缩到 0，相邻请求可能落到不同实例，内存统计会丢。
把实例数固定为 1：

- 门户：函数应用 → **缩放** → 最大实例数 = 1；
- 或 ARM（`functionAppConfig` 需要带完整 runtime，建议直接改门户）。

想进一步避免冷启动，可配置 1 个 **always-ready** 实例（会产生常驻费用）。
注意：实测即使 always-ready，部分 Flex 应用仍可能出现每请求约 5 秒的首字节延迟
（函数本身只执行几毫秒），这属于平台侧行为，见第 11 节。

### 9.3 服务端资源上限

| 环境变量 | 默认 | 含义 |
| --- | --- | --- |
| `NETTOOL_MAX_SESSIONS` | 20 | 保留会话数，超出淘汰最久未用 |
| `NETTOOL_SESSION_TTL_SECONDS` | 1800 | 会话空闲清理时间 |
| `NETTOOL_MAX_TRACKED_SEQS` | 200000 | 每会话去重集合上限，超出标记 `approx` |
| `NETTOOL_MAX_BODY_BYTES` | 8388608 | 单请求体上限 |
| `NETTOOL_MAX_BATCH_RECORDS` | 200000 | 单批记录数上限 |

```bash
az functionapp config appsettings set -g <RG> -n <APP> \
  --settings NETTOOL_MAX_SESSIONS=50 NETTOOL_SESSION_TTL_SECONDS=3600
```

---

## 10. 图形界面（旧方案：Static Web App）

> 第 0 节的直连容器已自带同源仪表盘，**本节仅作旧 Function App 方案参考**，不再推荐。

仓库里的 `web/` 也可以单独部署到 **Azure Static Web Apps（免费层）**：

- 会话列表 + 详情：协议/端口、包数、字节、丢包、乱序、重复、延迟、抖动、速率走势；
- 重置 / 删除会话、下载 JSON；
- 函数密钥只保存在本机浏览器（localStorage 或 sessionStorage），不写进页面或仓库。

### 10.1 一次性部署

```bash
az staticwebapp create -n <SWA_NAME> -g <RG> -l westeurope --sku Free

SWA_HOST=$(az staticwebapp show -n <SWA_NAME> -g <RG>   --query defaultHostname -o tsv)
TOKEN=$(az staticwebapp secrets list -n <SWA_NAME> -g <RG>   --query properties.apiKey -o tsv)
gh secret set AZURE_STATIC_WEB_APPS_API_TOKEN   --repo <owner>/<repo> < <(printf '%s' "$TOKEN")
```

旧方案可通过 Static Web Apps 部署 `web/`（对应工作流已移除；如需请按上文自行恢复）。
访问 `https://<SWA_HOST>`，填写**函数应用根地址**和**函数密钥**即可。

### 10.2 允许跨域

仪表盘是浏览器直接调用函数应用的 `/api/*`，需要在函数应用上允许 SWA 域名：

```bash
az functionapp cors add -g <RG> -n <APP>   --allowed-origins "https://<SWA_HOST>"
```

本地预览（可选）：

```bash
npx @azure/static-web-apps-cli start web --port 4280
# 同时把 http://localhost:4280 加入上面的 CORS 白名单
```

### 10.3 说明

- 仪表盘每 5 秒（可调）请求一次 `/api/stats?full=1`，一次拿回所有会话的完整统计；
- Flex 冷启动时首次连接可能遇到 503 或十几秒等待，重试即可；建议把最大实例数设为 1、
  并配置 1 个 always-ready 实例，否则实例轮换会导致统计清零（见第 9 节）；
- 函数应用仍受「单实例 + 内存统计」限制：重新部署/实例回收后数据清零；
- 若希望浏览器完全看不到函数密钥，可以再加一层 SWA 托管 API 做代理（当前实现是
  浏览器直接调用，密钥只留在本机浏览器）。

## 11. 排错

| 现象 | 处理 |
| --- | --- |
| `/api/health` 返回 503 `Function host is not running` | 代码没部署或宿主启动失败；看 App Insights 异常。常见根因是 zip 内 `host.json` 权限不可读（`scripts/publish.sh` 已处理） |
| 401 | 密钥缺失/错误，或 Flex 下用了 publish profile；换 `?code=` / `x-functions-key` |
| 404 + HTML | 域名或路径不对；确认用的是 `defaultHostName`，路径 `/api/ingest` |
| `400 invalid_batch` | 发送端没开测试头 → 中继加 `--no-header` |
| `413 body_too_large` | 调小 `--batch-bytes` 或调大 `NETTOOL_MAX_BODY_BYTES` |
| 每次请求 `instance` 不同、stats 查不到刚发的数据 | Flex 多实例；最大实例数设为 1 |
| 服务端统计一直是 0 | 发送端没指向中继；或 session 名用了旧的 |
| 丢包率高但中继无上传失败 | 先看中继「本地」包数：本地也丢 → 中继收包能力/系统缓冲；本地不丢而服务端丢 → 上传/解析问题 |
| `Address already in use` | 端口被占用：macOS 的 UDP 5353 是 mDNS，换端口；<1024 需要 `--sudo` |
| 延迟数值很大（数秒） | 攒批 + 平台首字节延迟；调小 `--flush-ms`，或改用本机接收端测延迟 |
| 统计突然清零 | 实例被回收/重新部署；属预期，需要持久化请接 Blob/Table |
| 每请求约 5 秒首字节 | 已观察到的 Flex 平台行为（函数执行仅 ms）；不影响功能，但限制吞吐；可开 Azure 支持工单或换计划/区域 |

---

## 12. 安全、成本与清理

- 密钥只放在环境变量 / GitHub Secrets；`local.settings.json` 已被 `.gitignore`。
- 统计是内存数据，不落盘；不要在应用里放敏感测试数据。
- Flex 按实例内存和运行时间计费；不配置 always-ready 时空闲可缩到 0。
- 不用了可以删除整组资源：

```bash
az group delete -g <RG> --yes --no-wait
```

---

## 附录 A：接口速查

| 方法 | 路径 | 鉴权 | 用途 |
| --- | --- | --- | --- |
| POST | `/api/ingest` | 函数密钥 | 上传批次（二进制 NTK1 或 JSON） |
| GET | `/api/health` | 匿名 | 探活 + 资源上限 |
| GET | `/api/stats?session=` | 函数密钥 | 会话详情；不带参数列出全部 |
| POST | `/api/reset?session=` / `?all=1` | 函数密钥 | 统计归零 |
| DELETE | `/api/stats?session=` / `?all=1` | 函数密钥 | 删除会话 |

## 附录 B：环境变量

| 变量 | 作用 |
| --- | --- |
| `NETTOOL_FUNCTION_ENDPOINT` | 中继默认上传地址 |
| `NETTOOL_FUNCTION_KEY` | 中继默认函数密钥 |
| `NETTOOL_MAX_SESSIONS` 等 | 服务端资源上限（见 9.3） |
