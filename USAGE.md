# NetTool 直连接收端 · 使用说明

本文面向实际操作：部署到 Azure Container Apps → 用 macOS 上的 NetTool 直连 →
在 Web 仪表盘看结果 → 分析带宽/延迟。设计与接口细节见 [README.md](README.md)，接手/运维见 [HANDOFF.md](HANDOFF.md)。

```text
NetTool (macOS) --TCP 直连--> Container Apps :9000（接收端）
                                    └── HTTPS  https://<FQDN>（同源仪表盘，无需密钥）
```

> Container Apps 入口只支持 TCP；UDP 需要本地运行或 Azure VM。

---

## 1. 准备

| 需要 | 说明 |
| --- | --- |
| Azure 订阅 | 已建资源组（示例 `azreceiver`，区域 `westeurope`） |
| Azure CLI | `az login`，并对该资源组有权限 |
| NetTool | 仓库根目录 `build/nettool` / `build/NetTool.app`（`make build`） |
| 本机工具 | `python3`、`git`；本机无需 Docker（镜像在 Azure 远程构建） |

```bash
az account show --query '{subscription:name,id:id}' -o table
az group show -n azreceiver --query '{name:name,location:location}' -o table
```

---

## 2. 部署

```bash
cd azure-receiver
RG=azreceiver LOCATION=westeurope bash scripts/deploy-containerapp.sh
```

脚本会：

1. 复用或创建 ACR（`nettoolacr*`），远程构建镜像（无需本机 Docker）；
2. 创建 VNet `nettool-vnet` / 子网 `aca-subnet`（委派 `Microsoft.App/environments`）；
3. 创建 **VNet 注入** 的 Container Apps 环境 `nettool-env-vnet`（首次约 5–10 分钟）；
4. 创建应用 `nettool-receiver`：HTTP 入口 + 公网附加 TCP `9000`，固定 1 副本。

完成后输出：

```text
Web 仪表盘   https://<FQDN>
NetTool TCP  <FQDN>:9000
```

**为什么要 VNet**：Azure 规定「外部附加 TCP 端口」只能用于 VNet 注入环境；
普通托管环境只允许内网附加端口。

可调环境变量：

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `RG` / `LOCATION` | `azreceiver` / `westeurope` | 资源组 / 区域 |
| `ENV_NAME` | `nettool-env-vnet` | 环境名（已存在会复用） |
| `APP_NAME` | `nettool-receiver` | 应用名 |
| `ACR_NAME` | 自动复用/生成 | 镜像仓库名 |
| `VNET_NAME` / `SUBNET_NAME` | `nettool-vnet` / `aca-subnet` | VNet / 子网 |
| `VNET_PREFIX` / `SUBNET_PREFIX` | `10.20.0.0/16` / `10.20.0.0/24` | 地址段 |
| `ENABLE_NAT` | `0` | `1` 时创建 NAT 网关（固定出网，约 $33/月） |

镜像拉取失败（出网受限）时：

```bash
ENABLE_NAT=1 RG=azreceiver LOCATION=westeurope bash scripts/deploy-containerapp.sh
```

---

## 3. 取地址并确认连通

```bash
FQDN=$(az containerapp show -n nettool-receiver -g azreceiver \
  --query properties.configuration.ingress.fqdn -o tsv)
echo "Web:  https://$FQDN"
echo "TCP:  $FQDN:9000"

curl -sS "https://$FQDN/api/health"
nc -vz "$FQDN" 9000
```

预期：

- `/api/health` 返回 `{"mode":"direct","tcp_port":9000,...}`；
- `nc` 显示 `succeeded`。

---

## 4. 用 NetTool 图形界面测试

1. `cd /Users/shuangliang/Documents/tool && make run`（或双击 `build/NetTool.app`）；
2. 进入「发送」页，按下表填写：

| 字段 | 填写 |
| --- | --- |
| 地址 | `<FQDN>` |
| 端口 | `9000` |
| 协议 | `TCP` |
| 源端口 / 绑定 | **留空** |
| 接口 | 默认 |
| 大小 | `1400`（先小包冒烟） |
| 内容 | 默认 |
| 附加测试头 | **开启**（统计依赖） |
| 应用层分段 | 关闭 |
| 允许 IP 分片 | 默认 |
| TCP_NODELAY | 开启 |
| 发送方式 | 按次数 `1000` |
| 限速 | 包/秒 `500` |

3. 点「开始发送」，发送页下方显示包数、字节、速率、错误数；
4. 打开 `https://<FQDN>` 看会话。

> 常见错误：把 9000 填到「源端口」。源端口必须留空，否则会报
> `本地端口 9000 已被其他程序占用`。

---

## 5. 用命令行测试

```bash
cd /Users/shuangliang/Documents/tool

# 冒烟：1000 × 1400B，500 包/秒
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 1400 --count 1000 --rate 500

# 带宽：64KB 大包，目标 50MB/s，发满 500MB
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 65536 --volume 500 --bandwidth 50

# 包速：64B 小包，5000 包/秒，跑 15 秒
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 64 --rate 5000 --duration 15
```

---

## 6. Web 仪表盘

打开 `https://<FQDN>`：

- 自动同源连接，**无需地址/密钥**；
- 会话列表：协议、端口、包数、字节、包/秒、丢包率、最近活动；
- 详情：去重/重复/乱序/丢包（含期望数）、延迟 min/avg/max、抖动、
  平均速率、序号范围、来源、批次；
- 速率走势图（最近 90 个采样）；
- 重置 / 删除 / 下载 JSON；
- 默认每 5 秒刷新，可切换不刷新/2s/5s/10s。

会话名 `direct-tcp-<来源IP>-<来源端口>`：同一次发送对应一个会话，
重新发送一般会得到新会话。

