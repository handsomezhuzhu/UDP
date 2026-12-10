"""Run one A/B reliable-UDP scenario and store a reproducible summary.

Example:

    python scripts/run_scenario.py --scenario configs/loss-5pct.json \
        --mode sr --cc reno --size 262144 --out results/raw
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"


def free_udp_port(host: str = "127.0.0.1") -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def make_payload(path: Path, size: int, seed: int) -> str:
    """Create a deterministic file so runs are comparable."""

    block = hashlib.sha256(str(seed).encode()).digest()
    with path.open("wb") as stream:
        written = 0
        while written < size:
            chunk = hashlib.sha256(block + written.to_bytes(8, "big")).digest() * 32
            body = chunk[: min(len(chunk), size - written)]
            stream.write(body)
            written += len(body)
    return sha256_file(path)


def _endpoint_command(
    role: str,
    bind_port: int,
    peer_port: int | None,
    mode: str,
    cc: str,
    config: Path,
    log: Path,
    input_path: Path | None,
    output_path: Path | None,
    trace_path: Path | None = None,
) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "rudp_endpoint",
        "--role",
        role,
        "--bind",
        f"127.0.0.1:{bind_port}",
        "--mode",
        mode,
        "--cc",
        cc,
        "--config",
        str(config),
        "--log",
        str(log),
        "--close-timeout",
        "0.1",
        "--quiet",
    ]
    if peer_port is not None:
        command += ["--peer", f"127.0.0.1:{peer_port}"]
    if trace_path is not None:
        command += ["--trace", str(trace_path)]
    if input_path is not None:
        command += ["--input", str(input_path)]
    if output_path is not None:
        command += ["--output", str(output_path)]
    return command


def run_once(
    scenario: str,
    config: Path,
    mode: str,
    cc: str,
    size: int,
    out_dir: Path,
    repeat: int,
    seed: int,
    timeout: float,
    duplex: bool = False,
) -> dict[str, object]:
    run_id = f"{scenario}-{mode}-{cc}-r{repeat}"
    run_dir = out_dir / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    input_path = run_dir / "input.bin"
    output_a_path = run_dir / "received-by-a.bin"
    output_b_path = run_dir / "received-by-b.bin"
    input_hash = make_payload(input_path, size, seed)
    reverse_path = run_dir / "reverse-input.bin"
    reverse_hash = make_payload(reverse_path, max(1024, size // 4), seed + 1) if duplex else None

    a_port = free_udp_port()
    b_port = free_udp_port()
    b_log = run_dir / "b.json"
    a_log = run_dir / "a.json"
    a_trace = run_dir / "a-window.csv"
    b_trace = run_dir / "b-window.csv"
    environment = dict(os.environ)
    environment["PYTHONPATH"] = str(SRC_DIR)

    b_command = _endpoint_command(
        "B",
        b_port,
        None,
        mode,
        cc,
        config,
        b_log,
        reverse_path if duplex else None,
        output_b_path,
        trace_path=b_trace,
    )
    a_command = _endpoint_command(
        "A",
        a_port,
        b_port,
        mode,
        cc,
        config,
        a_log,
        input_path,
        output_a_path if duplex else None,
        trace_path=a_trace,
    )

    started = time.monotonic()
    b_process = subprocess.Popen(
        b_command,
        cwd=REPO_ROOT,
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    a_returncode = None
    a_stderr = ""
    try:
        time.sleep(0.4)
        try:
            a_result = subprocess.run(
                a_command,
                cwd=REPO_ROOT,
                env=environment,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            a_returncode = a_result.returncode
            a_stderr = a_result.stderr
        except subprocess.TimeoutExpired:
            a_stderr = f"endpoint A timed out after {timeout:g} s"
            b_process.kill()
        try:
            _, b_stderr = b_process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            b_process.kill()
            _, b_stderr = b_process.communicate()
            b_stderr += f"\nendpoint B timed out after {timeout:g} s"
    finally:
        if b_process.poll() is None:
            b_process.kill()
            b_process.communicate()
    elapsed = time.monotonic() - started

    def load(path: Path) -> dict | None:
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    a_summary = load(a_log)
    b_summary = load(b_log)
    received_ok = output_b_path.exists() and sha256_file(output_b_path) == input_hash
    reverse_ok = True
    if duplex:
        reverse_ok = (
            output_a_path.exists()
            and reverse_hash is not None
            and sha256_file(output_a_path) == reverse_hash
        )
    record = {
        "run_id": run_id,
        "scenario": scenario,
        "mode": mode,
        "cc": cc,
        "seed": seed,
        "size_bytes": size,
        "duplex": duplex,
        "input_sha256": input_hash,
        "received_sha256": sha256_file(output_b_path) if output_b_path.exists() else None,
        "forward_ok": received_ok,
        "reverse_ok": reverse_ok,
        "success": bool(received_ok and reverse_ok and a_returncode == 0 and b_process.returncode == 0),
        "a_returncode": a_returncode,
        "b_returncode": b_process.returncode,
        "wall_clock_s": round(elapsed, 3),
        "config": str(config),
        "a": a_summary,
        "b": b_summary,
        "a_stderr": a_stderr[-4000:],
        "b_stderr": b_stderr[-4000:],
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    (run_dir / "summary.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", default="no-loss", help="scenario name, used in the run id")
    parser.add_argument("--config", type=Path, default=Path("configs/no_loss.json"))
    parser.add_argument("--mode", choices=("stop", "gbn", "sr"), default="sr")
    parser.add_argument("--cc", choices=("none", "tahoe", "reno"), default="reno")
    parser.add_argument("--size", type=int, default=262144, help="file size in bytes")
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=180.0)
    parser.add_argument("--duplex", action="store_true", help="run both directions at once")
    parser.add_argument("--out", type=Path, default=Path("results/raw"))
    args = parser.parse_args(argv)

    config = args.config if args.config.is_absolute() else REPO_ROOT / args.config
    out_dir = args.out if args.out.is_absolute() else REPO_ROOT / args.out
    if not config.is_file():
        parser.error(f"configuration file not found: {config}")

    failures = 0
    for repeat in range(1, args.repeats + 1):
        record = run_once(
            args.scenario,
            config,
            args.mode,
            args.cc,
            args.size,
            out_dir,
            repeat,
            args.seed,
            args.timeout,
            duplex=args.duplex,
        )
        status = "ok" if record["success"] else "FAILED"
        goodput = None
        if isinstance(record["b"], dict):
            for transfer in record["b"].get("transfers", []):
                goodput = transfer.get("goodput_bytes_per_s")
        print(
            json.dumps(
                {
                    "run_id": record["run_id"],
                    "status": status,
                    "wall_clock_s": record["wall_clock_s"],
                    "goodput_bytes_per_s": goodput,
                },
                ensure_ascii=False,
            )
        )
        failures += 0 if record["success"] else 1
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
