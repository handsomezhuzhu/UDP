import json
from pathlib import Path
import tempfile
import unittest

from rudp.config import Config, TimerConfig, load, with_ack_delay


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

    def _load_timer(self, timer: dict) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps({"timer": timer}), encoding="utf-8")
            load(path)

    def test_rejects_ack_delay_above_limit(self) -> None:
        with self.assertRaisesRegex(ValueError, "ack_delay_ms must be between"):
            self._load_timer({"ack_delay_ms": 600, "min_rto_ms": 1000})

    def test_rejects_ack_delay_not_below_min_rto(self) -> None:
        with self.assertRaisesRegex(ValueError, "smaller than min_rto_ms"):
            self._load_timer({"ack_delay_ms": 200, "min_rto_ms": 200})

    def test_rejects_negative_ack_delay(self) -> None:
        with self.assertRaises(ValueError):
            self._load_timer({"ack_delay_ms": -1})

    def test_accepts_ack_delay_below_min_rto(self) -> None:
        self._load_timer({"ack_delay_ms": 10, "min_rto_ms": 200})

    def test_ack_delay_override_is_validated(self) -> None:
        self.assertEqual(with_ack_delay(Config(), 10).timer.ack_delay_ms, 10)
        self.assertIs(with_ack_delay(Config(), None).timer, Config().timer)
        with self.assertRaises(ValueError):
            with_ack_delay(Config(), 200)

    def test_accepts_utf8_bom_from_windows_editors(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps({"transport": {"max_payload": 700}}),
                encoding="utf-8-sig",
            )

            self.assertEqual(load(path).transport.max_payload, 700)


class DirectConfigValidationTests(unittest.TestCase):
    def test_config_built_in_python_is_validated_without_override(self) -> None:
        # PR #7 review: a Config passed straight to TransferSession/transfer()
        # must not bypass the ack delay limits.
        too_long = Config(timer=TimerConfig(ack_delay_ms=600))
        with self.assertRaisesRegex(ValueError, "ack_delay_ms"):
            with_ack_delay(too_long, None)

    def test_transfer_session_rejects_invalid_direct_config(self) -> None:
        from rudp.file_transfer import TransferSession

        with self.assertRaisesRegex(ValueError, "ack_delay_ms"):
            TransferSession(None, Config(timer=TimerConfig(ack_delay_ms=600)), "sr")

if __name__ == "__main__":
    unittest.main()
