"""与框架无关的 HTTP 处理层。

``function_app.py`` 只负责把 ``func.HttpRequest`` 拆成这里的参数，并把返回值
包成 HTTP 响应。这样核心逻辑可以在没有 azure-functions 的环境里单测。
"""

from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from .protocol import (
    ParsedBatch,
    ProtocolError,
    is_json_content_type,
    decode_json,
    parse_binary_batch,
    parse_headerless_batch,
    parse_json_batch,
)
from .stats import SessionStore

Response = Tuple[int, Dict[str, Any]]

_TRUTHY = ("1", "true", "yes", "on")


def _error(status: int, code: str, message: str, **extra: Any) -> Response:
    payload: Dict[str, Any] = {"ok": False, "error": code, "message": message}
    payload.update(extra)
    return status, payload


def _truthy(value: Optional[str]) -> bool:
    return bool(value) and value.strip().lower() in _TRUTHY


def _parse_int(value: Any, field: str) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ProtocolError(f"{field} 必须是整数，收到 {value!r}") from None


def parse_ingest_body(
    body: bytes,
    *,
    content_type: Optional[str],
    header_hint: Optional[str],
    packets_hint: Any,
    max_records: int,
) -> ParsedBatch:
    """按请求头/Content-Type 选择解析方式。"""

    if is_json_content_type(content_type):
        payload = decode_json(body)
        parsed = parse_json_batch(payload)
    elif header_hint is not None and not _truthy(header_hint):
        # 发送端未附加测试头（x-nettool-header: 0）
        parsed = parse_headerless_batch(body, packets_hint)
    else:
        parsed = parse_binary_batch(body)

    if parsed.header and parsed.packets > max_records:
        raise ProtocolError(
            f"单个批次 {parsed.packets} 条记录，超过上限 {max_records}"
        )
    return parsed


def handle_ingest(
    store: SessionStore,
    *,
    session: Optional[str],
    proto: Optional[str],
    peer: Optional[str],
    batch_id: Optional[str],
    content_type: Optional[str],
    body: bytes,
    header_hint: Optional[str] = None,
    packets_hint: Any = None,
    port: Any = None,
) -> Response:
    """POST /api/ingest"""

    if not session:
        return _error(
            400,
            "missing_session",
            "缺少 session：请通过 x-nettool-session 请求头或 ?session= 指定",
        )
    if not body:
        return _error(400, "empty_body", "请求体为空")

    max_body = store.config.max_body_bytes
    if len(body) > max_body:
        return _error(
            413,
            "body_too_large",
            f"请求体 {len(body)} 字节，超过上限 {max_body} 字节；请减小批次大小",
        )

    try:
        batch_id_value = _parse_int(batch_id, "batch_id")
        port_value = _parse_int(port, "port")
        if port_value is not None and not (1 <= port_value <= 65535):
            raise ProtocolError(f"端口 {port_value} 超出 1–65535")
        parsed = parse_ingest_body(
            body,
            content_type=content_type,
            header_hint=header_hint,
            packets_hint=packets_hint,
            max_records=store.config.max_batch_records,
        )
        result = store.ingest(
            session,
            parsed,
            proto=proto,
            peer=peer,
            batch_id=batch_id_value,
            port=port_value,
        )
    except ProtocolError as error:
        return _error(400, "invalid_batch", str(error))
    except ValueError as error:
        return _error(400, "invalid_request", str(error))
    except Exception as error:  # pragma: no cover - 兜底，避免泄漏堆栈
        store._log("ingest failed: %r", error)
        return _error(500, "internal_error", "接收端内部错误，请查看函数日志")

    return 200, {"ok": True, **result}


def handle_stats(
    store: SessionStore,
    *,
    session: Optional[str] = None,
    full: bool = False,
) -> Response:
    """GET /api/stats[?session=...][&full=1]"""

    if session:
        try:
            snapshot = store.snapshot(session)
        except ValueError as error:
            return _error(400, "invalid_session", str(error))
        if snapshot is None:
            return _error(404, "session_not_found", f"没有找到 session {session}")
        return 200, {"ok": True, "session": snapshot}

    sessions = store.list_sessions(full=full)
    return 200, {"ok": True, "count": len(sessions), "sessions": sessions}


def handle_reset(
    store: SessionStore,
    *,
    session: Optional[str] = None,
    reset_all: bool = False,
) -> Response:
    """POST /api/reset[?session=...|?all=1]"""

    if reset_all:
        count = store.reset_all()
        return 200, {"ok": True, "reset": "all", "sessions": count}
    if not session:
        return _error(400, "missing_session", "请指定 ?session= 或 ?all=1")
    try:
        if not store.reset(session):
            return _error(404, "session_not_found", f"没有找到 session {session}")
    except ValueError as error:
        return _error(400, "invalid_session", str(error))
    return 200, {"ok": True, "reset": session}


def handle_delete(
    store: SessionStore,
    *,
    session: Optional[str] = None,
    delete_all: bool = False,
) -> Response:
    """DELETE /api/stats[?session=...|?all=1]"""

    if delete_all:
        count = store.delete_all()
        return 200, {"ok": True, "deleted": "all", "sessions": count}
    if not session:
        return _error(400, "missing_session", "请指定 ?session= 或 ?all=1")
    try:
        if not store.delete(session):
            return _error(404, "session_not_found", f"没有找到 session {session}")
    except ValueError as error:
        return _error(400, "invalid_session", str(error))
    return 200, {"ok": True, "deleted": session}


def handle_health(store: SessionStore) -> Response:
    """GET /api/health"""

    return 200, store.health()
