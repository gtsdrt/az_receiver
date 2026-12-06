#!/usr/bin/env bash
# 把直连接收端部署到 Azure Container Apps（HTTP 入口 + 附加 TCP 端口）。
#
#   bash scripts/deploy-containerapp.sh
#   RG=azreceiver LOCATION=westeurope APP_NAME=nettool-receiver bash scripts/deploy-containerapp.sh
#
# 前置：az login；az CLI 已安装 containerapp 扩展（脚本会自动装）。
# 产出：
#   Web 仪表盘   https://<FQDN>
#   NetTool TCP  <FQDN>:9000
#
# 注意：Container Apps 入口支持 TCP，不支持 UDP（UDP 需要 Azure VM）。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RG="${RG:-azreceiver}"
LOCATION="${LOCATION:-westeurope}"
ENV_NAME="${ENV_NAME:-nettool-env}"
APP_NAME="${APP_NAME:-nettool-receiver}"
ACR_NAME="${ACR_NAME:-nettoolacr$(date +%m%d%H%M)}"
IMAGE_TAG="${IMAGE_TAG:-v1}"

command -v az >/dev/null 2>&1 || { echo "需要 Azure CLI" >&2; exit 1; }
az account show -o none >/dev/null 2>&1 || { echo "请先 az login" >&2; exit 1; }

echo "==> 安装/更新 containerapp 扩展"
az extension add --name containerapp --upgrade --yes >/dev/null

echo "==> 资源组 ${RG}（${LOCATION}）"
az group create --name "$RG" --location "$LOCATION" -o none

echo "==> Azure Container Registry $ACR_NAME"
if ! az acr show --name "$ACR_NAME" --resource-group "$RG" -o none >/dev/null 2>&1; then
  az acr create --name "$ACR_NAME" --resource-group "$RG" --location "$LOCATION" \
    --sku Basic --admin-enabled true -o none
fi

echo "==> 构建镜像（远程构建，无需本机 Docker）"
az acr build --registry "$ACR_NAME" --image "nettool-receiver:${IMAGE_TAG}" \
  --file "$ROOT/Dockerfile" "$ROOT" -o none

echo "==> Container Apps 环境 $ENV_NAME"
if ! az containerapp env show --name "$ENV_NAME" --resource-group "$RG" -o none >/dev/null 2>&1; then
  az containerapp env create --name "$ENV_NAME" --resource-group "$RG" \
    --location "$LOCATION" --logs-destination none -o none
fi
ENV_ID="$(az containerapp env show --name "$ENV_NAME" --resource-group "$RG" --query id -o tsv)"

ACR_SERVER="$ACR_NAME.azurecr.io"
ACR_USER="$(az acr credential show --name "$ACR_NAME" --query username -o tsv)"
ACR_PASS="$(az acr credential show --name "$ACR_NAME" --query 'passwords[0].value' -o tsv)"
IMAGE="$ACR_SERVER/nettool-receiver:${IMAGE_TAG}"

TMP_YAML="$(mktemp)"
chmod 600 "$TMP_YAML"
trap 'rm -f "$TMP_YAML"' EXIT

python3 - "$ROOT/deploy/containerapp.yaml" "$TMP_YAML" \
  "$LOCATION" "$APP_NAME" "$ENV_ID" "$ACR_PASS" "$ACR_SERVER" "$ACR_USER" "$IMAGE" <<'PY'
import pathlib
import sys

src, dst, location, name, env_id, acr_pass, acr_server, acr_user, image = sys.argv[1:]
text = pathlib.Path(src).read_text()
text = (text
        .replace("__LOCATION__", location)
        .replace("__APP_NAME__", name)
        .replace("__ENV_ID__", env_id)
        .replace("__ACR_PASSWORD__", acr_pass)
        .replace("__ACR_SERVER__", acr_server)
        .replace("__ACR_USERNAME__", acr_user)
        .replace("__IMAGE__", image))
pathlib.Path(dst).write_text(text)
PY

echo "==> 创建/更新 Container App $APP_NAME"
if az containerapp show --name "$APP_NAME" --resource-group "$RG" -o none >/dev/null 2>&1; then
  az containerapp update --name "$APP_NAME" --resource-group "$RG" --yaml "$TMP_YAML" -o none
else
  az containerapp create --name "$APP_NAME" --resource-group "$RG" --yaml "$TMP_YAML" -o none
fi

FQDN="$(az containerapp show --name "$APP_NAME" --resource-group "$RG" \
  --query properties.configuration.ingress.fqdn -o tsv)"

cat <<EOF

==> 完成

  Web 仪表盘   https://$FQDN
  NetTool TCP  $FQDN:9000        （NetTool 直接填这个地址和端口）

  NetTool 示例：
    build/nettool --send --host $FQDN --port 9000 \\
      --proto tcp --size 1400 --count 1000

  注意：
  - 附加 TCP 端口是公网可访问的，测试完可删除应用；
  - Container Apps 入口不支持 UDP；UDP 请用 Azure VM；
  - 统计在容器内存中，重启/重新部署会清零；已固定 1 副本。

删除本次资源：
  az containerapp delete --name $APP_NAME --resource-group $RG --yes
  az containerapp env delete --name $ENV_NAME --resource-group $RG --yes
  az acr delete --name $ACR_NAME --resource-group $RG --yes
EOF
