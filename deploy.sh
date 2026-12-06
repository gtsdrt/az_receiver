#!/usr/bin/env bash
# 一键创建并部署 NetTool Azure Function 接收端（经典消费计划 + Linux + Python）。
# 已有函数应用（尤其是 Flex Consumption）请改用 scripts/publish.sh 发布代码。
#
# 用法：
#   bash azure-receiver/deploy.sh
#   APP=my-nettool-recv RG=my-rg LOCATION=eastasia bash azure-receiver/deploy.sh
#
# 可覆盖的环境变量：
#   APP             函数应用名（全球唯一，默认随机）
#   RG              资源组（默认 nettool-rg）
#   LOCATION        区域（默认 eastasia）
#   STORAGE         存储账户名（默认由 APP 派生）
#   PYTHON_VERSION  Python 版本（默认 3.11）
#   APP_INSIGHTS    on 时创建 Application Insights（默认 off，省费用）
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"

RG="${RG:-nettool-rg}"
APP="${APP:-nettool-recv-$(date +%m%d%H%M%S)}"
LOCATION="${LOCATION:-eastasia}"
STORAGE="${STORAGE:-$(printf '%s' "$APP" | tr -d '-' | tr '[:upper:]' '[:lower:]')st}"
PYTHON_VERSION="${PYTHON_VERSION:-3.11}"
APP_INSIGHTS="${APP_INSIGHTS:-off}"

command -v az >/dev/null 2>&1 || { echo "需要 Azure CLI（az）" >&2; exit 1; }
command -v zip >/dev/null 2>&1 || { echo "需要 zip 命令" >&2; exit 1; }
az account show -o none >/dev/null 2>&1 || { echo "请先执行 az login" >&2; exit 1; }

echo "==> 资源组 ${RG}（${LOCATION}）"
az group create --name "$RG" --location "$LOCATION" -o none

echo "==> 存储账户 $STORAGE"
if ! az storage account show --name "$STORAGE" --resource-group "$RG" -o none >/dev/null 2>&1; then
  az storage account create \
    --name "$STORAGE" --resource-group "$RG" --location "$LOCATION" \
    --sku Standard_LRS --kind StorageV2 -o none
fi

echo "==> 函数应用 $APP"
if ! az functionapp show --name "$APP" --resource-group "$RG" -o none >/dev/null 2>&1; then
  create_args=(
    --name "$APP"
    --resource-group "$RG"
    --consumption-plan-location "$LOCATION"
    --runtime python
    --runtime-version "$PYTHON_VERSION"
    --functions-version 4
    --os-type Linux
    --storage-account "$STORAGE"
  )
  if [ "$APP_INSIGHTS" != "on" ]; then
    create_args+=(--disable-app-insights true)
  fi
  az functionapp create "${create_args[@]}" -o none
fi

echo "==> 启用远程构建"
az functionapp config appsettings set \
  --resource-group "$RG" --name "$APP" \
  --settings SCM_DO_BUILD_DURING_DEPLOYMENT=true -o none

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
ZIP="$TMP_DIR/nettool-func.zip"

echo "==> 打包"
(
  cd "$HERE"
  zip -qr "$ZIP" function_app.py host.json requirements.txt nettool_ingest \
    -x '*__pycache__*' '*.pyc'
)

echo "==> 部署（zip + 远程构建，约 1–3 分钟）"
az functionapp deployment source config-zip \
  --resource-group "$RG" --name "$APP" \
  --src "$ZIP" --build-remote true -o none

echo "==> 读取函数密钥"
KEY="$(az functionapp keys list \
  --resource-group "$RG" --name "$APP" \
  --query functionKeys.default -o tsv)"
BASE="https://$APP.azurewebsites.net"

cat <<EOF

==> 完成

  健康检查   $BASE/api/health
  上传地址   $BASE/api/ingest
  统计接口   $BASE/api/stats?session=<会话名>
  函数密钥   $KEY

启动中继（保持运行），然后从 NetTool 发送端向本机端口发流量：

  python3 $HERE/relay/nettool_azure_relay.py \\
    --endpoint "$BASE/api/ingest" \\
    --key "$KEY" \\
    --proto udp --port 9000 --session demo-1

查看服务端统计：

  curl -s "$BASE/api/stats?session=demo-1&code=$KEY"

实时日志：

  az webapp log tail --resource-group "$RG" --name "$APP"
EOF
