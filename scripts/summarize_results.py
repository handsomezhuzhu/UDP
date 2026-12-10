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
    "direction",
    "duration_ms",
    "goodput_bytes_per_s",
    "bytes_sent",
    "bytes_received",
    "data_packets_sent",
    "data_packets_received",
    "ack_packets_sent",
    "ack_packets_received",
    "ack_delay_ms",
    "delayed_acks",
    "retransmissions",
    "fast_retransmits",
    "timeouts",
    "duplicate_data",
    "out_of_order",
    "checksum_errors",
    "unknown_packets",
    "window_violations",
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
    parser.add_argument(
        "--aggregate",
        type=Path,
        default=Path("results/tables/aggregate.csv"),
        help="per-scenario statistics for the report tables",
    )
    args = parser.parse_args(argv)

    raw_dir = args.input if args.input.is_absolute() else REPO_ROOT / args.input
    output = args.output if args.output.is_absolute() else REPO_ROOT / args.output
    if not raw_dir.is_dir():
        parser.error(f"input directory does not exist: {raw_dir}")

    # A non-duplex run records the same transfer from both sides, so summing
    # every row would count each run twice and, worse, mix sender and receiver
    # clocks. One row per (run_id, role) already exists; throughput figures are
    # taken from the sender only, which is the side that defines the transfer's
    # completion time.
    rows: list[dict[str, object]] = []
    for summary_path in sorted(raw_dir.rglob("summary.json")):
        try:
            record = json.loads(summary_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            continue
        for role_key in ("a", "b"):
            side = record.get(role_key)
            transfers = side.get("transfers", []) if isinstance(side, dict) else []
            if not transfers and record.get("success") is False:
                # A timed-out endpoint may never write a transfer log. Its
                # attempt still counts in the completion rate.
                primary = "send" if role_key == "a" else "receive"
                transfers = [{"direction": primary}]
                if record.get("duplex"):
                    reverse = "receive" if primary == "send" else "send"
                    transfers.append({"direction": reverse})
            for transfer in transfers:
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
                # A receiver has no send-side measurement; label it so the
                # direction is unambiguous in the CSV.
                sent = transfer.get("data_packets_sent") or 0
                received = transfer.get("data_packets_received") or 0
                row["direction"] = transfer.get("direction", "send" if sent or not received else "receive")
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
    if args.aggregate is not None:
        target = args.aggregate if args.aggregate.is_absolute() else REPO_ROOT / args.aggregate
        write_aggregate(rows, target)
        print(f"aggregate={target}")
    return 0 if successes else 1


def _numbers(rows: list[dict[str, object]], column: str) -> list[float]:
    values: list[float] = []
    for row in rows:
        if row.get("success") is False:
            continue
        raw = row.get(column)
        if raw in ("", None):
            continue
        try:
            values.append(float(raw))
        except (TypeError, ValueError):
            continue
    return values


def write_aggregate(rows: list[dict[str, object]], target: Path) -> None:
    """Write per-scenario statistics for the report tables.

    The course requires each condition to run at least three times, so the
    report has to quote a spread, not a single run. Rows are grouped by
    scenario, role and direction; ``stdev`` is left empty for a single run
    because a standard deviation of one sample is not defined.

    Only send-direction rows carry a throughput figure: the receive-side
    numbers describe the same transfer from the other end of the socket, and
    averaging the two together counts every run twice.
    """

    groups: dict[tuple[str, str, str], list[dict[str, object]]] = {}
    for row in rows:
        key = (
            str(row.get("scenario", "")),
            str(row.get("role", "")),
            str(row.get("direction", "")),
        )
        groups.setdefault(key, []).append(row)

    columns = [
        "scenario",
        "role",
        "direction",
        "mode",
        "cc",
        "runs",
        "successes",
        "size_bytes",
        "goodput_mean",
        "goodput_median",
        "goodput_stdev",
        "retransmissions_mean",
        "timeouts_mean",
        "rtt_avg_mean",
        "cwnd_max_mean",
        "rwnd_min_mean",
        "wall_clock_mean",
    ]
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=columns)
        writer.writeheader()
        for (scenario, role, direction), group in sorted(groups.items()):
            goodputs = _numbers(group, "goodput_bytes_per_s")
            wall = _numbers(group, "wall_clock_s")
            writer.writerow(
                {
                    "scenario": scenario,
                    "role": role,
                    "direction": direction,
                    "mode": group[0].get("mode", ""),
                    "cc": group[0].get("cc", ""),
                    "runs": len(group),
                    "successes": sum(1 for row in group if row.get("success") is True),
                    "size_bytes": group[0].get("size_bytes", ""),
                    "goodput_mean": round(statistics.fmean(goodputs), 1) if goodputs else "",
                    "goodput_median": round(statistics.median(goodputs), 1) if goodputs else "",
                    "goodput_stdev": (
                        round(statistics.stdev(goodputs), 1) if len(goodputs) > 1 else ""
                    ),
                    "retransmissions_mean": _mean(group, "retransmissions"),
                    "timeouts_mean": _mean(group, "timeouts"),
                    "rtt_avg_mean": _mean(group, "rtt_avg_ms"),
                    "cwnd_max_mean": _mean(group, "cwnd_max"),
                    "rwnd_min_mean": _mean(group, "rwnd_min"),
                    "wall_clock_mean": round(statistics.fmean(wall), 3) if wall else "",
                }
            )


def _mean(rows: list[dict[str, object]], column: str) -> str:
    values = _numbers(rows, column)
    return f"{statistics.fmean(values):.1f}" if values else ""


if __name__ == "__main__":
    raise SystemExit(main())
