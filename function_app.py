"""Azure Functions v2 入口：接收 NetTool 中继上传的测试数据。

路由（默认 routePrefix 为 ``api``）：

====  ==================  ==========================================
方法  路径                说明
====  ==================  ==========================================
POST  /api/ingest        上传一个测试数据批次（函数密钥）
GET   /api/health        健康检查（匿名，可用于探活）
GET   /api/stats         会话列表；带 ``?session=`` 返回该会话详情
POST  /api/reset         重置会话；``?session=`` 或 ``?all=1``
DELETE /api/stats        删除会话；``?session=`` 或 ``?all=1``
====  ==================  ==========================================

统计只保存在当前实例的内存中，进程回收即丢失；需要持久化请自行接入
Blob/Table，或把实例数固定为 1 以保证统计一致（见 README）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import time
from typing import Any, Dict

import azure.functions as func

from nettool_ingest.api import (
    handle_delete,
    handle_health,
    handle_ingest,
    handle_reset,
    handle_stats,
)
from nettool_ingest.stats import SessionStore, StoreConfig

# 函数进程内共享的单例；Functions 会在同一实例里复用 worker
STORE = SessionStore(StoreConfig.from_env())

_RAW_INSTANCE = (
    os.environ.get("CONTAINER_APP_REPLICA_NAME")
    or os.environ.get("WEBSITE_INSTANCE_ID")
    or socket.gethostname()
)
INSTANCE = hashlib.sha256(_RAW_INSTANCE.encode("utf-8")).hexdigest()[:12]

logger = logging.getLogger("nettool_ingest.http")

app = func.FunctionApp(http_auth_level=func.AuthLevel.FUNCTION)


def _json(status_code: int, payload: Dict[str, Any]) -> func.HttpResponse:
    body = dict(payload)
    body.setdefault("instance", INSTANCE)
    body.setdefault("server_time", round(time.time(), 3))
    return func.HttpResponse(
        json.dumps(body, ensure_ascii=False, separators=(",", ":")),
        status_code=status_code,
        mimetype="application/json",
        charset="utf-8",
        headers={"Cache-Control": "no-store"},
    )


def _header(req: func.HttpRequest, name: str) -> str:
    return (req.headers.get(name) or "").strip()


@app.route(route="ingest", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def ingest(req: func.HttpRequest) -> func.HttpResponse:
    """接收一个批次（二进制 NTK1 记录拼接，或 JSON 批次）。"""

    try:
        body = req.get_body()
    except Exception as error:  # pragma: no cover - 平台侧异常
        logger.warning("读取请求体失败: %r", error)
        return _json(400, {"ok": False, "error": "unreadable_body",
                           "message": "无法读取请求体"})

    status, payload = handle_ingest(
        STORE,
        session=_header(req, "x-nettool-session") or req.params.get("session", ""),
        proto=_header(req, "x-nettool-proto") or req.params.get("proto", ""),
        peer=_header(req, "x-nettool-peer") or req.params.get("peer", ""),
        batch_id=_header(req, "x-nettool-batch") or req.params.get("batch", ""),
        content_type=req.headers.get("content-type", ""),
        body=body or b"",
        header_hint=req.headers.get("x-nettool-header"),
        packets_hint=req.headers.get("x-nettool-packets"),
        port=_header(req, "x-nettool-port") or req.params.get("port", ""),
    )
    return _json(status, payload)


@app.route(route="health", methods=["GET"], auth_level=func.AuthLevel.ANONYMOUS)
def health(req: func.HttpRequest) -> func.HttpResponse:
    """匿名健康检查，方便探活而不暴露数据。"""

    status, payload = handle_health(STORE)
    return _json(status, payload)


@app.route(route="stats", methods=["GET"], auth_level=func.AuthLevel.FUNCTION)
def stats(req: func.HttpRequest) -> func.HttpResponse:
    status, payload = handle_stats(
        STORE,
        session=req.params.get("session"),
        full=_flag(req.params.get("full")),
    )
    return _json(status, payload)


@app.route(route="reset", methods=["POST"], auth_level=func.AuthLevel.FUNCTION)
def reset(req: func.HttpRequest) -> func.HttpResponse:
    status, payload = handle_reset(
        STORE,
        session=req.params.get("session"),
        reset_all=_flag(req.params.get("all")),
    )
    return _json(status, payload)


@app.route(route="stats", methods=["DELETE"], auth_level=func.AuthLevel.FUNCTION)
def delete(req: func.HttpRequest) -> func.HttpResponse:
    status, payload = handle_delete(
        STORE,
        session=req.params.get("session"),
        delete_all=_flag(req.params.get("all")),
    )
    return _json(status, payload)


def _flag(value: Any) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")
