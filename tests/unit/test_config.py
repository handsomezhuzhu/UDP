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


if __name__ == "__main__":
    unittest.main()
