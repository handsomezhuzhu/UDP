"""Aggregate ``results/raw/**/summary.json`` into one CSV table.

    python scripts/summarize_results.py --input results/raw --output results/tables/summary.csv
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
import statistics

REPO_ROOT = Path(__file__).resolve().parents[1]

COLUMNS = [
    "run_id",
    "scenario",
    "mode",
    "cc",
    "seed",
    "size_bytes",
    "duplex",
    "success",
    "forward_ok",
    "reverse_ok",
    "wall_clock_s",
    "role",
    "duration_ms",
    "goodput_bytes_per_s",
    "bytes_sent",
    "bytes_received",
    "data_packets_sent",
    "data_packets_received",
    "ack_packets_sent",
    "ack_packets_received",
    "retransmissions",
    "fast_retransmits",
    "timeouts",
    "duplicate_data",
    "out_of_order",
    "checksum_errors",
    "rtt_avg_ms",
    "rtt_min_ms",
    "rtt_max_ms",
    "cwnd_max",
    "rwnd_min",
    "rwnd_max",
]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("results/raw"))
    parser.add_argument("--output", type=Path, default=Path("results/tables/summary.csv"))
    args = parser.parse_args(argv)

    raw_dir = args.input if args.input.is_absolute() else REPO_ROOT / args.input
    output = args.output if args.output.is_absolute() else REPO_ROOT / args.output
    if not raw_dir.is_dir():
        parser.error(f"input directory does not exist: {raw_dir}")

    rows: list[dict[str, object]] = []
    for summary_path in sorted(raw_dir.rglob("summary.json")):
        try:
            record = json.loads(summary_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        for role_key in ("a", "b"):
            side = record.get(role_key)
            if not isinstance(side, dict):
                continue
            for transfer in side.get("transfers", []):
                row = {column: "" for column in COLUMNS}
                for column in (
                    "run_id",
                    "scenario",
                    "mode",
                    "cc",
                    "seed",
                    "size_bytes",
                    "duplex",
                    "success",
                    "forward_ok",
                    "reverse_ok",
                    "wall_clock_s",
                ):
                    row[column] = record.get(column, "")
                row["role"] = role_key.upper()
                for column in COLUMNS:
                    if column in transfer and row.get(column) == "":
                        row[column] = transfer[column]
                rows.append(row)

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    successes = sum(1 for row in rows if row.get("success") is True)
    goodputs = [
        float(row["goodput_bytes_per_s"])
        for row in rows
        if row.get("goodput_bytes_per_s") not in ("", None)
    ]
    print(f"rows={len(rows)} successes={successes} output={output}")
    if goodputs:
        print(
            "goodput_bytes_per_s: "
            f"mean={statistics.fmean(goodputs):.1f} "
            f"median={statistics.median(goodputs):.1f} "
            f"max={max(goodputs):.1f}"
        )
    return 0 if successes else 1


if __name__ == "__main__":
    raise SystemExit(main())
