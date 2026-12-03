import struct
import unittest

from tests import ROOT  # noqa: F401  确保包路径被初始化

from nettool_ingest.protocol import (
    HEADER_STRUCT,
    MAGIC,
    ProtocolError,
    decode_json,
    parse_binary_batch,
    parse_headerless_batch,
    parse_json_batch,
)
from nettool_ingest.api import parse_ingest_body


def make_record(seq: int, sent_ns: int = 0, size: int = 64, declared=None, magic=None) -> bytes:
    body = bytes((seq + i) & 0xFF for i in range(size - 20))
    header = HEADER_STRUCT.pack(
        MAGIC if magic is None else magic,
        seq,
        sent_ns,
        size if declared is None else declared,
    )
    return header + body


class BinaryBatchTests(unittest.TestCase):
    def test_parses_multiple_records(self) -> None:
        body = make_record(1, 1_700_000_000_000_000_000, 100)
        body += make_record(2, 1_700_000_000_100_000_000, 1400)

        batch = parse_binary_batch(body)

        self.assertTrue(batch.header)
        self.assertEqual(batch.packets, 2)
        self.assertEqual(batch.bytes, 1500)
        self.assertEqual(batch.invalid, 0)
        self.assertEqual([r.seq for r in batch.records], [1, 2])
        self.assertEqual([r.size for r in batch.records], [100, 1400])
        self.assertEqual(batch.records[1].sent_ns, 1_700_000_000_100_000_000)

    def test_rejects_non_nettool_payload(self) -> None:
        with self.assertRaises(ProtocolError):
            parse_binary_batch(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n")

    def test_rejects_too_short_payload(self) -> None:
        with self.assertRaises(ProtocolError):
            parse_binary_batch(b"NTK1")

    def test_rejects_invalid_declared_size(self) -> None:
        with self.assertRaises(ProtocolError):
            parse_binary_batch(make_record(1, declared=10))

    def test_truncated_tail_is_flagged_not_counted(self) -> None:
        body = make_record(1, size=64) + make_record(2, size=64)[:-10]

        batch = parse_binary_batch(body)

        self.assertEqual(batch.packets, 1)
        self.assertEqual(batch.invalid, 1)
        self.assertEqual(batch.trailing_bytes, 54)

    def test_garbage_after_valid_records_is_flagged(self) -> None:
        body = make_record(1, size=64) + b"garbage-that-is-long-enough"

        batch = parse_binary_batch(body)

        self.assertEqual(batch.packets, 1)
        self.assertEqual(batch.invalid, 1)

    def test_headerless_batch(self) -> None:
        batch = parse_headerless_batch(b"\x00" * 512, 4)
        self.assertFalse(batch.header)
        self.assertEqual(batch.packets, 4)
        self.assertEqual(batch.bytes, 512)

    def test_headerless_requires_packet_count(self) -> None:
        with self.assertRaises(ProtocolError):
            parse_headerless_batch(b"\x00" * 8, None)

    def test_json_batch_arrays_and_objects(self) -> None:
        payload = {
            "header": True,
            "records": [
                [1, 1000, 20],
                {"seq": 2, "sent_ns": 2000, "size": 30},
            ],
        }
        batch = parse_json_batch(payload)
        self.assertEqual([r.seq for r in batch.records], [1, 2])
        self.assertEqual(batch.bytes, 50)

    def test_json_headerless(self) -> None:
        batch = parse_json_batch({"header": False, "packets": 10, "bytes": 14000})
        self.assertFalse(batch.header)
        self.assertEqual((batch.packets, batch.bytes), (10, 14000))

    def test_json_invalid_record_shape(self) -> None:
        with self.assertRaises(ProtocolError):
            parse_json_batch({"header": True, "records": [[1, 2]]})

    def test_decode_json_rejects_garbage(self) -> None:
        with self.assertRaises(ProtocolError):
            decode_json(b"{not json")

    def test_parse_ingest_body_selects_parser(self) -> None:
        binary = make_record(1, size=40)
        parsed = parse_ingest_body(
            binary,
            content_type="application/octet-stream",
            header_hint=None,
            packets_hint=None,
            max_records=10,
        )
        self.assertTrue(parsed.header)

        json_body = b'{"header": true, "records": [[7, 0, 20]]}'
        parsed = parse_ingest_body(
            json_body,
            content_type="application/json; charset=utf-8",
            header_hint=None,
            packets_hint=None,
            max_records=10,
        )
        self.assertEqual(parsed.records[0].seq, 7)

        parsed = parse_ingest_body(
            b"raw-bytes",
            content_type="application/octet-stream",
            header_hint="0",
            packets_hint="3",
            max_records=10,
        )
        self.assertFalse(parsed.header)
        self.assertEqual(parsed.packets, 3)

    def test_parse_ingest_body_enforces_record_cap(self) -> None:
        body = make_record(1, size=20) * 3
        with self.assertRaises(ProtocolError):
            parse_ingest_body(
                body,
                content_type="application/octet-stream",
                header_hint=None,
                packets_hint=None,
                max_records=2,
            )


if __name__ == "__main__":
    unittest.main()
