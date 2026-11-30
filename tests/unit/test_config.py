import json
from pathlib import Path
import tempfile
import unittest

from rudp.config import load


class ConfigTests(unittest.TestCase):
    def test_loads_json_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps({"transport": {"max_payload": 1000}}),
                encoding="utf-8",
            )

            config = load(path)

        self.assertEqual(config.transport.max_payload, 1000)

    def test_rejects_invalid_rate(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps({"fault_injection": {"drop_rate": 2}}),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError):
                load(path)

    def test_rejects_payload_that_cannot_fit_a_udp_datagram(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps({"transport": {"max_payload": 70000}}),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError):
                load(path)

    def test_rejects_non_positive_idle_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps({"transport": {"idle_timeout_ms": 0}}),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError):
                load(path)

    def test_accepts_utf8_bom_from_windows_editors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps({"transport": {"max_payload": 700}}),
                encoding="utf-8-sig",
            )

            self.assertEqual(load(path).transport.max_payload, 700)


if __name__ == "__main__":
    unittest.main()
