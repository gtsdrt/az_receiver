"""用最小的 azure-functions 替身验证 ``function_app.py`` 的适配层。

真实函数运行时装的是官方 ``azure-functions``；这里只关心「函数入口如何拆请求、
如何包响应」，所以用替身注入 sys.modules，避免测试依赖 pip 安装。
"""

import json
import sys
import types
import unittest

from tests import ROOT  # noqa: F401


def _install_azure_stub() -> types.ModuleType:
    if "azure.functions" in sys.modules:
        return sys.modules["azure.functions"]

    azure = types.ModuleType("azure")
    azure.__path__ = []
    functions = types.ModuleType("azure.functions")

    class AuthLevel:  # noqa: N801 - 对齐官方命名
        FUNCTION = "function"
        ANONYMOUS = "anonymous"

    class HttpRequest:  # noqa: N801
        def __init__(self, body: bytes = b"", headers=None, params=None) -> None:
            self._body = body
            self.headers = headers or {}
            self.params = params or {}

        def get_body(self) -> bytes:
            return self._body

    class HttpResponse:  # noqa: N801
        def __init__(
            self,
            body: bytes = b"",
            *,
            status_code: int = 200,
            mimetype=None,
            charset=None,
            headers=None,
            **_ignored,
        ) -> None:
            self.body = body if isinstance(body, bytes) else str(body).encode()
            self.status_code = status_code
            self.mimetype = mimetype
            self.charset = charset
            self.headers = headers or {}

    class FunctionApp:
        def __init__(self, http_auth_level=None) -> None:
            self.http_auth_level = http_auth_level
            self.routes = {}

        def route(self, route=None, methods=None, auth_level=None):
            def decorator(function):
                for method in methods or []:
                    self.routes[(route, method)] = function
                return function

            return decorator

    functions.AuthLevel = AuthLevel
    functions.HttpRequest = HttpRequest
    functions.HttpResponse = HttpResponse
    functions.FunctionApp = FunctionApp
    azure.functions = functions

    sys.modules["azure"] = azure
    sys.modules["azure.functions"] = functions
    return functions


STUB = _install_azure_stub()

import function_app  # noqa: E402


def _payload(response) -> dict:
    return json.loads(response.body.decode("utf-8"))


class FunctionAppAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        function_app.STORE.delete_all()

    def test_routes_are_registered(self) -> None:
        self.assertEqual(
            set(function_app.app.routes),
            {
                ("ingest", "POST"),
                ("health", "GET"),
                ("stats", "GET"),
                ("reset", "POST"),
                ("stats", "DELETE"),
            },
        )

    def test_ingest_then_stats_and_health(self) -> None:
        from tests.test_protocol import make_record

        body = make_record(1, size=200) + make_record(2, size=200)
        request = STUB.HttpRequest(
            body=body,
            headers={
                "x-nettool-session": "demo",
                "x-nettool-proto": "udp",
                "x-nettool-batch": "1",
                "x-nettool-peer": "10.0.0.2:5000",
                "content-type": "application/octet-stream",
            },
        )
        response = function_app.ingest(request)
        payload = _payload(response)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["totals"]["packets"], 2)
        self.assertEqual(payload["totals"]["bytes"], 400)
        self.assertIn("instance", payload)
        self.assertIn("server_time", payload)

        response = function_app.stats(STUB.HttpRequest(params={"session": "demo"}))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(_payload(response)["session"]["packets"], 2)

        response = function_app.stats(STUB.HttpRequest(params={}))
        payload = _payload(response)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["sessions"][0]["session"], "demo")

        response = function_app.health(STUB.HttpRequest())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(_payload(response)["ok"])

    def test_ingest_without_session_returns_400(self) -> None:
        response = function_app.ingest(STUB.HttpRequest(body=b"", headers={}))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_payload(response)["error"], "missing_session")

    def test_ingest_rejects_empty_body(self) -> None:
        request = STUB.HttpRequest(
            body=b"", headers={"x-nettool-session": "demo"}
        )
        response = function_app.ingest(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(_payload(response)["error"], "empty_body")

    def test_reset_and_delete_routes(self) -> None:
        from tests.test_protocol import make_record

        request = STUB.HttpRequest(
            body=make_record(1, size=20),
            headers={"x-nettool-session": "demo", "x-nettool-batch": "1"},
        )
        function_app.ingest(request)

        response = function_app.reset(STUB.HttpRequest(params={"session": "demo"}))
        self.assertEqual(response.status_code, 200)
        response = function_app.stats(STUB.HttpRequest(params={"session": "demo"}))
        self.assertEqual(_payload(response)["session"]["packets"], 0)

        response = function_app.delete(STUB.HttpRequest(params={"all": "1"}))
        self.assertEqual(response.status_code, 200)
        response = function_app.stats(STUB.HttpRequest(params={}))
        self.assertEqual(_payload(response)["count"], 0)


if __name__ == "__main__":
    unittest.main()
