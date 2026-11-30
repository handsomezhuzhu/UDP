"""Run a scenario matrix and write one summary per repetition.

    python scripts/run_matrix.py --matrix configs/matrix.json --out results/raw
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from run_scenario import run_once  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, default=Path("configs/matrix.json"))
    parser.add_argument("--out", type=Path, default=Path("results/raw"))
    parser.add_argument("--only", help="run only scenarios whose name contains this text")
    parser.add_argument("--timeout", type=float, default=180.0)
    args = parser.parse_args(argv)

    matrix_path = args.matrix if args.matrix.is_absolute() else REPO_ROOT / args.matrix
    matrix = json.loads(matrix_path.read_text(encoding="utf-8-sig"))
    scenarios = matrix.get("scenarios", [])
    repetitions = int(matrix.get("repetitions", 1))
    if not isinstance(scenarios, list) or not scenarios:
        parser.error("matrix must contain a non-empty 'scenarios' list")
    out_dir = args.out if args.out.is_absolute() else REPO_ROOT / args.out

    failures = 0
    for scenario in scenarios:
        name = scenario["name"]
        if args.only and args.only not in name:
            continue
        config = scenario["config"]
        mode = scenario.get("mode", "sr")
        cc = scenario.get("cc", "reno")
        size = int(scenario.get("size", 262144))
        duplex = bool(scenario.get("duplex", False))
        for repeat in range(1, repetitions + 1):
            record = run_once(
                name,
                (REPO_ROOT / config),
                mode,
                cc,
                size,
                out_dir,
                repeat,
                int(scenario.get("seed", 1)),
                args.timeout,
                duplex=duplex,
            )
            failures += 0 if record["success"] else 1
            print(
                json.dumps(
                    {
                        "run_id": record["run_id"],
                        "success": record["success"],
                        "wall_clock_s": record["wall_clock_s"],
                    },
                    ensure_ascii=False,
                )
            )
    print(f"scenarios={len(scenarios)} repetitions={repetitions} failures={failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
