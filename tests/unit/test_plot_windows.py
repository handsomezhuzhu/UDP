import csv
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET

from rudp.metrics import TransferMetrics

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from plot_windows import main as plot_main  # noqa: E402
from plot_windows import read_trace, render_svg  # noqa: E402


class WindowSeriesTests(unittest.TestCase):
    def test_sampling_is_rate_limited(self) -> None:
        metrics = TransferMetrics(role="A", mode="sr", cc="reno")
        metrics.started_at -= 0.5
        metrics.observe_window(1200, 65536, 0)
        metrics.observe_window(2400, 65536, 1200)

        # Both calls happen within the throttle interval, so only the first
        # sample is kept. Without throttling a busy run would store one point
        # per ACK.
        self.assertEqual(len(metrics.window_series), 1)
        self.assertEqual(metrics.summary()["window_samples"], 1)

    def test_trace_csv_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nested" / "window.csv"
            metrics = TransferMetrics(role="A", mode="gbn", cc="tahoe")
            metrics.observe_window(1000, 8000, 0)
            metrics.write_trace(path)

            rows = read_trace(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["cwnd"], 1000.0)
            self.assertEqual(rows[0]["rwnd"], 8000.0)
            self.assertEqual(rows[0]["flight"], 0.0)


class PlotTests(unittest.TestCase):
    def test_render_svg_is_valid_xml(self) -> None:
        rows = [
            {"t": 0.0, "cwnd": 1200.0, "rwnd": 65536.0, "flight": 0.0},
            {"t": 100.0, "cwnd": 4800.0, "rwnd": 32000.0, "flight": 1200.0},
        ]
        svg = render_svg(rows, "unit test")

        root = ET.fromstring(svg)
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertIn("unit test", svg)

    def test_empty_trace_still_renders(self) -> None:
        root = ET.fromstring(render_svg([], "empty"))
        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")

    def test_main_writes_one_svg_per_trace(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run_dir = root / "run"
            run_dir.mkdir()
            trace = run_dir / "a-window.csv"
            trace.write_text(
                "elapsed_ms,cwnd_bytes,rwnd_bytes,flight_bytes\n"
                "0.000,1200,65536,0\n"
                "10.000,2400,65536,1200\n",
                encoding="utf-8",
            )
            # A duplex run also writes the receive direction with a suffix.
            receive_trace = run_dir / "a-window-receive.csv"
            receive_trace.write_text(
                "elapsed_ms,cwnd_bytes,rwnd_bytes,flight_bytes\n"
                "0.000,0,65536,0\n",
                encoding="utf-8",
            )
            figures = root / "figures"

            self.assertEqual(plot_main(["--input", str(root), "--output", str(figures)]), 0)
            produced = sorted(figures.glob("*.svg"))
            self.assertEqual(len(produced), 2)
            for figure in produced:
                ET.parse(figure)

    def test_main_reports_missing_traces(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.assertEqual(plot_main(["--input", str(root), "--output", str(root)]), 1)


if __name__ == "__main__":
    unittest.main()
