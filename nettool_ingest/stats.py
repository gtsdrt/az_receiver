"""按 session 聚合 NetTool 测试数据，并生成与 app 一致的统计口径。

口径与 NetTool 接收端 / ``Tests/peer_receiver.py`` 保持一致：

* 丢包：``期望数 = max(seq) - min(seq) + 1``，``丢失 = 期望数 - 去重数``；
* 乱序：序号小于当前最大序号的记录数（含重复报文）；
* 重复：已见过的序号再次出现；
* 延迟：接收时刻 - 发送时刻（两端时钟需一致，绝对值才有意义）；
* 抖动：RFC 3550 到达间隔变化（``jitter += (|Δ| - jitter) / 16``）。

所有状态都在进程内存里，且是**按实例**聚合的：函数应用横向扩到多个实例时，
每个实例各有一份统计。需要精确的全局统计时，把实例数固定为 1（见 README）。
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

from .protocol import ParsedBatch

# 延迟超过这个值视为两端时钟未同步，不计入统计（与 app 一致）
MAX_PLAUSIBLE_LATENCY = 60.0

SESSION_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")

_MAX_PEERS = 8


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


@dataclass
class StoreConfig:
    """接收端资源上限。默认值面向 Functions 消费计划（1.5 GB 内存）。"""

    max_sessions: int = 20
    session_ttl: float = 1800.0
    max_tracked_seqs: int = 200_000
    max_body_bytes: int = 8 * 1024 * 1024
    max_batch_records: int = 200_000
    batch_history: int = 10_000
    rate_window: float = 2.0

    @classmethod
    def from_env(cls) -> "StoreConfig":
        return cls(
            max_sessions=_env_int("NETTOOL_MAX_SESSIONS", 20),
            session_ttl=_env_float("NETTOOL_SESSION_TTL_SECONDS", 1800.0),
            max_tracked_seqs=_env_int("NETTOOL_MAX_TRACKED_SEQS", 200_000),
            max_body_bytes=_env_int("NETTOOL_MAX_BODY_BYTES", 8 * 1024 * 1024),
            max_batch_records=_env_int("NETTOOL_MAX_BATCH_RECORDS", 200_000),
        )


@dataclass
class _RateMeter:
    """最近 ``window`` 秒的滑动速率。"""

    window: float = 2.0
    samples: Deque[Tuple[float, int, int]] = field(default_factory=deque)

    def record(self, now: float, packets: int, total_bytes: int) -> None:
        self.samples.append((now, packets, total_bytes))
        while len(self.samples) > 2 and self.samples[0][0] < now - self.window:
            self.samples.popleft()
        # 只保留窗口内的点，避免长时间不请求时无限增长
        while len(self.samples) > 64:
            self.samples.popleft()

    def rate(self, now: float, packets: int, total_bytes: int) -> Tuple[float, float]:
        # 用一个“当前时刻”的采样点，使空闲后速率自然衰减到 0
        self.record(now, packets, total_bytes)
        if len(self.samples) < 2:
            return 0.0, 0.0
        first = self.samples[0]
        last = self.samples[-1]
        span = last[0] - first[0]
        if span <= 0.001:
            return 0.0, 0.0
        return (last[1] - first[1]) / span, (last[2] - first[2]) / span


@dataclass
class _SessionState:
    session: str
    created_at: float
    last_seen: float
    proto: str = ""
    header: bool = True

    packets: int = 0
    bytes: int = 0
    unique: int = 0
    duplicates: int = 0
    out_of_order: int = 0
    bad_packets: int = 0
    batches: int = 0
    last_batch: Optional[int] = None
    approx: bool = False

    min_seq: Optional[int] = None
    max_seq: Optional[int] = None
    seen: set = field(default_factory=set)

    latency_min: float = float("inf")
    latency_max: float = 0.0
    latency_sum: float = 0.0
    latency_count: int = 0
    jitter: float = 0.0
    previous_transit: Optional[float] = None

    peers: Deque[str] = field(default_factory=deque)
    ports: Deque[int] = field(default_factory=deque)
    seen_batches: set = field(default_factory=set)
    batch_order: Deque[int] = field(default_factory=deque)
    rates: _RateMeter = field(default_factory=_RateMeter)

    def remember_peer(self, peer: Optional[str]) -> None:
        if not peer or peer in self.peers:
            return
        self.peers.append(peer)
        while len(self.peers) > _MAX_PEERS:
            self.peers.popleft()

    def remember_port(self, port: Optional[int]) -> None:
        if port is None or port in self.ports:
            return
        self.ports.append(port)
        while len(self.ports) > 8:
            self.ports.popleft()

    def remember_batch(self, batch_id: Optional[int], history: int) -> None:
        if batch_id is None:
            return
        self.seen_batches.add(batch_id)
        self.batch_order.append(batch_id)
        while len(self.batch_order) > history:
            self.seen_batches.discard(self.batch_order.popleft())

    def apply(self, parsed: ParsedBatch, now: float, config: StoreConfig) -> None:
        self.header = parsed.header
        self.batches += 1
        self.bad_packets += parsed.invalid

        if not parsed.header:
            # 不带测试头：只能统计包数 / 字节数
            self.packets += parsed.packets
            self.bytes += parsed.bytes
            if parsed.packets > config.max_batch_records:
                self.bad_packets += 1
            self.rates.record(now, self.packets, self.bytes)
            return

        for record in parsed.records:
            self.packets += 1
            self.bytes += record.size
            seq = record.seq

            if len(self.seen) >= config.max_tracked_seqs:
                # 与 app 一致：超过上限后清空去重集合，转入近似统计
                self.seen.clear()
                self.approx = True
            if seq in self.seen:
                self.duplicates += 1
            else:
                self.seen.add(seq)
                self.unique += 1

            if self.min_seq is None or seq < self.min_seq:
                self.min_seq = seq
            if self.max_seq is None or seq > self.max_seq:
                self.max_seq = seq
            elif seq < self.max_seq:
                self.out_of_order += 1

            if record.sent_ns:
                latency = now - record.sent_ns / 1e9
                if 0.0 <= latency < MAX_PLAUSIBLE_LATENCY:
                    self.latency_sum += latency
                    self.latency_count += 1
                    self.latency_min = min(self.latency_min, latency)
                    self.latency_max = max(self.latency_max, latency)
                    if self.previous_transit is not None:
                        delta = abs(latency - self.previous_transit)
                        self.jitter += (delta - self.jitter) / 16.0
                    self.previous_transit = latency

        self.rates.record(now, self.packets, self.bytes)

    def snapshot(self, now: float) -> Dict[str, Any]:
        elapsed = max(now - self.created_at, 0.0)
        expected = 0
        lost = 0
        loss_rate = 0.0
        if self.min_seq is not None and self.max_seq is not None:
            expected = self.max_seq - self.min_seq + 1
            lost = max(0, expected - self.unique)
            loss_rate = lost / expected if expected > 0 else 0.0

        pps, bytes_per_second = self.rates.rate(now, self.packets, self.bytes)

        latency = None
        if self.latency_count:
            latency = {
                "min_ms": round(self.latency_min * 1000, 4),
                "avg_ms": round(self.latency_sum / self.latency_count * 1000, 4),
                "max_ms": round(self.latency_max * 1000, 4),
            }

        return {
            "session": self.session,
            "proto": self.proto,
            "header": self.header,
            "port": self.ports[-1] if self.ports else None,
            "ports": list(self.ports),
            "peers": list(self.peers),
            "created_at": round(self.created_at, 3),
            "last_seen": round(self.last_seen, 3),
            "elapsed": round(elapsed, 3),
            "packets": self.packets,
            "bytes": self.bytes,
            "unique": self.unique,
            "duplicates": self.duplicates,
            "out_of_order": self.out_of_order,
            "bad_packets": self.bad_packets,
            "batches": self.batches,
            "last_batch": self.last_batch,
            "seq_min": self.min_seq,
            "seq_max": self.max_seq,
            "expected": expected,
            "lost": lost,
            "loss_rate": round(loss_rate, 6),
            "latency_ms": latency,
            "jitter_ms": round(self.jitter * 1000, 4) if self.latency_count else None,
            "pps": round(pps, 2),
            "bytes_per_second": round(bytes_per_second, 2),
            "avg_pps": round(self.packets / elapsed, 2) if elapsed > 0.001 else 0.0,
            "avg_bytes_per_second": (
                round(self.bytes / elapsed, 2) if elapsed > 0.001 else 0.0
            ),
            "approx": self.approx,
        }


class SessionStore:
    """线程安全的 session 注册表与聚合器。"""

    def __init__(self, config: Optional[StoreConfig] = None) -> None:
        self.config = config or StoreConfig()
        self._lock = threading.RLock()
        self._sessions: Dict[str, _SessionState] = {}
        self._started = time.time()

    # MARK: - 写入

    def ingest(
        self,
        session: str,
        parsed: ParsedBatch,
        *,
        proto: Optional[str] = None,
        peer: Optional[str] = None,
        batch_id: Optional[int] = None,
        port: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """写入一个批次，返回批次结果与当前 session 汇总。

        ``batch_id`` 用于幂等：中继重试同一批次时不会重复计入。
        """

        self._validate_session(session)
        now = time.time() if now is None else now

        with self._lock:
            self._purge_locked(now)
            state = self._sessions.get(session)
            if state is None:
                self._make_room_locked()
                state = _SessionState(session=session, created_at=now, last_seen=now)
                self._sessions[session] = state

            state.last_seen = now
            if proto:
                state.proto = proto
            state.remember_peer(peer)
            state.remember_port(port)

            duplicate = batch_id is not None and batch_id in state.seen_batches
            if duplicate:
                # 幂等重试：不重复计数，但仍返回最新汇总
                self._log(
                    "duplicate batch session=%s batch=%s packets=%s",
                    session,
                    batch_id,
                    parsed.packets,
                )
            else:
                state.apply(parsed, now, self.config)
                state.last_batch = batch_id
                state.remember_batch(batch_id, self.config.batch_history)
                self._log(
                    "ingest session=%s batch=%s packets=%s bytes=%s invalid=%s total=%s",
                    session,
                    batch_id,
                    parsed.packets,
                    parsed.bytes,
                    parsed.invalid,
                    state.packets,
                )

            return {
                "duplicate": duplicate,
                "batch": {
                    "id": batch_id,
                    "packets": parsed.packets,
                    "bytes": parsed.bytes,
                    "invalid": parsed.invalid,
                    "trailing_bytes": parsed.trailing_bytes,
                },
                "totals": state.snapshot(now),
            }

    # MARK: - 读取 / 管理

    def snapshot(self, session: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        self._validate_session(session)
        now = time.time() if now is None else now
        with self._lock:
            self._purge_locked(now)
            state = self._sessions.get(session)
            if state is None:
                return None
            return state.snapshot(now)

    def list_sessions(
        self, now: Optional[float] = None, full: bool = False
    ) -> List[Dict[str, Any]]:
        """会话列表。``full=True`` 时返回每个会话的完整快照（含延迟/抖动）。"""

        now = time.time() if now is None else now
        with self._lock:
            self._purge_locked(now)
            infos = []
            for state in self._sessions.values():
                snapshot = state.snapshot(now)
                if full:
                    infos.append(snapshot)
                else:
                    infos.append(
                        {
                            "session": snapshot["session"],
                            "proto": snapshot["proto"],
                            "header": snapshot["header"],
                            "port": snapshot["port"],
                            "peers": snapshot["peers"],
                            "packets": snapshot["packets"],
                            "bytes": snapshot["bytes"],
                            "pps": snapshot["pps"],
                            "loss_rate": snapshot["loss_rate"],
                            "batches": snapshot["batches"],
                            "last_seen": snapshot["last_seen"],
                        }
                    )
            infos.sort(key=lambda item: item["last_seen"], reverse=True)
            return infos

    def reset(self, session: str, now: Optional[float] = None) -> bool:
        self._validate_session(session)
        now = time.time() if now is None else now
        with self._lock:
            if session not in self._sessions:
                return False
            self._sessions[session] = _SessionState(
                session=session, created_at=now, last_seen=now
            )
            self._log("reset session=%s", session)
            return True

    def reset_all(self, now: Optional[float] = None) -> int:
        now = time.time() if now is None else now
        with self._lock:
            sessions = list(self._sessions)
            for session in sessions:
                self._sessions[session] = _SessionState(
                    session=session, created_at=now, last_seen=now
                )
            self._log("reset all sessions=%s", len(sessions))
            return len(sessions)

    def delete(self, session: str) -> bool:
        self._validate_session(session)
        with self._lock:
            existed = self._sessions.pop(session, None) is not None
            if existed:
                self._log("delete session=%s", session)
            return existed

    def delete_all(self) -> int:
        with self._lock:
            count = len(self._sessions)
            self._sessions.clear()
            self._log("delete all sessions=%s", count)
            return count

    def health(self) -> Dict[str, Any]:
        with self._lock:
            now = time.time()
            self._purge_locked(now)
            return {
                "ok": True,
                "sessions": len(self._sessions),
                "tracked_sequences": sum(len(state.seen) for state in self._sessions.values()),
                "uptime_seconds": round(now - self._started, 1),
                "limits": {
                    "max_sessions": self.config.max_sessions,
                    "session_ttl_seconds": self.config.session_ttl,
                    "max_tracked_seqs": self.config.max_tracked_seqs,
                    "max_body_bytes": self.config.max_body_bytes,
                },
            }

    # MARK: - 内部

    def _validate_session(self, session: str) -> None:
        if not isinstance(session, str) or not SESSION_ID_PATTERN.match(session):
            raise ValueError(
                "session 名称必须为 1–128 个字符，且只能包含字母、数字和 . _ : -，"
                "并以字母或数字开头"
            )

    def _make_room_locked(self) -> None:
        while len(self._sessions) >= self.config.max_sessions:
            oldest = min(self._sessions.values(), key=lambda state: state.last_seen)
            self._sessions.pop(oldest.session, None)
            self._log("evict session=%s (max_sessions)", oldest.session)

    def _purge_locked(self, now: float) -> None:
        if self.config.session_ttl <= 0:
            return
        expired = [
            state.session
            for state in self._sessions.values()
            if now - state.last_seen > self.config.session_ttl
        ]
        for session in expired:
            self._sessions.pop(session, None)
        if expired:
            self._log("purge sessions=%s", len(expired))

    @staticmethod
    def _log(message: str, *args: Any) -> None:
        # 交给 Functions 的日志管道；直接 print 会污染 HTTP 输出
        try:
            import logging

            logging.getLogger("nettool_ingest").info(message, *args)
        except Exception:  # pragma: no cover - 日志失败不影响接收
            pass
