"""Turn window traces into SVG curves without third-party plotting libraries.

    python scripts/plot_windows.py --input results/raw --output results/figures

Every ``*-window.csv`` written by ``run_scenario.py`` (via ``--trace``) becomes
one SVG file. The script is deliberately dependency free: the course report
must be reproducible on a machine that only has the Python standard library,
and an SVG is directly embeddable in a PDF report.
"""

from __future__ import annotations

import argparse
import csv
import re
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]

WIDTH = 720
HEIGHT = 360
PADDING_LEFT = 70
PADDING_RIGHT = 20
PADDING_TOP = 40
PADDING_BOTTOM = 50


def read_trace(path: Path) -> list[dict[str, float]]:
    rows: list[dict[str, float]] = []
    with path.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            try:
                rows.append(
                    {
                        "t": float(row["elapsed_ms"]),
                        "cwnd": float(row["cwnd_bytes"]),
                        "rwnd": float(row["rwnd_bytes"]),
                        "flight": float(row["flight_bytes"]),
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
    return rows


def _points(
    rows: list[dict[str, float]],
    key: str,
    max_t: float,
    max_v: float,
) -> str:
    plot_width = WIDTH - PADDING_LEFT - PADDING_RIGHT
    plot_height = HEIGHT - PADDING_TOP - PADDING_BOTTOM
    coordinates = []
    for row in rows:
        x = PADDING_LEFT + (row["t"] / max_t if max_t else 0.0) * plot_width
        y = PADDING_TOP + plot_height - (row[key] / max_v if max_v else 0.0) * plot_height
        coordinates.append(f"{x:.1f},{y:.1f}")
    return " ".join(coordinates)


def render_svg(rows: list[dict[str, float]], title: str) -> str:
    if not rows:
        rows = [{"t": 0.0, "cwnd": 0.0, "rwnd": 0.0, "flight": 0.0}]
    max_t = max(row["t"] for row in rows) or 1.0
    max_v = max(row["cwnd"] for row in rows) or 1.0
    max_v = max(max_v, max(row["rwnd"] for row in rows), 1.0)

    plot_height = HEIGHT - PADDING_TOP - PADDING_BOTTOM
    grid = []
    for step in range(0, 5):
        y = PADDING_TOP + plot_height * step / 4
        value = max_v * (4 - step) / 4
        grid.append(
            f'<line x1="{PADDING_LEFT}" y1="{y:.1f}" x2="{WIDTH - PADDING_RIGHT}" '
            f'y2="{y:.1f}" stroke="#e0e0e0" stroke-width="1"/>'
        )
        grid.append(
            f'<text x="{PADDING_LEFT - 8}" y="{y + 4:.1f}" font-size="11" '
            f'fill="#666" text-anchor="end">{int(value)}</text>'
        )
    return "\n".join(
        [
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" '
            f'viewBox="0 0 {WIDTH} {HEIGHT}">',
            '<rect width="100%" height="100%" fill="#ffffff"/>',
            f'<text x="{WIDTH // 2}" y="24" font-size="14" fill="#222" '
            f'text-anchor="middle">{title}</text>',
            *grid,
            f'<polyline fill="none" stroke="#1f77b4" stroke-width="2" '
            f'points="{_points(rows, "cwnd", max_t, max_v)}"/>',
            f'<polyline fill="none" stroke="#d62728" stroke-width="2" '
            f'points="{_points(rows, "rwnd", max_t, max_v)}"/>',
            f'<text x="{PADDING_LEFT}" y="{HEIGHT - 16}" font-size="11" fill="#666">'
            f"0 ms</text>",
            f'<text x="{WIDTH - PADDING_RIGHT}" y="{HEIGHT - 16}" font-size="11" '
            f'fill="#666" text-anchor="end">{int(max_t)} ms</text>',
            f'<text x="{PADDING_LEFT}" y="{PADDING_TOP - 12}" font-size="11" '
            f'fill="#1f77b4">cwnd</text>',
            f'<text x="{PADDING_LEFT + 60}" y="{PADDING_TOP - 12}" font-size="11" '
            f'fill="#d62728">rwnd</text>',
            "</svg>",
        ]
    )


SERIES_COLORS = ("#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#8c564b")


def render_comparison(
    series: list[tuple[str, list[dict[str, float]]]],
    title: str,
    key: str = "cwnd",
) -> str:
    """Draw several traces on one set of axes.

    The course report needs a Tahoe-vs-Reno cwnd curve; one figure per run
    cannot show that, so this puts every series on the same axes with a
    shared scale and a legend.
    """

    series = [(name, rows) for name, rows in series if rows]
    if not series:
        series = [("(empty)", [{"t": 0.0, "cwnd": 0.0, "rwnd": 0.0, "flight": 0.0}])]
    max_t = max(row["t"] for _, rows in series for row in rows) or 1.0
    max_v = max(row[key] for _, rows in series for row in rows) or 1.0

    plot_height = HEIGHT - PADDING_TOP - PADDING_BOTTOM
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" '
        f'viewBox="0 0 {WIDTH} {HEIGHT}">',
        '<rect width="100%" height="100%" fill="#ffffff"/>',
        f'<text x="{WIDTH // 2}" y="24" font-size="14" fill="#222" '
        f'text-anchor="middle">{title}</text>',
    ]
    for step in range(0, 5):
        y = PADDING_TOP + plot_height * step / 4
        value = max_v * (4 - step) / 4
        parts.append(
            f'<line x1="{PADDING_LEFT}" y1="{y:.1f}" x2="{WIDTH - PADDING_RIGHT}" '
            f'y2="{y:.1f}" stroke="#e0e0e0" stroke-width="1"/>'
        )
        parts.append(
            f'<text x="{PADDING_LEFT - 8}" y="{y + 4:.1f}" font-size="11" '
            f'fill="#666" text-anchor="end">{int(value)}</text>'
        )
    for index, (name, rows) in enumerate(series):
        color = SERIES_COLORS[index % len(SERIES_COLORS)]
        parts.append(
            f'<polyline fill="none" stroke="{color}" stroke-width="2" '
            f'points="{_points(rows, key, max_t, max_v)}"/>'
        )
        legend_y = PADDING_TOP - 12 + index * 14
        parts.append(
            f'<text x="{WIDTH - PADDING_RIGHT - 160}" y="{legend_y}" font-size="11" '
            f'fill="{color}">{name}</text>'
        )
    parts.extend(
        [
            f'<text x="{PADDING_LEFT}" y="{HEIGHT - 16}" font-size="11" fill="#666">'
            f"0 ms</text>",
            f'<text x="{WIDTH - PADDING_RIGHT}" y="{HEIGHT - 16}" font-size="11" '
            f'fill="#666" text-anchor="end">{int(max_t)} ms</text>',
            "</svg>",
        ]
    )
    return "\n".join(parts)


# Run directories are named ``<scenario>-<mode>-<cc>-r<repeat>``. Splitting on
# that suffix is what lets Tahoe and Reno land on the same chart.
RUN_NAME = re.compile(r"^(?P<scenario>.+)-(?P<mode>[a-z]+)-(?P<cc>[a-z]+)-r(?P<repeat>\d+)$")


def _scenario_of(trace: Path) -> str:
    match = RUN_NAME.match(trace.parent.name)
    return match.group("scenario") if match else trace.parent.name


def _group_key(scenario: str, prefix: int | None) -> str:
    """Reduce a scenario name to the group the report wants to compare.

    ``T3-cc-tahoe`` and ``T3-cc-reno`` are the same experiment with one
    parameter changed; ``--compare-prefix 2`` collapses both to ``T3-cc`` so
    their cwnd curves share one chart. Without it every scenario keeps its
    own figure, which is the right default for the unrelated ones.
    """

    if prefix is None:
        return scenario
    return "-".join(scenario.split("-")[: max(1, prefix)])


def _group_runs(traces: list[Path], prefix: int | None = None) -> dict[str, list[Path]]:
    """Group traces by scenario so one figure can compare equivalent runs.

    A trace lives at ``<run>/a-window.csv`` and the run directory encodes the
    scenario, ARQ mode, congestion algorithm and repetition. Grouping by the
    scenario prefix is what puts ``T3-cc-tahoe`` and ``T3-cc-reno`` curves on
    the same axes; grouping by the full directory name would give one chart
    per run, which cannot answer a comparison question.
    """

    groups: dict[str, list[Path]] = {}
    for trace in traces:
        # Only the sending side records a cwnd; a receiver writes zeros by
        # construction. Filtering on content (rather than the file name) also
        # covers duplex runs, where both endpoints send and the receive side
        # is written to a differently suffixed file.
        if not any(row["cwnd"] > 0 for row in read_trace(trace)):
            continue
        groups.setdefault(_group_key(_scenario_of(trace), prefix), []).append(trace)
    return groups


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, default=Path("results/raw"))
    parser.add_argument("--output", type=Path, default=Path("results/figures"))
    parser.add_argument(
        "--compare",
        action="store_true",
        help="also draw one overlaid cwnd chart per scenario (all runs and repetitions)",
    )
    parser.add_argument(
        "--compare-prefix",
        type=int,
        default=None,
        help=(
            "group comparison charts by the first N dash-separated tokens of the "
            "scenario name, so variants such as T3-cc-tahoe and T3-cc-reno share "
            "one chart (try 2)"
        ),
    )
    parser.add_argument(
        "--compare-key",
        default="cwnd",
        choices=("cwnd", "rwnd", "flight"),
        help="which column the comparison chart plots (default: cwnd)",
    )
    args = parser.parse_args(argv)

    raw_dir = args.input if args.input.is_absolute() else REPO_ROOT / args.input
    out_dir = args.output if args.output.is_absolute() else REPO_ROOT / args.output
    if not raw_dir.is_dir():
        parser.error(f"input directory does not exist: {raw_dir}")

    # Duplex runs write the receive direction as ``<role>-window-receive.csv``,
    # so the pattern has to allow a suffix after "-window".
    traces = sorted(raw_dir.rglob("*-window*.csv"))
    if not traces:
        print("no window traces found; rerun scenarios with scripts/run_scenario.py")
        return 1

    out_dir.mkdir(parents=True, exist_ok=True)
    for trace in traces:
        rows = read_trace(trace)
        title = f"{trace.parent.name} / {trace.stem}"
        target = out_dir / f"{trace.parent.name}-{trace.stem}.svg"
        target.write_text(render_svg(rows, title), encoding="utf-8")
        print(f"{target} samples={len(rows)}")
    comparisons = 0
    if args.compare:
        for scenario, group in sorted(_group_runs(traces, args.compare_prefix).items()):
            series = [(f"{trace.parent.name} / {trace.stem}", read_trace(trace)) for trace in group]
            target = out_dir / f"compare-{scenario}-{args.compare_key}.svg"
            target.write_text(
                render_comparison(
                    series,
                    f"{scenario} / {args.compare_key} over time",
                    key=args.compare_key,
                ),
                encoding="utf-8",
            )
            comparisons += 1
            print(f"{target} series={len(series)}")
    print(f"figures={len(traces) + comparisons} output={out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
