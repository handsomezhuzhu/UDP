import hashlib
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class CliTests(unittest.TestCase):
    def _env(self) -> dict[str, str]:
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(SRC_DIR)
        return environment

    def test_help_lists_all_modes(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "rudp_endpoint", "--help"],
            cwd=REPO_ROOT,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 0)
        self.assertIn("stop", result.stdout)
        self.assertIn("gbn", result.stdout)
        self.assertIn("sr", result.stdout)

    def test_version_prints_the_protocol_version(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "rudp_endpoint", "--version"],
            cwd=REPO_ROOT,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=60,
        )

        self.assertEqual(result.returncode, 0)
        self.assertTrue(
            result.stdout.startswith("rudp "), f"unexpected output: {result.stdout!r}"
        )

    def test_missing_peer_is_a_usage_error(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "rudp_endpoint",
                "--role",
                "A",
                "--bind",
                "127.0.0.1:0",
                "--input",
                "README.md",
            ],
            cwd=REPO_ROOT,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--peer", result.stderr)

    def test_missing_input_file_is_a_usage_error(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "rudp_endpoint",
                "--role",
                "A",
                "--bind",
                "127.0.0.1:0",
                "--peer",
                "127.0.0.1:9",
                "--input",
                "does-not-exist.bin",
            ],
            cwd=REPO_ROOT,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("does not exist", result.stderr)

    def test_invalid_read_delay_is_a_usage_error(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "rudp_endpoint",
                "--role",
                "A",
                "--bind",
                "127.0.0.1:0",
                "--peer",
                "127.0.0.1:9",
                "--input",
                "README.md",
                "--read-delay-ms",
                "999999",
            ],
            cwd=REPO_ROOT,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--read-delay-ms", result.stderr)

    def test_invalid_ack_delay_is_a_usage_error(self) -> None:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "rudp_endpoint",
                "--role",
                "A",
                "--bind",
                "127.0.0.1:0",
                "--peer",
                "127.0.0.1:9",
                "--input",
                "README.md",
                "--ack-delay-ms=-1",
            ],
            cwd=REPO_ROOT,
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("--ack-delay-ms", result.stderr)

    def test_two_processes_transfer_a_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * 512)
            a_log = root / "a.json"
            b_log = root / "b.json"
            a_port = free_port()
            b_port = free_port()
            close_timeout = "0.1"
            config = REPO_ROOT / "configs" / "no_loss.json"

            receiver = subprocess.Popen(
                [
                    sys.executable, "-m", "rudp_endpoint",
                    "--role", "B",
                    "--bind", f"127.0.0.1:{b_port}",
                    "--output", str(target),
                    "--mode", "sr",
                    "--cc", "reno",
                    "--config", str(config),
                    "--log", str(b_log),
                    "--close-timeout", close_timeout,
                    "--quiet",
                ],
                cwd=REPO_ROOT,
                env=self._env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            time.sleep(0.5)
            sender = subprocess.run(
                [
                    sys.executable, "-m", "rudp_endpoint",
                    "--role", "A",
                    "--bind", f"127.0.0.1:{a_port}",
                    "--peer", f"127.0.0.1:{b_port}",
                    "--input", str(source),
                    "--mode", "sr",
                    "--cc", "reno",
                    "--config", str(config),
                    "--log", str(a_log),
                    "--close-timeout", close_timeout,
                    "--quiet",
                ],
                cwd=REPO_ROOT,
                env=self._env(),
                capture_output=True,
                text=True,
                timeout=120,
            )
            try:
                receiver.communicate(timeout=120)
            except subprocess.TimeoutExpired:
                receiver.kill()
                receiver.communicate()

            self.assertEqual(sender.returncode, 0, sender.stderr)
            self.assertEqual(receiver.returncode, 0)
            self.assertTrue(target.exists())
            self.assertEqual(
                hashlib.sha256(source.read_bytes()).digest(),
                hashlib.sha256(target.read_bytes()).digest(),
            )

            a_payload = json.loads(a_log.read_text(encoding="utf-8"))
            b_payload = json.loads(b_log.read_text(encoding="utf-8"))
            self.assertTrue(a_payload["ok"])
            self.assertTrue(b_payload["ok"])
            self.assertEqual(a_payload["transfers"][0]["bytes_delivered"], source.stat().st_size)
            self.assertEqual(b_payload["transfers"][0]["bytes_delivered"], source.stat().st_size)


if __name__ == "__main__":
    unittest.main()
