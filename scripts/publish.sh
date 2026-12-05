#!/usr/bin/env bash
# 把当前仓库打包并发布到 Azure Functions（Flex Consumption 或经典计划）。
#
# Flex Consumption 不支持 SCM 基本认证，发布配置文件（publish profile）方式会 401；
# 这里改用 Azure CLI 的 ARM Bearer token 调用 SCM 的 /api/publish，效果与
# `func azure functionapp publish` 相同。
#
# 用法：
#   bash scripts/publish.sh --app <APP> --rg <RG> [--subscription <SUB>]
#
# 前置：az login；本机有 zip、curl、python3。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
APP=""
RG=""
SUB=""

usage() {
  sed -n '2,12p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --app) APP="${2:-}"; shift 2 ;;
    --rg) RG="${2:-}"; shift 2 ;;
    --subscription|--sub) SUB="${2:-}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "未知参数：$1" >&2; usage >&2; exit 1 ;;
  esac
done

if [ -z "$APP" ] || [ -z "$RG" ]; then
  echo "缺少 --app 或 --rg" >&2
  usage >&2
  exit 1
fi
for tool in az zip curl python3; do
  command -v "$tool" >/dev/null 2>&1 || { echo "需要 $tool" >&2; exit 1; }
done
az account show -o none >/dev/null 2>&1 || { echo "请先执行 az login" >&2; exit 1; }

if [ -n "$SUB" ]; then
  SUB_ID="$SUB"
else
  SUB_ID="$(az account show --query id -o tsv)"
fi
AUTHOR="$(hostname | tr -cd 'A-Za-z0-9.-' | cut -c1-40)"
[ -n "$AUTHOR" ] || AUTHOR="publish-script"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
ZIP="$TMP_DIR/release.zip"

echo "==> 打包（确保文件对宿主可读，Flex 的包是只读挂载）"
(
  cd "$ROOT"
  chmod a+rX function_app.py host.json requirements.txt nettool_ingest
  zip -qr "$ZIP" function_app.py host.json requirements.txt nettool_ingest \
    -x '*__pycache__*' '*.pyc'
)
echo "    包大小：$(wc -c < "$ZIP") 字节"

SITE_URL="https://management.azure.com/subscriptions/$SUB_ID/resourceGroups/$RG/providers/Microsoft.Web/sites/$APP?api-version=2024-11-01"
HOST="$(az rest --method get --url "$SITE_URL" --query 'properties.defaultHostName' -o tsv)"
if [ -z "$HOST" ]; then
  echo "找不到函数应用 ${APP}（资源组 ${RG}）" >&2
  exit 1
fi
# app.azurewebsites.net -> app.scm.azurewebsites.net
# app-xxxx.westeurope-01.azurewebsites.net -> app-xxxx.scm.westeurope-01.azurewebsites.net
SCM="$(python3 -c 'import sys; first, rest = sys.argv[1].split(".", 1); print(first + ".scm." + rest)' "$HOST")"
echo "==> 目标：${APP}（${SCM}）"

if [ -n "$SUB" ]; then
  TOKEN="$(az account get-access-token --subscription "$SUB" \
    --resource https://management.azure.com/ --query accessToken -o tsv)"
else
  TOKEN="$(az account get-access-token \
    --resource https://management.azure.com/ --query accessToken -o tsv)"
fi
if [ -z "$TOKEN" ]; then
  echo "无法获取 ARM token，请重新 az login" >&2
  exit 1
fi

echo "==> 上传并触发远程构建"
RESP="$(curl -sS --max-time 180 -X POST \
  "https://$SCM/api/publish?isAsync=true&author=$AUTHOR&Deployer=publish_script&RemoteBuild=true" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/zip" \
  -H "If-Match: *" \
  --data-binary @"$ZIP" \
  -w $'\n%{http_code}')"
CODE="${RESP##*$'\n'}"
BODY="${RESP%$'\n'*}"
if [ "$CODE" != "200" ] && [ "$CODE" != "202" ]; then
  echo "发布失败（HTTP ${CODE}）：$BODY" >&2
  echo "提示：确认应用是 Flex/经典计划，且代码包内文件权限为 0644。" >&2
  exit 1
fi
DEPLOY_ID="$(printf '%s' "$BODY" | tr -d '"[:space:]')"
echo "    部署 ID：$DEPLOY_ID"

echo "==> 等待部署完成（远程构建通常 1–3 分钟）"
STATUS=""
for i in $(seq 1 90); do
  sleep 5
  curl -sS --max-time 30 "https://$SCM/api/deployments" \
    -H "Authorization: Bearer $TOKEN" -o "$TMP_DIR/deps.json" || true
  STATUS="$(python3 - "$TMP_DIR/deps.json" "$DEPLOY_ID" <<'PY'
import json
import sys

try:
    data = json.load(open(sys.argv[1]))
except Exception:
    print("pending")
    raise SystemExit
items = data if isinstance(data, list) else data.get("value", [])
item = next((x for x in items if str(x.get("id")) == sys.argv[2]), None)
if item is None:
    print("pending")
else:
    print(f"{item.get('status')} {item.get('complete')} {item.get('active')}")
PY
)"
  echo "    [$i] $STATUS"
  case "$STATUS" in
    "4 True"*|"4 true"*) echo "==> 部署成功"; break ;;
    *"True"*|*"true"*) echo "==> 部署结束（状态非成功）" >&2; exit 1 ;;
  esac
done

if [ "${STATUS%% *}" != "4" ]; then
  echo "部署未在限定时间内完成，请到门户查看部署日志。" >&2
  exit 1
fi

echo "==> 健康检查（冷启动可能较慢）"
if curl -sS --max-time 90 "https://$HOST/api/health"; then
  echo
  echo "完成：https://$HOST/api/health"
else
  echo
  echo "部署完成，但健康检查超时；稍后重试，或为 Flex 应用配置 always-ready 实例。" >&2
fi
