import time
import unittest

from tests import ROOT  # noqa: F401

from nettool_ingest.api import (
    handle_delete,
    handle_health,
    handle_ingest,
    handle_reset,
    handle_stats,
)
from nettool_ingest.protocol import ParsedBatch, Record
from nettool_ingest.stats import SessionStore, StoreConfig


def batch(*records: Record) -> ParsedBatch:
    return ParsedBatch(
        header=True,
        records=list(records),
        packets=len(records),
        bytes=sum(r.size for r in records),
    )


def rec(seq: int, size: int = 100, sent_ns: int = 0) -> Record:
    return Record(seq=seq, sent_ns=sent_ns, size=size)


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = SessionStore(StoreConfig())

    def test_loss_and_basic_totals(self) -> None:
        self.store.ingest("s1", batch(rec(1), rec(2), rec(4)), now=1000.0)
        snap = self.store.snapshot("s1", now=1000.0)

        self.assertEqual(snap["packets"], 3)
        self.assertEqual(snap["bytes"], 300)
        self.assertEqual(snap["unique"], 3)
        self.assertEqual((snap["seq_min"], snap["seq_max"]), (1, 4))
        self.assertEqual(snap["expected"], 4)
        self.assertEqual(snap["lost"], 1)
        self.assertAlmostEqual(snap["loss_rate"], 0.25)

    def test_out_of_order_and_duplicates(self) -> None:
        self.store.ingest("s1", batch(rec(1), rec(3), rec(2), rec(2)), now=10.0)
        snap = self.store.snapshot("s1", now=10.0)

        self.assertEqual(snap["duplicates"], 1)
        self.assertEqual(snap["unique"], 3)
        self.assertEqual(snap["out_of_order"], 2)  # 3 之后的 2，以及重复的 2
        self.assertEqual(snap["lost"], 0)

    def test_batch_id_is_idempotent(self) -> None:
        self.store.ingest("s1", batch(rec(1), rec(2)), batch_id=7, now=1.0)
        result = self.store.ingest("s1", batch(rec(1), rec(2)), batch_id=7, now=2.0)

        self.assertTrue(result["duplicate"])
        self.assertEqual(result["totals"]["packets"], 2)
        self.assertEqual(result["totals"]["duplicates"], 0)

    def test_new_batch_id_counts(self) -> None:
        self.store.ingest("s1", batch(rec(1)), batch_id=1, now=1.0)
        result = self.store.ingest("s1", batch(rec(2)), batch_id=2, now=2.0)
        self.assertFalse(result["duplicate"])
        self.assertEqual(result["totals"]["packets"], 2)

    def test_latency_and_jitter(self) -> None:
        # 发送与接收同一时钟：now = 1000s
        self.store.ingest(
            "s1",
            batch(
                rec(1, sent_ns=999_900_000_000),  # 100 ms
                rec(2, sent_ns=999_900_000_000),  # 100 ms
                rec(3, sent_ns=999_800_000_000),  # 200 ms → 抖动体现
            ),
            now=1000.0,
        )
        snap = self.store.snapshot("s1", now=1000.0)

        self.assertIsNotNone(snap["latency_ms"])
        self.assertAlmostEqual(snap["latency_ms"]["min_ms"], 100.0, places=3)
        self.assertAlmostEqual(snap["latency_ms"]["max_ms"], 200.0, places=3)
        self.assertAlmostEqual(snap["latency_ms"]["avg_ms"], 133.333, places=2)
        # 第一次间隔 delta=0，之后 delta=0.1s，抖动按 RFC3550 收敛
        self.assertGreater(snap["jitter_ms"], 0.0)

    def test_clock_skew_latency_is_ignored(self) -> None:
        # 发送时间戳比接收时刻还晚（两端未对时），延迟被过滤
        self.store.ingest("s1", batch(rec(1, sent_ns=2_000_000_000_000)), now=1.0)
        snap = self.store.snapshot("s1", now=1.0)
        self.assertIsNone(snap["latency_ms"])
        self.assertIsNone(snap["jitter_ms"])

    def test_headerless_batch(self) -> None:
        parsed = ParsedBatch(header=False, packets=5, bytes=7000)
        result = self.store.ingest("raw", parsed, now=5.0)
        totals = result["totals"]

        self.assertFalse(totals["header"])
        self.assertEqual(totals["packets"], 5)
        self.assertEqual(totals["bytes"], 7000)
        self.assertIsNone(totals["latency_ms"])
        self.assertEqual(totals["lost"], 0)

    def test_session_ttl_expiry(self) -> None:
        store = SessionStore(StoreConfig(session_ttl=10.0))
        store.ingest("s1", batch(rec(1)), now=1.0)
        self.assertIsNotNone(store.snapshot("s1", now=5.0))
        self.assertIsNone(store.snapshot("s1", now=12.0))

    def test_max_sessions_evicts_oldest(self) -> None:
        store = SessionStore(StoreConfig(max_sessions=2))
        store.ingest("a", batch(rec(1)), now=1.0)
        store.ingest("b", batch(rec(1)), now=2.0)
        store.ingest("c", batch(rec(1)), now=3.0)

        sessions = {item["session"] for item in store.list_sessions(now=3.0)}
        self.assertEqual(sessions, {"b", "c"})

    def test_seq_tracking_cap_marks_approx(self) -> None:
        store = SessionStore(StoreConfig(max_tracked_seqs=2))
        store.ingest("s1", batch(rec(1), rec(2), rec(3)), now=1.0)
        snap = store.snapshot("s1", now=1.0)
        self.assertTrue(snap["approx"])

    def test_reset_and_delete(self) -> None:
        self.store.ingest("s1", batch(rec(1)), now=1.0)
        self.assertTrue(self.store.reset("s1", now=2.0))
        self.assertEqual(self.store.snapshot("s1", now=2.0)["packets"], 0)

        self.assertTrue(self.store.delete("s1"))
        self.assertIsNone(self.store.snapshot("s1", now=2.0))
        self.assertFalse(self.store.delete("s1"))

    def test_invalid_session_names(self) -> None:
        for name in ("", " ", "-bad", "bad name", "x" * 129):
            with self.assertRaises(ValueError):
                self.store.ingest(name, batch(rec(1)))

    def test_health(self) -> None:
        self.store.ingest("s1", batch(rec(1)), now=time.time())
        health = self.store.health()
        self.assertTrue(health["ok"])
        self.assertEqual(health["sessions"], 1)
        self.assertEqual(health["tracked_sequences"], 1)


class ApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = SessionStore(StoreConfig())

    def test_ingest_ok(self) -> None:
        from tests.test_protocol import make_record

        body = make_record(1, 0, 64) + make_record(2, 0, 64)
        status, payload = handle_ingest(
            self.store,
            session="demo",
            proto="udp",
            peer="127.0.0.1:5000",
            batch_id="1",
            content_type="application/octet-stream",
            body=body,
            port="8080",
        )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["totals"]["packets"], 2)
        self.assertEqual(payload["totals"]["peers"], ["127.0.0.1:5000"])
        self.assertEqual(payload["totals"]["port"], 8080)
        self.assertEqual(payload["totals"]["ports"], [8080])

    def test_ingest_json_batch(self) -> None:
        body = b'{"header": true, "records": [[1, 0, 20], [2, 0, 20], [4, 0, 20]]}'
        status, payload = handle_ingest(
            self.store,
            session="json",
            proto="udp",
            peer="",
            batch_id="1",
            content_type="application/json; charset=utf-8",
            body=body,
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["totals"]["packets"], 3)
        self.assertEqual(payload["totals"]["lost"], 1)

    def test_ingest_requires_session(self) -> None:
        status, payload = handle_ingest(
            self.store,
            session="",
            proto="udp",
            peer="",
            batch_id="",
            content_type="application/octet-stream",
            body=b"x",
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "missing_session")

    def test_ingest_rejects_empty_and_oversized_body(self) -> None:
        status, payload = handle_ingest(
            self.store,
            session="demo",
            proto="udp",
            peer="",
            batch_id=None,
            content_type="application/octet-stream",
            body=b"",
        )
        self.assertEqual(status, 400)

        tiny_store = SessionStore(StoreConfig(max_body_bytes=16))
        status, payload = handle_ingest(
            tiny_store,
            session="demo",
            proto="udp",
            peer="",
            batch_id=None,
            content_type="application/octet-stream",
            body=b"x" * 32,
        )
        self.assertEqual(status, 413)
        self.assertEqual(payload["error"], "body_too_large")

    def test_ingest_rejects_invalid_batch(self) -> None:
        status, payload = handle_ingest(
            self.store,
            session="demo",
            proto="udp",
            peer="",
            batch_id=None,
            content_type="application/octet-stream",
            body=b"definitely-not-nettool",
        )
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_batch")

    def test_stats_list_and_detail(self) -> None:
        from tests.test_protocol import make_record

        handle_ingest(
            self.store,
            session="demo",
            proto="udp",
            peer="p",
            batch_id="1",
            content_type="application/octet-stream",
            body=make_record(1, 0, 20),
        )

        status, payload = handle_stats(self.store)
        self.assertEqual(status, 200)
        self.assertEqual(payload["count"], 1)
        self.assertEqual(payload["sessions"][0]["session"], "demo")

        status, payload = handle_stats(self.store, session="demo")
        self.assertEqual(status, 200)
        self.assertEqual(payload["session"]["packets"], 1)

        status, payload = handle_stats(self.store, session="nope")
        self.assertEqual(status, 404)

    def test_stats_full_returns_complete_snapshots(self) -> None:
        from tests.test_protocol import make_record

        handle_ingest(
            self.store,
            session="full",
            proto="udp",
            peer="p",
            batch_id="1",
            content_type="application/octet-stream",
            body=make_record(1, 0, 20) + make_record(2, 0, 20),
        )

        status, brief = handle_stats(self.store)
        self.assertEqual(status, 200)
        self.assertNotIn("latency_ms", brief["sessions"][0])

        status, full = handle_stats(self.store, full=True)
        self.assertEqual(status, 200)
        snapshot = full["sessions"][0]
        self.assertIn("latency_ms", snapshot)
        self.assertIn("out_of_order", snapshot)
        self.assertIn("avg_pps", snapshot)
        self.assertEqual(snapshot["packets"], 2)

    def test_reset_and_delete_handlers(self) -> None:
        status, payload = handle_reset(self.store, session="missing")
        self.assertEqual(status, 404)

        status, payload = handle_reset(self.store, session="", reset_all=True)
        self.assertEqual(status, 200)

        status, payload = handle_delete(self.store, session="", delete_all=True)
        self.assertEqual(status, 200)

    def test_health_handler(self) -> None:
        status, payload = handle_health(self.store)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])


if __name__ == "__main__":
    unittest.main()
