import json
from pathlib import Path
import tempfile
import unittest
import warnings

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

    def test_payload_too_small_for_a_record_is_rejected(self) -> None:
        """A payload that cannot hold one record header is useless.

        It used to pass validation and then fail after the handshake, once
        per side, with a message about the application record header.
        """

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "transport": {
                            "max_payload": 21,
                            "receive_buffer_bytes": 64,
                        }
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(ValueError) as caught:
                load(path)

            self.assertIn("at least 22", str(caught.exception))

    def test_payload_at_the_floor_is_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "transport": {
                            "max_payload": 22,
                            "receive_buffer_bytes": 64,
                        }
                    }
                ),
                encoding="utf-8",
            )

            self.assertEqual(load(path).transport.max_payload, 22)

    def test_large_payload_warns_about_fragmentation(self) -> None:
        """A legal-but-fragmented MSS must warn, not fail."""

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "transport": {
                            "max_payload": 9000,
                            "receive_buffer_bytes": 65536,
                        }
                    }
                ),
                encoding="utf-8",
            )

            with self.assertWarns(RuntimeWarning) as caught:
                config = load(path)

            self.assertEqual(config.transport.max_payload, 9000)
            self.assertIn("fragmented", str(caught.warning))

    def test_recommended_payload_does_not_warn(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(
                json.dumps({"transport": {"max_payload": 1200}}),
                encoding="utf-8",
            )

            with warnings.catch_warnings():
                warnings.simplefilter("error")
                load(path)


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
