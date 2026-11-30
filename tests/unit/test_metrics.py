import json
from pathlib import Path
import tempfile
import unittest

from rudp.metrics import TransferMetrics


class MetricsTests(unittest.TestCase):
    def test_summary_contains_goodput_and_rtt(self) -> None:
        metrics = TransferMetrics(role="A", mode="sr", cc="reno", bytes_total=1000)
        metrics.bytes_delivered = 1000
        metrics.started_at -= 1.0
        metrics.observe_rtt(0.1)
        metrics.observe_rtt(0.3)

        summary = metrics.summary()

        self.assertEqual(summary["bytes_delivered"], 1000)
        self.assertGreaterEqual(summary["goodput_bytes_per_s"], 1000)
        self.assertEqual(summary["rtt_avg_ms"], 200)
        self.assertEqual(summary["rtt_samples"], 2)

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
