"""NetTool 直连接收端（Container Apps / 本地通用）。

一个进程同时提供：

* TCP 监听（默认 9000）：直接接收 NetTool 的 TCP 测试流量（NTK1 测试头），
  不再需要本机中继；
* UDP 监听（默认 9001）：本地/UDP 场景使用（Azure Container Apps 入口不支持 UDP）；
* HTTP 服务（默认 8000）：/api/health、/api/stats、/api/reset、/api/stats 删除，
  以及 `web/` 静态仪表盘。

统计复用 `nettool_ingest`，与 Function App 版本口径一致。

环境变量：
  HTTP_PORT / TCP_PORT / UDP_PORT（0 表示关闭）
  WEB_DIR            静态文件目录（默认仓库 web/）
  NETTOOL_SESSION_PREFIX  会话名前缀（默认 direct）
  NETTOOL_MAX_SESSIONS / NETTOOL_SESSION_TTL_SECONDS / ...  见 StoreConfig
"""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import socketserver
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, List, Optional

from nettool_ingest.api import (
    handle_delete,
    handle_health,
    handle_reset,
    handle_stats,
)
from nettool_ingest.protocol import (
    HEADER_SIZE,
    HEADER_STRUCT,
    MAGIC,
    MAX_RECORD_SIZE,
    ParsedBatch,
    Record,
)
from nettool_ingest.stats import SessionStore, StoreConfig

LOGGER = logging.getLogger("nettool.direct")

ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = Path(os.environ.get("WEB_DIR", str(ROOT / "web"))).resolve()

HTTP_PORT = int(os.environ.get("HTTP_PORT", "8000"))
TCP_PORT = int(os.environ.get("TCP_PORT", "9000"))
UDP_PORT = int(os.environ.get("UDP_PORT", "9001"))
BIND = os.environ.get("BIND", "0.0.0.0")
SESSION_PREFIX = os.environ.get("NETTOOL_SESSION_PREFIX", "direct")

STORE = SessionStore(StoreConfig.from_env())

BATCH_RECORDS = 500
FLUSH_SECONDS = 0.25
UDP_FLUSH_SECONDS = 0.05


# --------------------------------------------------------------------------- #
# 统计写入
# --------------------------------------------------------------------------- #

def session_for(proto: str, peer: str) -> str:
    host, _, port = peer.rpartition(":")
    safe = (host or peer).replace(":", "-")  # IPv6 里的冒号
    return f"{SESSION_PREFIX}-{proto}-{safe}-{port or 'x'}"


class BatchCollector:
    """按连接/来源攒批，减少每次 ingest 的开销。"""

    def __init__(self, session: str, proto: str, peer: str, port: int) -> None:
        self.session = session
        self.proto = proto
        self.peer = peer
        self.port = port
        self.records: List[Record] = []
        self.bytes = 0
        self.last_flush = time.monotonic()

    def add(self, record: Record) -> None:
        self.records.append(record)
        self.bytes += record.size
        if len(self.records) >= BATCH_RECORDS:
            self.flush()

    def maybe_flush(self) -> None:
        if self.records and time.monotonic() - self.last_flush >= FLUSH_SECONDS:
            self.flush()

    def flush(self) -> None:
        if not self.records:
            return
        parsed = ParsedBatch(
            header=True,
            records=self.records,
            packets=len(self.records),
            bytes=self.bytes,
        )
        try:
            STORE.ingest(
                self.session,
                parsed,
                proto=self.proto,
                peer=self.peer,
                port=self.port,
            )
        finally:
            self.records = []
            self.bytes = 0
            self.last_flush = time.monotonic()


def parse_record(buffer: bytearray) -> Optional[tuple[Record, int]]:
    """从缓冲区头部解析一条 NTK1 记录，返回 (record, 消费字节数)。"""
    if len(buffer) < HEADER_SIZE:
        return None
    magic, seq, sent_ns, declared = HEADER_STRUCT.unpack_from(buffer, 0)
    if magic != MAGIC or declared < HEADER_SIZE or declared > MAX_RECORD_SIZE:
        return None
    if len(buffer) < declared:
        return None
    record = Record(seq=seq, sent_ns=sent_ns, size=declared)
    return record, declared


# --------------------------------------------------------------------------- #
# TCP / UDP 监听
# --------------------------------------------------------------------------- #

class TCPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        peer = f"{self.client_address[0]}:{self.client_address[1]}"
        session = session_for("tcp", peer)
        collector = BatchCollector(session, "tcp", peer, TCP_PORT)
        buffer = bytearray()
        LOGGER.info("TCP 连接来自 %s → 会话 %s", peer, session)

        self.request.settimeout(FLUSH_SECONDS)
        try:
            while True:
                try:
                    chunk = self.request.recv(1 << 20)
                except socket.timeout:
                    collector.maybe_flush()
                    continue
                if not chunk:
                    break
                buffer += chunk
                while True:
                    parsed = parse_record(buffer)
                    if parsed is None:
                        break
                    record, used = parsed
                    collector.add(record)
                    del buffer[:used]
                # 头部损坏：丢弃剩余数据并结束连接
                if len(buffer) >= HEADER_SIZE:
                    magic = HEADER_STRUCT.unpack_from(buffer, 0)[0]
                    if magic != MAGIC:
                        LOGGER.warning("TCP 会话 %s 出现非 NTK1 数据，结束连接", session)
                        break
                collector.maybe_flush()
        except OSError as error:
            LOGGER.warning("TCP 会话 %s 异常：%s", session, error)
        finally:
            collector.flush()
            LOGGER.info("TCP 连接关闭 %s（会话 %s）", peer, session)


