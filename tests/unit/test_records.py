import hashlib
import unittest

from rudp.application.records import (
    RecordKind,
    decode,
    encode,
    make_file_meta,
    parse_file_meta,
)


class ApplicationRecordTests(unittest.TestCase):
    def test_file_meta_round_trip(self) -> None:
        digest = hashlib.sha256(b"payload").digest()
        record = make_file_meta(7, "sample.bin", 7, digest)

        decoded = decode(encode(record))

        self.assertEqual(decoded.kind, RecordKind.FILE_META)
        self.assertEqual(parse_file_meta(decoded), ("sample.bin", digest))

    def test_short_record_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            decode(b"short")


if __name__ == "__main__":
    unittest.main()
