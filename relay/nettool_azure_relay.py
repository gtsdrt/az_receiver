#!/usr/bin/env python3
"""NetTool → Azure Function 中继。

Azure Functions 只提供 HTTP 触发器，不能监听任意 UDP/TCP 端口，而 NetTool
发送的是裸 TCP/UDP 报文。本脚本补上这一段：

    NetTool (GUI / CLI)  --UDP/TCP-->  本脚本  --HTTPS POST-->  Azure Function

它像 NetTool 的接收页 / ``peer_receiver.py`` 一样监听端口，把收到的测试记录
按批次打包成 ``application/octet-stream`` 上传，并在终端实时打印服务端汇总
（丢包、乱序、延迟、抖动）。

用法::

    # 监听 UDP 9000，转发到 Azure
    python3 nettool_azure_relay.py \\
        --endpoint https://<app>.azurewebsites.net/api/ingest \\
        --key <function-key> --session demo-1 --proto udp --port 9000

    # 仅本地统计、不上传（联调用）
    python3 nettool_azure_relay.py --dry-run --proto udp --port 9000

依赖：仅 Python 3 标准库。
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple

MAGIC = 0x4E544B31  # "NTK1"
HEADER_SIZE = 20
HEADER = struct.Struct(">IIQI")
MAX_DECLARED = 16 * 1024 * 1024
CLIENT_NAME = "nettool-relay/1.0"

# Azure Functions HTTP 触发器默认请求体上限 100 MB；这里默认 4 MB，
# 既保证批次足够大（减少请求数），又留足余量。
DEFAULT_BATCH_BYTES = 4_000_000


class UploadError(Exception):
    """一次上传失败（可重试）。"""


class FatalUploadError(UploadError):
    """认证/路由错误，重试没有意义。"""


def _now() -> float:
    return time.monotonic()


def _human_bytes(value: float) -> str:
    units = ["B", "KB", "MB", "GB", "TB"]
    index = 0
    while value >= 1000 and index < len(units) - 1:
        value /= 1000.0
        index += 1
    if index == 0:
        return f"{int(value)} {units[index]}"
    return f"{value:.2f} {units[index]}"


def _mbps(bytes_per_second: float) -> str:
    return f"{bytes_per_second * 8 / 1e6:.1f} Mbps"


def describe_peer(peer: Any) -> str:
    if isinstance(peer, tuple) and len(peer) >= 2:
        return f"{peer[0]}:{peer[1]}"
    return str(peer)


@dataclass
class LocalStats:
    packets: int = 0
    bytes: int = 0
    invalid: int = 0
    start: float = field(default_factory=_now)
    last_report: float = field(default_factory=_now)
    last_packets: int = 0
    last_bytes: int = 0
    batches_sent: int = 0
    batches_failed: int = 0
    upload_errors: int = 0
    uploaded_bytes: int = 0

    def add(self, packets: int, size: int) -> None:
        self.packets += packets
        self.bytes += size


class BatchBuffer:
    """组装一个上传批次。"""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.body = bytearray()
        self.packets = 0
        self.bytes = 0
        self.peers: set = set()
        self.started = _now()

    @property
    def empty(self) -> bool:
        return self.packets == 0

    def add(self, record: bytes, peer: Optional[str]) -> None:
        self.body += record
        self.packets += 1
        self.bytes += len(record)
        if peer:
            self.peers.add(peer)

    def add_headerless(self, chunk: bytes, peer: Optional[str]) -> None:
        self.body += chunk
        self.packets += 1
        self.bytes += len(chunk)
        if peer:
            self.peers.add(peer)


class Uploader:
    """把批次 POST 到 Azure Function。"""

    def __init__(
        self,
        url: str,
        key: Optional[str],
        timeout: float = 10.0,
        retries: int = 3,
        dry_run: bool = False,
    ) -> None:
        self.url = _normalize_endpoint(url) if url else ""
        self.key = key
        self.timeout = timeout
        self.retries = max(0, retries)
        self.dry_run = dry_run

    def post(
        self,
        body: bytes,
        *,
        session: str,
        proto: str,
        batch_id: int,
        peer: str,
        header: bool,
        packets: int,
        port: int,
    ) -> Optional[Dict[str, Any]]:
        if self.dry_run:
            return None

        headers = {
            "Content-Type": "application/octet-stream",
            "x-nettool-session": session,
            "x-nettool-proto": proto,
            "x-nettool-batch": str(batch_id),
            "x-nettool-peer": peer or "",
            "x-nettool-header": "1" if header else "0",
            "x-nettool-packets": str(packets),
            "x-nettool-client": CLIENT_NAME,
            "x-nettool-port": str(port),
        }
        if self.key:
            headers["x-functions-key"] = self.key

        attempt = 0
        while True:
            attempt += 1
            try:
                request = urllib.request.Request(
                    self.url, data=body, headers=headers, method="POST"
                )
                with urllib.request.urlopen(request, timeout=self.timeout) as response:
                    raw = response.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
            except urllib.error.HTTPError as error:
                detail = _read_error_body(error)
                if error.code in (401, 403, 404):
                    raise FatalUploadError(
                        f"HTTP {error.code}：{detail}。请检查 --endpoint 与函数密钥"
                    ) from None
                if not _retryable(error.code) or attempt > self.retries:
                    raise UploadError(f"HTTP {error.code}：{detail}") from None
            except (urllib.error.URLError, TimeoutError, OSError) as error:
                if attempt > self.retries:
                    reason = getattr(error, "reason", error)
                    raise UploadError(f"网络错误：{reason}") from None
            except json.JSONDecodeError:
                # 服务端返回了非 JSON（例如网关错误页），按可重试处理
                if attempt > self.retries:
                    raise UploadError("服务端返回了非 JSON 响应") from None

            time.sleep(min(0.3 * (2 ** (attempt - 1)), 3.0))


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500


def _read_error_body(error: urllib.error.HTTPError) -> str:
    try:
        raw = error.read().decode("utf-8", "replace")
    except Exception:
        return error.reason or ""
    try:
        payload = json.loads(raw)
        return payload.get("message") or payload.get("error") or raw[:300]
    except json.JSONDecodeError:
        return raw[:300] or str(error.reason or "")


def _normalize_endpoint(url: str) -> str:
    """允许只填函数应用根地址，自动补 /api/ingest。"""

    parsed = urllib.parse.urlsplit(url)
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"--endpoint 不是合法 URL：{url}")
    path = parsed.path or ""
    if path in ("", "/"):
        path = "/api/ingest"
    return urllib.parse.urlunsplit(
        (parsed.scheme, parsed.netloc, path, parsed.query, parsed.fragment)
    )


@dataclass
class RelayConfig:
    endpoint: str
    key: Optional[str]
    session: str
    proto: str
    bind: str
    port: int
    duration: float
    no_header: bool
    batch_packets: int
    batch_bytes: int
    flush_seconds: float
    timeout: float
    retries: int
    dry_run: bool
    quiet: bool


class Relay:
    def __init__(self, config: RelayConfig) -> None:
        self.config = config
        self.stats = LocalStats()
        self.batch = BatchBuffer()
        self.batch_id = 1
        self.uploader = Uploader(
            config.endpoint,
            config.key,
            timeout=config.timeout,
            retries=config.retries,
            dry_run=config.dry_run,
        )
        self.last_totals: Optional[Dict[str, Any]] = None
        self.last_batch_info: Optional[Dict[str, Any]] = None
        self._invalid_warned = 0
        self._stopped = False
        self._tcp_buffer = bytearray()

    # MARK: - 接收

    def handle_datagram(self, data: bytes, peer: str) -> None:
        if self.config.no_header:
            self.batch.add_headerless(data, peer)
            self.stats.add(1, len(data))
            return

        header = self._parse_header(data, peer)
        if header is None:
            self.stats.invalid += 1
            return
        self.batch.add(data, peer)
        self.stats.add(1, len(data))

    def handle_stream_chunk(self, chunk: bytes, peer: str) -> None:
        if self.config.no_header:
            # 纯字节流没有记录边界：与 peer_receiver.py 一致，按读取到的块计数
            self.batch.add_headerless(chunk, peer)
            self.stats.add(1, len(chunk))
            return

        self._tcp_buffer += chunk
        while len(self._tcp_buffer) >= HEADER_SIZE:
            header = self._parse_header(self._tcp_buffer, peer, streaming=True)
            if header is None:
                self.stats.invalid += 1
                self._tcp_buffer.clear()
                return
            declared = header[2]
            if len(self._tcp_buffer) < declared:
                return
            record = bytes(self._tcp_buffer[:declared])
            del self._tcp_buffer[:declared]
            self.batch.add(record, peer)
            self.stats.add(1, len(record))

    def _parse_header(
        self, data: bytes, peer: str, streaming: bool = False
    ) -> Optional[Tuple[int, int, int]]:
        if len(data) < HEADER_SIZE:
            self._warn_invalid(f"报文 {len(data)} 字节不足 20 字节测试头，来自 {peer}")
            return None
        magic, seq, sent_ns, declared = HEADER.unpack_from(data, 0)
        if magic != MAGIC:
            self._warn_invalid(
                f"非 NetTool 报文，来自 {peer}"
                "（如果发送端用了 --no-header，中继也要加 --no-header）"
            )
            return None
        if declared < HEADER_SIZE or declared > MAX_DECLARED:
            self._warn_invalid(f"非法声明长度 {declared}，来自 {peer}")
            return None
        if not streaming and declared != len(data):
            # UDP 数据报长度是权威的；声明长度不一致会让服务端无法切分批次
            self._warn_invalid(
                f"声明长度 {declared} 与实际 {len(data)} 字节不一致，来自 {peer}"
            )
            return None
        return seq, sent_ns, declared

    def _warn_invalid(self, message: str) -> None:
        if self._invalid_warned < 5:
            self._invalid_warned += 1
            print(f"忽略：{message}", file=sys.stderr, flush=True)

    # MARK: - 上传

    def maybe_flush(self, force: bool = False) -> None:
        if self.batch.empty:
            return
        elapsed = _now() - self.batch.started
        if (
            force
            or self.batch.packets >= self.config.batch_packets
            or self.batch.bytes >= self.config.batch_bytes
            or elapsed >= self.config.flush_seconds
        ):
            self.flush()

    def flush(self) -> None:
        if self.batch.empty:
            return
        batch = self.batch
        peer = sorted(batch.peers)[0] if batch.peers else ""
        header = not self.config.no_header

        try:
            ack = self.uploader.post(
                bytes(batch.body),
                session=self.config.session,
                proto=self.config.proto,
                batch_id=self.batch_id,
                peer=peer,
                header=header,
                packets=batch.packets,
                port=self.config.port,
            )
        except FatalUploadError as error:
            # 重试无意义的错误：丢弃本批并停下，避免无谓地继续监听
            self.stats.batches_failed += 1
            self.stats.upload_errors += 1
            dropped = batch.packets
            self.batch_id += 1
            batch.reset()
            print(
                f"\n致命上传错误（已丢弃 {dropped} 包）：{error}",
                file=sys.stderr,
                flush=True,
            )
            self._stopped = True
            return
        except UploadError as error:
            self.stats.batches_failed += 1
            self.stats.upload_errors += 1
            # 重试用尽，丢弃该批次并推进 batch_id，避免下一批被服务端当作重复批次
            dropped = batch.packets
            self.batch_id += 1
            batch.reset()
            print(
                f"\n批次上传失败（已丢弃 {dropped} 包）：{error}",
                file=sys.stderr,
                flush=True,
            )
            return

        if not self.config.dry_run:
            self.stats.batches_sent += 1
            self.stats.uploaded_bytes += batch.bytes
        if ack:
            if ack.get("totals"):
                self.last_totals = ack["totals"]
            self.last_batch_info = ack.get("batch")
        self.batch_id += 1
        batch.reset()

    # MARK: - 主循环

    def run(self) -> int:
        if self.config.proto == "tcp":
            return self.run_tcp()
        return self.run_udp()

    def run_udp(self) -> int:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 8 * 1024 * 1024)
        except OSError:
            pass
        try:
            sock.bind((self.config.bind, self.config.port))
        except OSError as error:
            sock.close()
            print(
                f"无法监听 UDP {self.config.bind}:{self.config.port}：{error}",
                file=sys.stderr,
                flush=True,
            )
            return 1
        timeout = max(0.05, min(0.2, self.config.flush_seconds))
        sock.settimeout(timeout)

        print(
            f"监听 UDP {self.config.bind}:{self.config.port} → "
            f"{self.uploader.url}"
            + ("  [dry-run，不上传]" if self.config.dry_run else "")
            + ("  [无测试头]" if self.config.no_header else ""),
            flush=True,
        )
        print(f"会话 {self.config.session}（Ctrl-C 结束并打印汇总）", flush=True)

        deadline = _now() + self.config.duration if self.config.duration > 0 else None
        try:
            while not self._stopped:
                if deadline is not None and _now() >= deadline:
                    break
                try:
                    data, peer = sock.recvfrom(65535)
                except socket.timeout:
                    self.maybe_flush()
                    self.report()
                    continue
                self.handle_datagram(data, describe_peer(peer))
                self.maybe_flush()
                self.report()
        except KeyboardInterrupt:
            print("\n收到 Ctrl-C，停止监听", flush=True)
        finally:
            self.maybe_flush(force=True)
            sock.close()
            self.summary()
        return 0 if not self._stopped else 2

    def run_tcp(self) -> int:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((self.config.bind, self.config.port))
            listener.listen(4)
        except OSError as error:
            listener.close()
            print(
                f"无法监听 TCP {self.config.bind}:{self.config.port}：{error}",
                file=sys.stderr,
                flush=True,
            )
            return 1
        timeout = max(0.05, min(0.2, self.config.flush_seconds))
        listener.settimeout(timeout)

        print(
            f"监听 TCP {self.config.bind}:{self.config.port} → "
            f"{self.uploader.url}"
            + ("  [dry-run，不上传]" if self.config.dry_run else "")
            + ("  [无测试头]" if self.config.no_header else ""),
            flush=True,
        )
        print(f"会话 {self.config.session}（Ctrl-C 结束并打印汇总）", flush=True)

        deadline = _now() + self.config.duration if self.config.duration > 0 else None
        try:
            while not self._stopped:
                if deadline is not None and _now() >= deadline:
                    break
                try:
                    conn, peer = listener.accept()
                except socket.timeout:
                    self.maybe_flush()
                    self.report()
                    continue

                peer_text = describe_peer(peer)
                print(f"连接来自 {peer_text}", flush=True)
                conn.settimeout(timeout)
                self._tcp_buffer = bytearray()
                try:
                    while not self._stopped:
                        if deadline is not None and _now() >= deadline:
                            break
                        try:
                            chunk = conn.recv(1 << 20)
                        except socket.timeout:
                            self.maybe_flush()
                            self.report()
                            continue
                        if not chunk:
                            break
                        self.handle_stream_chunk(chunk, peer_text)
                        self.maybe_flush()
                        self.report()
                finally:
                    conn.close()
                    if self._tcp_buffer and not self.config.no_header:
                        self.stats.invalid += 1
                        self._warn_invalid(
                            f"连接结束时残留 {len(self._tcp_buffer)} 字节不完整记录"
                            "（声明长度与实际数据不符，或对端中途断开）"
                        )
                    self._tcp_buffer = bytearray()
                    self.maybe_flush(force=True)
                    print("连接关闭", flush=True)
        except KeyboardInterrupt:
            print("\n收到 Ctrl-C，停止监听", flush=True)
        finally:
            self.maybe_flush(force=True)
            listener.close()
            self.summary()
        return 0 if not self._stopped else 2

    # MARK: - 输出

    def report(self) -> None:
        now = _now()
        if now - self.stats.last_report < 1.0:
            return
        delta = now - self.stats.last_report
        pps = (self.stats.packets - self.stats.last_packets) / delta
        bps = (self.stats.bytes - self.stats.last_bytes) / delta
        self.stats.last_report = now
        self.stats.last_packets = self.stats.packets
        self.stats.last_bytes = self.stats.bytes
        if self.config.quiet:
            return

        line = (
            f"[{now - self.stats.start:6.1f}s] 本地 {self.stats.packets:,} 包  "
            f"{_human_bytes(self.stats.bytes)}  {pps:,.0f} 包/s  {_mbps(bps)}"
        )
        if self.stats.invalid:
            line += f"  非法 {self.stats.invalid}"
        if self.last_totals:
            line += self._server_suffix(self.last_totals)
        print(line, flush=True)

    def _server_suffix(self, totals: Dict[str, Any]) -> str:
        suffix = (
            f"  | 服务端 丢失 {totals.get('lost', 0):,}"
            f" ({totals.get('loss_rate', 0) * 100:.2f}%)"
            f"  乱序 {totals.get('out_of_order', 0):,}"
            f"  重复 {totals.get('duplicates', 0):,}"
        )
        latency = totals.get("latency_ms")
        if latency:
            suffix += (
                f"  延迟 {latency['min_ms']:.3f}/"
                f"{latency['avg_ms']:.3f}/{latency['max_ms']:.3f} ms"
            )
        if totals.get("jitter_ms") is not None:
            suffix += f"  抖动 {totals['jitter_ms']:.3f} ms"
        if totals.get("approx"):
            suffix += "  [近似统计]"
        return suffix

    def summary(self) -> None:
        elapsed = max(_now() - self.stats.start, 0.001)
        print(
            f"结束：本地 {self.stats.packets:,} 包 / {_human_bytes(self.stats.bytes)} / "
            f"{elapsed:.2f}s → {self.stats.packets / elapsed:,.0f} 包/s, "
            f"{_mbps(self.stats.bytes / elapsed)}"
            + (f"，非法 {self.stats.invalid}" if self.stats.invalid else "")
            + f"，上传 {self.stats.batches_sent} 批"
            + (
                f" / {_human_bytes(self.stats.uploaded_bytes)}"
                f"（{_human_bytes(self.stats.uploaded_bytes / elapsed)}/s）"
                if self.stats.batches_sent
                else ""
            )
            + (f"，失败 {self.stats.batches_failed} 批" if self.stats.batches_failed else ""),
            flush=True,
        )
        if self.last_totals:
            print("服务端汇总：" + self._server_suffix(self.last_totals).lstrip(" |"), flush=True)
            print(f"      包数 {self.last_totals.get('packets', 0):,}"
                  f"  字节 {self.last_totals.get('bytes', 0):,}"
                  f"  会话 {self.last_totals.get('session', '')}", flush=True)


# MARK: - 命令行


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="NetTool → Azure Function 中继：把 UDP/TCP 测试数据批量上传到函数应用。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--endpoint",
        default=os.environ.get("NETTOOL_FUNCTION_ENDPOINT", ""),
        help="函数 ingest 完整 URL，或函数应用根地址（自动补 /api/ingest）",
    )
    parser.add_argument(
        "--key",
        default=os.environ.get("NETTOOL_FUNCTION_KEY", ""),
        help="函数密钥（也可用环境变量 NETTOOL_FUNCTION_KEY，避免留在命令历史里）",
    )
    parser.add_argument("--session", default="", help="会话名，默认按启动时间生成")
    parser.add_argument("--proto", choices=["udp", "tcp"], default="udp", help="监听协议")
    parser.add_argument("--bind", default="0.0.0.0", help="监听地址")
    parser.add_argument("--port", type=int, default=9000, help="监听端口")
    parser.add_argument("--duration", type=float, default=0, help="监听时长（秒），0 表示一直运行")
    parser.add_argument(
        "--no-header",
        dest="no_header",
        action="store_true",
        help="发送端未附加 20 字节测试头时使用（服务端只能统计包数/字节）",
    )
    parser.add_argument("--batch-packets", type=int, default=1000, help="每批最多包数")
    parser.add_argument(
        "--batch-bytes",
        type=int,
        default=DEFAULT_BATCH_BYTES,
        help="每批最大字节数",
    )
    parser.add_argument("--flush-ms", type=int, default=500, help="最长攒批时间（毫秒）")
    parser.add_argument("--timeout", type=float, default=10.0, help="单次 HTTP 超时（秒）")
    parser.add_argument("--retries", type=int, default=3, help="上传失败重试次数")
    parser.add_argument("--dry-run", action="store_true", help="只本地统计，不上传")
    parser.add_argument("--quiet", action="store_true", help="不打印周期统计")
    return parser


def _config_from_args(args: argparse.Namespace) -> RelayConfig:
    if not args.dry_run and not args.endpoint:
        raise SystemExit(
            "缺少 --endpoint（或设置 NETTOOL_FUNCTION_ENDPOINT）。\n"
            "也可以先加 --dry-run 只做本地统计。"
        )
    if not (1 <= args.port <= 65535):
        raise SystemExit("--port 取值范围 1–65535")
    if ":" in args.bind:
        raise SystemExit(
            "中继目前只支持 IPv4 监听地址（0.0.0.0 或具体 IPv4）；"
            "需要 IPv6 请用 NetTool 内置接收端。"
        )
    if args.batch_packets < 1:
        raise SystemExit("--batch-packets 必须大于 0")
    if args.batch_bytes < 1024:
        raise SystemExit("--batch-bytes 至少 1024")
    if args.batch_bytes > 90 * 1024 * 1024:
        raise SystemExit("--batch-bytes 不能超过 90 MB（Azure Functions 请求体限制）")
    if args.flush_ms < 10:
        raise SystemExit("--flush-ms 至少 10")
    if args.retries < 0:
        raise SystemExit("--retries 不能为负数")

    session = args.session or (
        time.strftime("relay-%Y%m%d-%H%M%S") + "-" + os.urandom(2).hex()
    )
    if not session[0].isalnum() or any(
        ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._:-"
        for ch in session
    ):
        raise SystemExit("--session 只能包含字母、数字和 . _ : -，并以字母或数字开头")
    if len(session) > 128:
        raise SystemExit("--session 不能超过 128 个字符")

    if not args.dry_run and not args.key:
        print(
            "提示：未提供 --key / NETTOOL_FUNCTION_KEY；若函数使用 FUNCTION 级鉴权，"
            "请求会被拒绝（401）。",
            file=sys.stderr,
            flush=True,
        )

    return RelayConfig(
        endpoint=args.endpoint,
        key=args.key or None,
        session=session,
        proto=args.proto,
        bind=args.bind,
        port=args.port,
        duration=max(0.0, args.duration),
        no_header=args.no_header,
        batch_packets=args.batch_packets,
        batch_bytes=args.batch_bytes,
        flush_seconds=max(0.01, args.flush_ms / 1000.0),
        timeout=max(1.0, args.timeout),
        retries=args.retries,
        dry_run=args.dry_run,
        quiet=args.quiet,
    )


def main(argv: Optional[list] = None) -> int:
    args = _build_parser().parse_args(argv)
    config = _config_from_args(args)
    relay = Relay(config)
    return relay.run()


if __name__ == "__main__":
    raise SystemExit(main())
