"""NetTool 测试数据批次解析。

NetTool 的每条测试记录可以带 20 字节测试头（大端）：

    偏移  长度  字段
    0     4     magic  "NTK1" (0x4E544B31)
    4     4     seq    发送序号，从 1 开始
    8     8     sent_ns 发送时刻（CLOCK_REALTIME 纳秒）
    16    4     declared 本条记录总字节数（含头）

中继会把一个批次内的原始记录按顺序拼接后整体 POST 过来，因此这里按
``declared`` 逐条切分；UDP 数据报本身即一条记录，TCP 则依赖 ``declared``
切出记录边界（与 NetTool 接收端一致）。

本模块不依赖 azure-functions，方便单元测试。
"""

from __future__ import annotations

import json
import struct
from dataclasses import dataclass, field
from typing import Any, List, Optional

MAGIC = 0x4E544B31  # "NTK1"
MAGIC_BYTES = b"NTK1"
HEADER_SIZE = 20
HEADER_STRUCT = struct.Struct(">IIQI")  # magic, seq, send_nanos, declared

# 单条记录上限，与 NetTool 的 TCP 记录上限（16 MB）一致
MAX_RECORD_SIZE = 16 * 1024 * 1024


class ProtocolError(ValueError):
    """批次内容不合法（应由客户端修正，返回 400）。"""


@dataclass(frozen=True)
class Record:
    """一条测试记录（已解析出测试头）。"""

    seq: int
    sent_ns: int
    size: int


@dataclass
class ParsedBatch:
    """解析后的批次。

    header=True 时 ``records`` 有效；header=False（发送端用了 --no-header）
    时只有 ``packets`` / ``bytes`` 计数，无法做丢包/乱序/延迟统计。
    """

    header: bool
    records: List[Record] = field(default_factory=list)
    packets: int = 0
    bytes: int = 0
    # 无法解析而被丢弃的尾部/记录数（数据损坏时用于告警）
    invalid: int = 0
    trailing_bytes: int = 0


def parse_binary_batch(body: bytes) -> ParsedBatch:
    """解析「多条 NTK1 记录首尾相接」的二进制批次。"""

    if len(body) < HEADER_SIZE:
        raise ProtocolError(
            f"批次长度 {len(body)} 字节，不足一个测试头（{HEADER_SIZE} 字节）"
        )

    batch = ParsedBatch(header=True)
    offset = 0
    total = len(body)

    while offset < total:
        remaining = total - offset
        if remaining < HEADER_SIZE:
            # 末尾残缺：记录已损坏，保留已解析部分并标记
            batch.invalid += 1
            batch.trailing_bytes = remaining
            break

        magic, seq, sent_ns, declared = HEADER_STRUCT.unpack_from(body, offset)
        if magic != MAGIC:
            if offset == 0:
                raise ProtocolError(
                    "批次开头不是 NTK1 测试头（magic 不匹配），"
                    "发送端是否开启了「附加测试头」？"
                )
            batch.invalid += 1
            batch.trailing_bytes = remaining
            break

        if declared < HEADER_SIZE or declared > MAX_RECORD_SIZE:
            if offset == 0:
                raise ProtocolError(
                    f"测试头声明的记录长度 {declared} 非法"
                    f"（应在 {HEADER_SIZE}–{MAX_RECORD_SIZE} 之间）"
                )
            batch.invalid += 1
            batch.trailing_bytes = remaining
            break

        if remaining < declared:
            # 记录不完整（批次被截断或声明长度错误）
            batch.invalid += 1
            batch.trailing_bytes = remaining
            break

        batch.records.append(Record(seq=seq, sent_ns=sent_ns, size=declared))
        offset += declared

    batch.packets = len(batch.records)
    batch.bytes = sum(record.size for record in batch.records)
    return batch


def parse_headerless_batch(body: bytes, packets: Any) -> ParsedBatch:
    """解析不带测试头的批次：只能得到包数（由中继告知）与字节数。"""

    try:
        count = int(packets)
    except (TypeError, ValueError):
        raise ProtocolError(
            "不带测试头的批次必须通过 x-nettool-packets 头告知包数"
        ) from None
    if count <= 0:
        raise ProtocolError(f"包数必须为正整数，收到 {count}")
    return ParsedBatch(header=False, packets=count, bytes=len(body))


def _coerce_record(item: Any, index: int) -> Record:
    if isinstance(item, (list, tuple)):
        if len(item) != 3:
            raise ProtocolError(f"records[{index}] 应为 [seq, sent_ns, size]")
        seq, sent_ns, size = item
    elif isinstance(item, dict):
        try:
            seq = item["seq"]
            sent_ns = item.get("sent_ns", 0)
            size = item["size"]
        except KeyError as missing:
            raise ProtocolError(f"records[{index}] 缺少字段 {missing}") from None
    else:
        raise ProtocolError(f"records[{index}] 类型不支持（数组或对象）")

    try:
        seq = int(seq)
        sent_ns = int(sent_ns)
        size = int(size)
    except (TypeError, ValueError):
        raise ProtocolError(f"records[{index}] 的 seq/sent_ns/size 必须是整数") from None
    if seq < 0:
        raise ProtocolError(f"records[{index}] 的 seq 不能为负数")
    if size < HEADER_SIZE or size > MAX_RECORD_SIZE:
        raise ProtocolError(f"records[{index}] 的 size {size} 超出允许范围")
    if sent_ns < 0:
        raise ProtocolError(f"records[{index}] 的 sent_ns 不能为负数")
    return Record(seq=seq, sent_ns=sent_ns, size=size)


def parse_json_batch(payload: Any) -> ParsedBatch:
    """解析 JSON 批次（便于 curl / 其他语言客户端接入）。

    带测试头::

        {"header": true, "records": [[seq, sent_ns, size], ...]}

    不带测试头::

        {"header": false, "packets": 100, "bytes": 140000}
    """

    if not isinstance(payload, dict):
        raise ProtocolError("JSON 批次必须是对象")

    header = payload.get("header", True)
    if isinstance(header, str):
        header = header.strip().lower() not in ("0", "false", "no", "off")
    header = bool(header)

    if not header:
        count = payload.get("packets")
        if count is None:
            raise ProtocolError("header=false 时必须提供 packets")
        parsed = parse_headerless_batch(b"", count)
        # JSON 客户端可以直接声明字节数（二进制批次里字节数由 body 长度得出）
        size = payload.get("bytes")
        if size is not None:
            try:
                size = int(size)
            except (TypeError, ValueError):
                raise ProtocolError("bytes 必须是整数") from None
            if size < 0:
                raise ProtocolError("bytes 不能为负数")
            parsed.bytes = size
        return parsed

    items = payload.get("records")
    if not isinstance(items, list) or not items:
        raise ProtocolError("header=true 时必须提供非空的 records 数组")

    records = [_coerce_record(item, index) for index, item in enumerate(items)]
    return ParsedBatch(
        header=True,
        records=records,
        packets=len(records),
        bytes=sum(record.size for record in records),
    )


def decode_json(body: bytes) -> Any:
    try:
        return json.loads(body.decode("utf-8"))
    except UnicodeDecodeError:
        raise ProtocolError("JSON 批次不是合法 UTF-8") from None
    except json.JSONDecodeError as error:
        raise ProtocolError(f"JSON 解析失败：{error}") from None


def is_json_content_type(content_type: Optional[str]) -> bool:
    if not content_type:
        return False
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")
