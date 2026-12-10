import csv
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from summarize_results import main as summarize_main  # noqa: E402
from summarize_results import write_aggregate  # noqa: E402


def row(scenario: str, role: str, goodput: str, retrans: str = "1") -> dict[str, object]:
    return {
        "scenario": scenario,
        "role": role,
        "mode": "sr",
        "cc": "reno",
        "size_bytes": "65536",
        "success": True,
        "goodput_bytes_per_s": goodput,
        "retransmissions": retrans,
        "timeouts": "0",
        "rtt_avg_ms": "1.5",
        "cwnd_max": "4096",
        "rwnd_min": "512",
        "wall_clock_s": "1.0",
    }


class AggregateTests(unittest.TestCase):
    def test_aggregate_reports_mean_and_stdev_per_scenario(self) -> None:
        rows = [
            row("T2", "A", "100.0"),
            row("T2", "A", "200.0"),
            row("T2", "A", "300.0"),
            row("T2", "B", "50.0"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "nested" / "aggregate.csv"
            write_aggregate(rows, target)

            with target.open(encoding="utf-8", newline="") as stream:
                table = {r["role"]: r for r in csv.DictReader(stream)}

        self.assertEqual(table["A"]["runs"], "3")
        self.assertEqual(table["A"]["goodput_mean"], "200.0")
        self.assertEqual(table["A"]["goodput_median"], "200.0")
        self.assertAlmostEqual(float(table["A"]["goodput_stdev"]), 100.0, places=1)
        # A single run has no standard deviation, and reporting 0.0 would
        # suggest the measurement was perfectly stable.
        self.assertEqual(table["B"]["goodput_stdev"], "")

    def test_summarize_writes_both_tables(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / "raw" / "run-1"
            run_dir.mkdir(parents=True)
            (run_dir / "summary.json").write_text(
                """{
  "run_id": "run-1", "scenario": "T0", "mode": "sr", "cc": "reno",
  "seed": 1, "size_bytes": 1024, "duplex": false, "success": true,
  "forward_ok": true, "reverse_ok": true, "wall_clock_s": 1.0,
  "a": {"transfers": [{"role": "A", "goodput_bytes_per_s": 100.0,
        "retransmissions": 0, "timeouts": 0}]},
  "b": {"transfers": [{"role": "B", "goodput_bytes_per_s": 90.0,
        "retransmissions": 0, "timeouts": 0}]}
}""",
                encoding="utf-8",
            )
            summary = root / "tables" / "summary.csv"
            aggregate = root / "tables" / "aggregate.csv"

            code = summarize_main(
                [
                    "--input", str(root / "raw"),
                    "--output", str(summary),
                    "--aggregate", str(aggregate),
                ]
            )

            self.assertEqual(code, 0)
            self.assertTrue(summary.exists())
            self.assertTrue(aggregate.exists())
            with aggregate.open(encoding="utf-8", newline="") as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual({r["role"] for r in rows}, {"A", "B"})
            with summary.open(encoding="utf-8", newline="") as stream:
                header = next(csv.reader(stream))
            self.assertIn("ack_delay_ms", header)
            self.assertIn("delayed_acks", header)


if __name__ == "__main__":
    unittest.main()
