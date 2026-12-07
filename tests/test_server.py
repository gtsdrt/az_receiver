import json
import os
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request

from tests import ROOT
from tests.test_protocol import make_record


def _free_port(kind: int) -> int:
    sock = socket.socket(socket.AF_INET, kind)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class DirectServerTests(unittest.TestCase):
    """直连接收端（Container Apps 模式）的本地端到端测试。"""

    def setUp(self) -> None:
        self.http_port = _free_port(socket.SOCK_STREAM)
        self.tcp_port = _free_port(socket.SOCK_STREAM)
        self.udp_port = _free_port(socket.SOCK_DGRAM)
        env = {
            **os.environ,
            "HTTP_PORT": str(self.http_port),
            "TCP_PORT": str(self.tcp_port),
            "UDP_PORT": str(self.udp_port),
            "WEB_DIR": str(ROOT / "web"),
            "NETTOOL_SESSION_PREFIX": "test",
            "LOG_LEVEL": "WARNING",
        }
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "server"],
            cwd=str(ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.base = f"http://127.0.0.1:{self.http_port}"

    def tearDown(self) -> None:
        self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        if self.proc.stdout is not None:
            self.proc.stdout.close()

    def _get(self, path: str):
        with urllib.request.urlopen(self.base + path, timeout=5) as response:
            return json.loads(response.read().decode())

    def _wait_health(self) -> None:
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                data = self._get("/api/health")
                if data.get("ok") and data.get("mode") == "direct":
                    return
            except (urllib.error.URLError, ConnectionError):
                pass
            time.sleep(0.1)
        output = self.proc.stdout.read() if self.proc.stdout else ""
        self.fail(f"直连接收端未启动：{output}")

    def test_tcp_direct_ingest_and_dashboard(self) -> None:
        self._wait_health()

        payload = make_record(1, size=64) + make_record(2, size=64)
        with socket.create_connection(("127.0.0.1", self.tcp_port), timeout=5) as sock:
            sock.sendall(payload)

        snapshot = None
        deadline = time.time() + 5
        while time.time() < deadline:
            data = self._get("/api/stats?full=1")
            sessions = data.get("sessions", [])
            if sessions:
                snapshot = sessions[0]
                break
            time.sleep(0.1)

        self.assertIsNotNone(snapshot, "没有收到 TCP 会话")
        self.assertEqual(snapshot["packets"], 2)
        self.assertEqual(snapshot["bytes"], 128)
        self.assertEqual(snapshot["port"], self.tcp_port)
        self.assertEqual(snapshot["proto"], "tcp")
        self.assertIn("latency_ms", snapshot)

        with urllib.request.urlopen(self.base + "/", timeout=5) as response:
            html = response.read().decode("utf-8")
        self.assertIn("NetTool Cloud Dashboard", html)
        self.assertIn('lang="en"', html)

    def test_udp_direct_ingest(self) -> None:
        self._wait_health()

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(make_record(1, size=32), ("127.0.0.1", self.udp_port))
            sock.sendto(make_record(2, size=32), ("127.0.0.1", self.udp_port))
        finally:
            sock.close()

        snapshot = None
        deadline = time.time() + 5
        while time.time() < deadline:
            data = self._get("/api/stats?full=1")
            sessions = data.get("sessions", [])
            if sessions:
                snapshot = sessions[0]
                break
            time.sleep(0.1)

        self.assertIsNotNone(snapshot, "没有收到 UDP 会话")
        self.assertEqual(snapshot["packets"], 2)
        self.assertEqual(snapshot["port"], self.udp_port)
        self.assertEqual(snapshot["proto"], "udp")


if __name__ == "__main__":
    unittest.main()
