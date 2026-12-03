"""NetTool Azure 接收端的核心逻辑（与 Azure Functions 运行时解耦）。"""

from .api import (
    handle_delete,
    handle_health,
    handle_ingest,
    handle_reset,
    handle_stats,
    parse_ingest_body,
)
from .protocol import (
    HEADER_SIZE,
    MAGIC,
    MAGIC_BYTES,
    MAX_RECORD_SIZE,
    ParsedBatch,
    ProtocolError,
    Record,
    parse_binary_batch,
    parse_headerless_batch,
    parse_json_batch,
)
from .stats import SessionStore, StoreConfig

__all__ = [
    "HEADER_SIZE",
    "MAGIC",
    "MAGIC_BYTES",
    "MAX_RECORD_SIZE",
    "ParsedBatch",
    "ProtocolError",
    "Record",
    "SessionStore",
    "StoreConfig",
    "handle_delete",
    "handle_health",
    "handle_ingest",
    "handle_reset",
    "handle_stats",
    "parse_binary_batch",
    "parse_headerless_batch",
    "parse_ingest_body",
    "parse_json_batch",
]
