import http.server
import json
import socket
import struct
import subprocess
import sys
import threading
import unittest

from tests import ROOT

sys.path.insert(0, str(ROOT / "relay"))

import nettool_azure_relay as relay  # noqa: E402

MAGIC = 0x4E544B31
HEADER = struct.Struct(">IIQI")


def make_packet(seq: int, size: int = 64, sent_ns: int = 0) -> bytes:
    return HEADER.pack(MAGIC, seq, sent_ns, size) + bytes(
        (seq + i) & 0xFF for i in range(size - 20)
    )


class _FakeFunction(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler 约定
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        self.server.requests.append(
            {
                "path": self.path,
                "headers": {key.lower(): value for key, value in self.headers.items()},
                "body": body,
            }
        )
        payload = json.dumps(
            {
                "ok": True,
                "batch": {"id": 1, "packets": 5, "bytes": 320, "invalid": 0},
                "totals": {
                    "session": "e2e",
                    "packets": 5,
                    "bytes": 320,
                    "lost": 0,
                    "loss_rate": 0.0,
                    "out_of_order": 0,
                    "duplicates": 0,
                    "latency_ms": {"min_ms": 0.1, "avg_ms": 0.2, "max_ms": 0.3},
                    "jitter_ms": 0.01,
                },
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # 静音测试输出
        pass


class _RejectAll(http.server.BaseHTTPRequestHandler):
    """模拟密钥错误：任何上传都返回 401。"""

    protocol_version = "HTTP/1.0"

    def do_POST(self) -> None:  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        payload = b'{"ok":false,"error":"unauthorized"}'
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:
        pass


def _free_udp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _free_tcp_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class EndpointTests(unittest.TestCase):
    def test_normalizes_root_and_keeps_path(self) -> None:
        self.assertEqual(
            relay._normalize_endpoint("https://app.azurewebsites.net"),
            "https://app.azurewebsites.net/api/ingest",
        )
        self.assertEqual(
            relay._normalize_endpoint("https://app.azurewebsites.net/"),
            "https://app.azurewebsites.net/api/ingest",
        )
        self.assertEqual(
            relay._normalize_endpoint("https://app.azurewebsites.net/custom/ingest"),
            "https://app.azurewebsites.net/custom/ingest",
        )

    def test_rejects_bad_endpoint(self) -> None:
        with self.assertRaises(ValueError):
            relay._normalize_endpoint("not-a-url")


class RelayEndToEndTests(unittest.TestCase):
    def test_udp_relay_posts_batches_with_metadata(self) -> None:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeFunction)
        server.requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        udp_port = _free_udp_port()
        endpoint = f"http://127.0.0.1:{server.server_address[1]}"
        command = [
            sys.executable,
            str(ROOT / "relay" / "nettool_azure_relay.py"),
            "--endpoint",
            endpoint,
            "--key",
            "test-key",
            "--session",
            "e2e",
            "--proto",
            "udp",
            "--bind",
            "127.0.0.1",
            "--port",
            str(udp_port),
            "--flush-ms",
            "100",
            "--duration",
            "2",
            "--quiet",
        ]

        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            first_line = process.stdout.readline() if process.stdout else ""
            self.assertIn("监听", first_line, f"中继未启动：{first_line!r}")

            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                for seq in range(1, 6):
                    sender.sendto(make_packet(seq, size=64), ("127.0.0.1", udp_port))
            finally:
                sender.close()

            output, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, output)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        self.assertGreaterEqual(len(server.requests), 1)

        bodies = b"".join(request["body"] for request in server.requests)
        parsed = relay_try_parse(bodies)
        self.assertEqual([record.seq for record in parsed.records], [1, 2, 3, 4, 5])
        self.assertEqual(sum(record.size for record in parsed.records), 320)

        for request in server.requests:
            self.assertEqual(request["path"], "/api/ingest")
            headers = request["headers"]
            self.assertEqual(headers.get("x-functions-key"), "test-key")
            self.assertEqual(headers.get("x-nettool-session"), "e2e")
            self.assertEqual(headers.get("x-nettool-proto"), "udp")
            self.assertEqual(headers.get("x-nettool-header"), "1")
            self.assertEqual(headers.get("x-nettool-client"), "nettool-relay/1.0")
            self.assertEqual(headers.get("content-type"), "application/octet-stream")
            self.assertEqual(headers.get("x-nettool-port"), str(udp_port))

    def test_tcp_relay_frames_records_across_chunks(self) -> None:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeFunction)
        server.requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        tcp_port = _free_tcp_port()
        command = [
            sys.executable,
            str(ROOT / "relay" / "nettool_azure_relay.py"),
            "--endpoint",
            f"http://127.0.0.1:{server.server_address[1]}/api/ingest",
            "--key",
            "test-key",
            "--session",
            "e2e-tcp",
            "--proto",
            "tcp",
            "--bind",
            "127.0.0.1",
            "--port",
            str(tcp_port),
            "--flush-ms",
            "100",
            "--duration",
            "2",
            "--quiet",
        ]
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            first_line = process.stdout.readline() if process.stdout else ""
            self.assertIn("监听", first_line, first_line)

            first = make_packet(1, size=64)
            second = make_packet(2, size=100)
            third = make_packet(3, size=40)
            # 故意跨 recv 边界发送，验证按 declared 长度重组
            client = socket.create_connection(("127.0.0.1", tcp_port), timeout=3)
            try:
                client.sendall(first + second[:10])
                client.sendall(second[10:] + third)
                client.shutdown(socket.SHUT_WR)
            finally:
                client.close()

            output, _ = process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0, output)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

        bodies = b"".join(request["body"] for request in server.requests)
        parsed = relay_try_parse(bodies)
        self.assertEqual([record.seq for record in parsed.records], [1, 2, 3])
        self.assertEqual(parsed.bytes, 204)
        for request in server.requests:
            self.assertEqual(request["headers"].get("x-nettool-proto"), "tcp")
            self.assertEqual(request["headers"].get("x-nettool-port"), str(tcp_port))

    def test_fatal_401_stops_with_exit_code_2(self) -> None:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RejectAll)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        udp_port = _free_udp_port()
        command = [
            sys.executable,
            str(ROOT / "relay" / "nettool_azure_relay.py"),
            "--endpoint",
            f"http://127.0.0.1:{server.server_address[1]}/api/ingest",
            "--key",
            "wrong-key",
            "--session",
            "e2e-401",
            "--proto",
            "udp",
            "--bind",
            "127.0.0.1",
            "--port",
            str(udp_port),
            "--flush-ms",
            "100",
            "--duration",
            "3",
            "--quiet",
        ]
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            first_line = process.stdout.readline() if process.stdout else ""
            self.assertIn("监听", first_line, first_line)

            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sender.sendto(make_packet(1), ("127.0.0.1", udp_port))
            finally:
                sender.close()

            output, _ = process.communicate(timeout=8)
            self.assertEqual(process.returncode, 2, output)
            self.assertIn("致命上传错误", output)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_dry_run_does_not_upload(self) -> None:
        udp_port = _free_udp_port()
        command = [
            sys.executable,
            str(ROOT / "relay" / "nettool_azure_relay.py"),
            "--dry-run",
            "--session",
            "dry",
            "--proto",
            "udp",
            "--bind",
            "127.0.0.1",
            "--port",
            str(udp_port),
            "--flush-ms",
            "100",
            "--duration",
            "1",
            "--quiet",
        ]
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            first_line = process.stdout.readline() if process.stdout else ""
            self.assertIn("监听", first_line)

            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sender.sendto(make_packet(1), ("127.0.0.1", udp_port))
                sender.sendto(make_packet(2), ("127.0.0.1", udp_port))
            finally:
                sender.close()

            output, _ = process.communicate(timeout=8)
            self.assertEqual(process.returncode, 0, output)
            self.assertIn("上传 0 批", output)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def relay_try_parse(body: bytes):
    from nettool_ingest.protocol import parse_binary_batch

    return parse_binary_batch(body)


if __name__ == "__main__":
    unittest.main()
