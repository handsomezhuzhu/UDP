import hashlib
from pathlib import Path
import tempfile
import unittest

from rudp.application.records import (
    ApplicationRecord,
    RecordKind,
    encode as encode_record,
    make_file_meta,
)
from rudp.file_transfer import (
    FileAssembler,
    InboundStream,
    OutboundStream,
    TransferError,
    _record_stream,
)


class OutboundStreamTests(unittest.TestCase):
    def test_metadata_must_fit_in_one_payload(self) -> None:
        """A too-small payload must fail locally with an actionable message."""

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "a-very-long-file-name-for-the-test.bin"
            source.write_bytes(b"x" * 16)

            with self.assertRaises(TransferError) as caught:
                OutboundStream(source, chunk_size=8)

            message = str(caught.exception)
            self.assertIn("max_payload", message)
            self.assertIn("FILE_META", message)

    def test_close_releases_the_input_file(self) -> None:
        """The generator holds the file open, so close() has to run."""

        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.bin"
            source.write_bytes(b"x" * 4096)
            stream = OutboundStream(source, chunk_size=512)
            stream.next_record()

            stream.close()

            # On Windows an unclosed handle makes the file undeletable.
            source.unlink()


class FileAssemblerTests(unittest.TestCase):
    def test_chunks_are_hashed_and_renamed_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "target.bin"
            body = b"reliable udp payload" * 100
            digest = hashlib.sha256(body).digest()
            assembler = FileAssembler(output, 7, len(body), digest)
            temporary = assembler.temporary

            assembler.write_chunk(0, body[:1000])
            assembler.write_chunk(1000, body[1000:])
            assembler.finish(len(body), digest)

            self.assertTrue(assembler.finished)
            self.assertEqual(output.read_bytes(), body)
            self.assertFalse(temporary.exists())

    def test_digest_mismatch_leaves_no_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "target.bin"
            body = b"x" * 64
            wrong = hashlib.sha256(b"other").digest()
            assembler = FileAssembler(output, 8, len(body), wrong)

            assembler.write_chunk(0, body)
            with self.assertRaises(TransferError):
                assembler.finish(len(body), wrong)
            assembler.abort()

            self.assertFalse(output.exists())
            self.assertFalse(assembler.temporary.exists())

    def test_offset_mismatch_and_overflow_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "target.bin"
            digest = hashlib.sha256(b"abc").digest()
            assembler = FileAssembler(output, 9, 3, digest)

            with self.assertRaises(TransferError):
                assembler.write_chunk(1, b"a")
            with self.assertRaises(TransferError):
                assembler.write_chunk(0, b"abcd")
            assembler.abort()

    def test_output_directory_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            digest = hashlib.sha256(b"").digest()
            with self.assertRaises(TransferError):
                FileAssembler(Path(directory), 1, 0, digest)


class InboundStreamTests(unittest.TestCase):
    def test_stream_reassembles_a_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * 10)

            stream = InboundStream(target)
            for payload in _record_stream(
                source, 123, source.stat().st_size,
                hashlib.sha256(source.read_bytes()).digest(), 700,
            ):
                stream.feed(payload)

            self.assertTrue(stream.done)
            self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_unsafe_file_name_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target.bin"
            stream = InboundStream(target)
            digest = hashlib.sha256(b"").digest()

            for name in ("../escape.bin", "nested/file.bin", "..", "."):
                with self.assertRaises(TransferError):
                    stream.feed(encode_record(make_file_meta(1, name, 0, digest)))

    def test_chunks_before_meta_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "target.bin"
            stream = InboundStream(target)
            record = ApplicationRecord(RecordKind.FILE_CHUNK, 1, 0, 4, b"data")

            with self.assertRaises(TransferError):
                stream.feed(encode_record(record))


if __name__ == "__main__":
    unittest.main()
