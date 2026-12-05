#!/usr/bin/env bash
# 任意端口 / 协议的测试入口：
#
#   NetTool(macOS) --TCP/UDP--> 本机中继 --HTTPS/443--> Azure Function App --> Web 仪表盘
#
# 用法（先 export 地址和密钥）：
#   export NETTOOL_FUNCTION_ENDPOINT="https://<HOST>/api/ingest"
#   export NETTOOL_FUNCTION_KEY="<KEY>"
#
#   bash scripts/relay.sh --proto tcp --port 8080 --session my-tcp-8080
#   bash scripts/relay.sh --proto udp --port 5353 --session my-udp-5353
#   bash scripts/relay.sh --proto tcp --port 53   --session dns-tcp-53 --sudo
#
# 然后让 NetTool 发往 127.0.0.1:<port>（或本机局域网 IP:<port>）。
# 端口 < 1024 需要 root：加 --sudo（会在当前终端提示输入密码）。
# 其余参数（--duration/--flush-ms/--no-header/--batch-* 等）原样透传给中继。
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PORT=""
PROTO="udp"
SESSION=""
SESSION_GIVEN=0
USE_SUDO=0
ARGS=()

usage() {
  sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'
}

while [ $# -gt 0 ]; do
  case "$1" in
    --port) PORT="${2:-}"; ARGS+=("$1" "$2"); shift 2 ;;
    --port=*) PORT="${1#*=}"; ARGS+=("$1"); shift ;;
    --proto) PROTO="${2:-}"; ARGS+=("$1" "$2"); shift 2 ;;
    --proto=*) PROTO="${1#*=}"; ARGS+=("$1"); shift ;;
    --session) SESSION="${2:-}"; SESSION_GIVEN=1; ARGS+=("$1" "$2"); shift 2 ;;
    --session=*) SESSION="${1#*=}"; SESSION_GIVEN=1; ARGS+=("$1"); shift ;;
    --sudo) USE_SUDO=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) ARGS+=("$1"); shift ;;
  esac
done

[ -n "$PORT" ] || { echo "缺少 --port" >&2; usage >&2; exit 1; }
case "$PORT" in (*[!0-9]*|'') echo "--port 必须是 1–65535 的整数" >&2; exit 1 ;; esac
if [ "$PORT" -lt 1 ] || [ "$PORT" -gt 65535 ]; then
  echo "--port 必须是 1–65535 的整数" >&2
  exit 1
fi
case "$PROTO" in
  udp|tcp) ;;
  *) echo "--proto 只能是 udp 或 tcp" >&2; exit 1 ;;
esac

if [ -z "${NETTOOL_FUNCTION_ENDPOINT:-}" ]; then
  echo "请先 export NETTOOL_FUNCTION_ENDPOINT=\"https://<HOST>/api/ingest\"" >&2
  exit 1
fi
if [ -z "${NETTOOL_FUNCTION_KEY:-}" ]; then
  echo "请先 export NETTOOL_FUNCTION_KEY=\"<函数密钥>\"" >&2
  exit 1
fi
command -v python3 >/dev/null 2>&1 || { echo "需要 python3" >&2; exit 1; }

# 未指定会话名时默认带协议/端口/时间，避免复用时序号从 1 重来影响丢包统计
if [ "$SESSION_GIVEN" -eq 0 ]; then
  SESSION="relay-${PROTO}-${PORT}-$(date +%H%M%S)"
  ARGS+=(--session "$SESSION")
fi

if [ "$PORT" -lt 1024 ] && [ "$(id -u)" -ne 0 ]; then
  if [ "$USE_SUDO" -eq 1 ]; then
    echo "==> 端口 $PORT < 1024，使用 sudo 运行" >&2
    exec sudo env \
      NETTOOL_FUNCTION_ENDPOINT="$NETTOOL_FUNCTION_ENDPOINT" \
      NETTOOL_FUNCTION_KEY="$NETTOOL_FUNCTION_KEY" \
      "$0" "${ARGS[@]}"
  fi
  cat >&2 <<EOF
端口 $PORT < 1024，需要 root 权限。两种做法：

  1) 加 --sudo（在当前终端会提示输入密码）：
     bash scripts/relay.sh --proto $PROTO --port $PORT --session $SESSION --sudo

  2) 直接 sudo，并显式传环境变量：
     sudo env NETTOOL_FUNCTION_ENDPOINT="\$NETTOOL_FUNCTION_ENDPOINT" \\
       NETTOOL_FUNCTION_KEY="\$NETTOOL_FUNCTION_KEY" \\
       python3 relay/nettool_azure_relay.py --proto $PROTO --port $PORT --session $SESSION

EOF
  exit 1
fi

echo "==> 中继监听 $PROTO/$PORT → $NETTOOL_FUNCTION_ENDPOINT"
echo "==> 会话 ${SESSION}；NetTool 请发往 127.0.0.1:${PORT}（或本机局域网 IP:${PORT}）"
exec python3 "$ROOT/relay/nettool_azure_relay.py" "${ARGS[@]}"
