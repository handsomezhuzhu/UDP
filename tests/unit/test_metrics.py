import json
from pathlib import Path
import tempfile
import unittest

from rudp.metrics import TransferMetrics


class MetricsTests(unittest.TestCase):
    def test_summary_contains_goodput_and_rtt(self) -> None:
        metrics = TransferMetrics(role="A", mode="sr", cc="reno", bytes_total=1000)
        metrics.bytes_delivered = 1000
        # Pin both timestamps so the goodput assertion cannot depend on how
        # fast the test machine happens to be.
        metrics.started_at = 1000.0
        metrics.finished_at = 1002.0
        metrics.observe_rtt(0.1)
        metrics.observe_rtt(0.3)

        summary = metrics.summary()

        self.assertEqual(summary["bytes_delivered"], 1000)
        self.assertEqual(summary["duration_ms"], 2000.0)
        self.assertEqual(summary["goodput_bytes_per_s"], 500.0)
        self.assertEqual(summary["rtt_avg_ms"], 200)
        self.assertEqual(summary["rtt_samples"], 2)

    def test_summary_reports_delayed_ack_fields(self) -> None:
        metrics = TransferMetrics(role="B", mode="sr", cc="reno")
        summary = metrics.summary()
        self.assertEqual(summary["ack_delay_ms"], 0)
        self.assertEqual(summary["delayed_acks"], 0)

        metrics.ack_delay_ms = 10
        metrics.delayed_acks = 3
        summary = metrics.summary()
        self.assertEqual(summary["ack_delay_ms"], 10)
        self.assertEqual(summary["delayed_acks"], 3)

    def test_write_json_is_utf8_and_serializable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "summary.json"
            metrics = TransferMetrics(role="B", mode="gbn", cc="tahoe")
            metrics.write_json(path)

            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["role"], "B")
            self.assertEqual(payload["mode"], "gbn")


if __name__ == "__main__":
    unittest.main()