UDP_COLLECTORS: dict = {}
UDP_LOCK = threading.Lock()


def udp_collector(peer: str) -> BatchCollector:
    with UDP_LOCK:
        collector = UDP_COLLECTORS.get(peer)
        if collector is None:
            collector = BatchCollector(session_for("udp", peer), "udp", peer, UDP_PORT)
            UDP_COLLECTORS[peer] = collector
        return collector


class UDPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        data, _sock = self.request
        peer = f"{self.client_address[0]}:{self.client_address[1]}"
        parsed = parse_record(bytearray(data))
        if parsed is None:
            LOGGER.warning("UDP 报文来自 %s 不是合法 NTK1（%d 字节），忽略", peer, len(data))
            return
        record, _used = parsed
        udp_collector(peer).add(record)


def udp_flusher(stop: threading.Event) -> None:
    while not stop.wait(UDP_FLUSH_SECONDS):
        with UDP_LOCK:
            collectors = list(UDP_COLLECTORS.items())
        for peer, collector in collectors:
            collector.flush()
            if not collector.records and time.monotonic() - collector.last_flush > 60:
                with UDP_LOCK:
                    UDP_COLLECTORS.pop(peer, None)


class ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64


class ThreadingUDPServer(socketserver.ThreadingUDPServer):
    allow_reuse_address = True
    daemon_threads = True


# --------------------------------------------------------------------------- #
# HTTP API + 静态仪表盘
# --------------------------------------------------------------------------- #

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}


class HttpHandler(BaseHTTPRequestHandler):
    server_version = "NetToolReceiver/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args: Any) -> None:
        LOGGER.debug("HTTP %s", fmt % args)

    # ---- 工具 ----

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _query(self) -> dict:
        parsed = urllib.parse.urlparse(self.path)
        return {key: values[-1] for key, values in urllib.parse.parse_qs(parsed.query).items()}

    def _path(self) -> str:
        return urllib.parse.urlparse(self.path).path

    def _static(self) -> None:
        rel = self._path().lstrip("/") or "index.html"
        target = (WEB_DIR / rel).resolve()
        if not str(target).startswith(str(WEB_DIR)):
            self._json(404, {"ok": False, "error": "not_found"})
            return
        if target.is_dir():
            target = target / "index.html"
        if not target.is_file():
            self._json(404, {"ok": False, "error": "not_found"})
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(data)

    # ---- 路由 ----

    def do_GET(self) -> None:  # noqa: N802
        path = self._path()
        if path == "/api/health":
            status, payload = handle_health(STORE)
            payload = {"mode": "direct", "tcp_port": TCP_PORT, "udp_port": UDP_PORT, **payload}
            self._json(status, payload)
            return
        if path == "/api/stats":
            query = self._query()
            status, payload = handle_stats(
                STORE,
                session=query.get("session"),
                full=query.get("full") in ("1", "true", "yes"),
            )
            self._json(status, payload)
            return
        self._static()

    def do_POST(self) -> None:  # noqa: N802
        path = self._path()
        query = self._query()
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        if path == "/api/reset":
            status, payload = handle_reset(
                STORE,
                session=query.get("session"),
                reset_all=query.get("all") in ("1", "true", "yes"),
            )
            self._json(status, payload)
            return
        self._json(404, {"ok": False, "error": "not_found"})

    def do_DELETE(self) -> None:  # noqa: N802
        path = self._path()
        query = self._query()
        if path == "/api/stats":
            status, payload = handle_delete(
                STORE,
                session=query.get("session"),
                delete_all=query.get("all") in ("1", "true", "yes"),
            )
            self._json(status, payload)
            return
        self._json(404, {"ok": False, "error": "not_found"})


class ThreadingHTTPServerX(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


# --------------------------------------------------------------------------- #
# 启动
# --------------------------------------------------------------------------- #

def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not WEB_DIR.is_dir():
        LOGGER.error("找不到静态目录 %s", WEB_DIR)
        return 1

    servers: List[Any] = []
    threads: List[threading.Thread] = []

    if TCP_PORT:
        tcp = ThreadingTCPServer((BIND, TCP_PORT), TCPHandler)
        servers.append(tcp)
        threads.append(threading.Thread(target=tcp.serve_forever, name="tcp", daemon=True))
    stop = threading.Event()
    if UDP_PORT:
        udp = ThreadingUDPServer((BIND, UDP_PORT), UDPHandler)
        servers.append(udp)
        threads.append(threading.Thread(target=udp.serve_forever, name="udp", daemon=True))
        threads.append(threading.Thread(target=udp_flusher, args=(stop,), name="udp-flush", daemon=True))

    httpd = ThreadingHTTPServerX((BIND, HTTP_PORT), HttpHandler)
    servers.append(httpd)

    for thread in threads:
        thread.start()

    LOGGER.info("直连接收端已启动：TCP %s:%s，UDP %s:%s，Web http://%s:%s",
                BIND, TCP_PORT or "off", BIND, UDP_PORT or "off", BIND, HTTP_PORT)

    def shutdown(_signum: int, _frame: Any) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    serve = threading.Thread(target=httpd.serve_forever, name="http", daemon=True)
    serve.start()

    stop.wait()
    LOGGER.info("正在停止…")
    for server in servers:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