---

## 7. 带宽 / 延迟分析

### 7.1 公式

```text
应用层带宽 = bytes / elapsed                （Web 的 avg_bytes_per_second）
Mbps      = bytes_per_second × 8 / 1e6
包速      = packets / elapsed
平均包大小 = bytes / packets
目标达成率 = 实测带宽 / 设定带宽
```

线路开销（TCP/IP 头）：

- 1400B 负载 ≈ 2.9% 额外开销；
- 64KB 负载 < 0.1%，更接近真实带宽。

### 7.2 参考耗时（500MB = 500,000,000 B）

| 速率 | 500MB 耗时 |
| --- | --- |
| 50 Mbps | ≈ 80 s |
| 100 Mbps | ≈ 40 s |
| 500 Mbps | ≈ 8 s |
| 1 Gbps | ≈ 4 s |

### 7.3 三组对照，定位瓶颈

```bash
# A 大包：看带宽上限
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 65536 --volume 200 --bandwidth 50

# B 小包：看包速上限
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 1400 --rate 5000 --duration 15

# C 小流量：看真实 RTT（避免攒批影响）
build/nettool --send --host "$FQDN" --port 9000 \
  --proto tcp --size 64 --count 100 --rate 20
```

| 观察 | 结论 |
| --- | --- |
| A 明显高于 B | 瓶颈在包速（CPU/系统调用），增大报文或改用大包 |
| A、B 都低于本机上行 | 瓶颈在容器（1 vCPU/Python 解析）或 ACA 入口代理 |
| 发送端有「缓冲区拥塞」 | 链路/对端处理不过来，降低目标速率 |
| C 延迟与 A 的延迟差很多 | A 的延迟含服务端攒批，C 才接近 RTT |

### 7.4 延迟注意

- 服务端按批聚合：TCP 每 500 条或 0.25 秒、UDP 每 50 毫秒；
- 批量测试的延迟包含攒批排队，不代表真实 RTT；
- 跨机绝对延迟需两端 NTP 同步（macOS：`sudo sntp -sS time.apple.com`）；
- TCP 可靠传输，丢包应为 0；`lost` 非 0 多半是会话重启/序号复用。

### 7.5 容器资源（可选）

```bash
APPID=$(az containerapp show -n nettool-receiver -g azreceiver --query id -o tsv)
az monitor metrics list --resource "$APPID" \
  --metric CpuPercentage MemoryPercentage --interval PT1M -o table
```

CPU 接近 100% 时，优先增大报文、降低包速，或提高容器规格
（`deploy/containerapp.yaml` 中 `cpu/memory`）。

---

## 8. 扩展

### 8.1 增加测试端口

编辑 `deploy/containerapp.yaml`：

```yaml
additionalPortMappings:
  - external: true
    targetPort: 9000
    exposedPort: 9000
  - external: true
    targetPort: 9001
    exposedPort: 9001
```

同时让容器监听对应端口（`TCP_PORT` 只支持一个；多端口需改 `server/main.py` 启动多个监听，
或部署多个应用）。改完重跑部署脚本。

### 8.2 UDP

Container Apps 入口不支持 UDP。可选：

- 本地运行 `python3 -m server`（`UDP_PORT=9001`）；
- Azure VM 上运行同一份代码，NSG 放行 UDP 端口。

### 8.3 多副本

当前固定 1 副本以保证内存统计连续。不要随意调大 `maxReplicas`，
否则不同副本各有一份统计。

---

## 9. 排错

| 现象 | 处理 |
| --- | --- |
| 部署报 `AdditionalPortMappingsRequiresVnet` | 环境不是 VNet 注入；脚本应创建 `nettool-env-vnet`，旧环境需删除或换 `ENV_NAME` |
| 环境创建很慢/超时 | 首次 5–10 分钟属正常；失败后重跑脚本（幂等） |
| 镜像拉取失败 | 出网受限，`ENABLE_NAT=1` 重跑 |
| `nc` 9000 不通 | 查 `az containerapp show` 的 ingress 与附加端口；确认应用 Running |
| 页面 404/打不开 | 用 `https://<FQDN>`；`curl /api/health` 确认 `mode: direct` |
| 页面不更新 | 自动刷新默认 5 秒；⌘⇧R 强刷 |
| 收不到延迟 | 附加测试头必须开启 |
| 本地端口被占用 | 源端口留空 |
| 统计突然清零 | 容器重启/重新部署；内存统计会清空 |

---

## 10. 清理与成本

```bash
az containerapp delete -n nettool-receiver -g azreceiver --yes
az containerapp env delete -n nettool-env-vnet -g azreceiver --yes
az acr delete -n <ACR_NAME> -g azreceiver --yes
az group delete -n azreceiver --yes        # 整组删除
```

成本大致：Container Apps 1 vCPU/2Gi 常驻 1 副本 + ACR Basic；额外选配 NAT 网关约 $33/月。
不测时删除应用即可停止计费。

---

## 附录 A：HTTP 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/stats?session=<名>` | 会话详情 |
| GET | `/api/stats?full=1` | 全部会话完整快照 |
| POST | `/api/reset?session=<名>` / `?all=1` | 归零 |
| DELETE | `/api/stats?session=<名>` / `?all=1` | 删除 |

## 附录 B：环境变量

`HTTP_PORT=8000`、`TCP_PORT=9000`、`UDP_PORT=9001`、`WEB_DIR=/app/web`、
`NETTOOL_SESSION_PREFIX=direct`、`NETTOOL_MAX_SESSIONS=20`、
`NETTOOL_SESSION_TTL_SECONDS=1800`、`NETTOOL_MAX_TRACKED_SEQS=200000`。
