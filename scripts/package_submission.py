"""Build the submission archive the course asks for.

The requirement is a zip named ``组号-组长姓名.zip`` containing the technical
report PDF, the slides, the contribution statement and the source for both
endpoints. This script assembles that layout from what exists in the
repository, and says plainly what is still missing instead of shipping an
archive that silently omits half of it.

    python scripts/package_submission.py --group 12 --leader 林洪宽
    python scripts/package_submission.py --group 12 --leader 林洪宽 --check
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys
import tempfile
import zipfile

REPO_ROOT = Path(__file__).resolve().parents[1]

# Everything the running programs need, per submission requirement "A、B 源
# 代码可以按运行点单独说明和运行".
SOURCE_FILES = (
    "src/rudp_endpoint.py",
    "pyproject.toml",
    "README.md",
    "configs",
    "src/rudp",
)
EXTRA_FILES = (
    "CHANGELOG.md",
    "docs",
    "tests",
    "scripts",
)

ENDPOINT_NOTE = """# {role} 端运行说明

本目录是运行点 {role} 的完整源代码。A、B 使用同一个程序，通过 `--role` 区分。

## 安装（推荐）

在本目录执行：

    python -m pip install --no-deps .

安装后 `rudp-endpoint` 命令可直接使用。也可以不安装，直接用随附的启动脚本。

## 运行

Windows（本目录下执行，参数与直接运行完全相同）：

    .\\run.ps1 {short_command}

Linux / macOS：

    ./run.sh {short_command}

不安装也不使用脚本时，手动设置源码路径即可：

    $env:PYTHONPATH = "src"; python -m rudp_endpoint {short_command}

（等价的完整写法：`{command}`）

上面命令里的 `B端IP`、`待发送文件`、`接收文件` 需要替换成实际值，例如
`--peer 192.168.56.12:9002 --input testdata/sample.bin`。

## 说明

- 报文格式、序号语义、ACK 规则见 `docs/protocol.md`
- 算法（停等 / GBN / SR、流量控制、拥塞控制、RTT）见 `docs/algorithms.md`
- 测试与实验设计见 `docs/testing.md`
- 配置项见 `configs/`，`--config` 可换成 `loss-5pct.json` 等复现场景
"""

COMMANDS = {
    "A": (
        "python -m rudp_endpoint --role A --bind 0.0.0.0:9001 "
        "--peer B端IP:9002 --input 待发送文件 --mode sr --cc reno "
        "--config configs/no_loss.json --log a.json --trace a-window.csv"
    ),
    "B": (
        "python -m rudp_endpoint --role B --bind 0.0.0.0:9002 "
        "--output 接收文件 --mode sr --cc reno "
        "--config configs/no_loss.json --log b.json --trace b-window.csv"
    ),
}

# Placeholders are plain tokens: "<...>" would be parsed as a redirection
# operator by PowerShell and as a here-doc marker by a shell.
SHORT_COMMANDS = {
    "A": (
        "--role A --bind 0.0.0.0:9001 --peer B端IP:9002 "
        "--input 待发送文件 --mode sr --cc reno --config configs/no_loss.json"
    ),
    "B": (
        "--role B --bind 0.0.0.0:9002 --output 接收文件 "
        "--mode sr --cc reno --config configs/no_loss.json"
    ),
}

RUN_PS1 = """# Launch the endpoint from this folder without installing anything.
# This wrapper only fixes the import path; pass the usual arguments yourself,
# for example:
#   .\\run.ps1 --role {role} {short_command}
$ErrorActionPreference = "Stop"
$env:PYTHONPATH = Join-Path $PSScriptRoot "src"
Push-Location $PSScriptRoot
try {{
    python -m rudp_endpoint @args
}} finally {{
    Pop-Location
}}
"""

RUN_SH = """#!/bin/sh
# Launch the endpoint from this folder without installing anything.
# This wrapper only fixes the import path; pass the usual arguments yourself,
# for example:
#   ./run.sh --role {role} {short_command}
cd "$(dirname "$0")" || exit 1
PYTHONPATH=src exec python3 -m rudp_endpoint "$@"
"""


def _collect(relative_paths: tuple[str, ...]) -> list[Path]:
    files: list[Path] = []
    for name in relative_paths:
        path = REPO_ROOT / name
        if path.is_file():
            files.append(path)
        elif path.is_dir():
            files.extend(
                sorted(
                    p
                    for p in path.rglob("*")
                    if p.is_file()
                    and "__pycache__" not in p.parts
                    and not p.name.endswith((".pyc", ".pyo"))
                )
            )
    return files


def _report_paths() -> list[Path]:
    """Find the report, slides and contribution material if they exist."""

    candidates: list[Path] = []
    for pattern in ("report/*.pdf", "presentation/*.ppt*", "report/*.ppt*"):
        candidates.extend(sorted(REPO_ROOT.glob(pattern)))
    return candidates


def _manifest(group: str, leader: str, files: list[Path]) -> dict[str, object]:
    return {
        "archive": f"{group}-{leader}.zip",
        "group": group,
        "leader": leader,
        "entries": [str(path.relative_to(REPO_ROOT)).replace("\\", "/") for path in files],
        "python": ">=3.10",
        "dependencies": "none (standard library only)",
        "protocol_version": _protocol_version(),
    }


def _protocol_version() -> str:
    try:
        sys.path.insert(0, str(REPO_ROOT / "src"))
        import rudp

        return str(rudp.__version__)
    except Exception:  # noqa: BLE001 - packaging must not fail on this
        return "unknown"
    finally:
        try:
            sys.path.remove(str(REPO_ROOT / "src"))
        except ValueError:
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", default="01", help="组号，例如 12")
    parser.add_argument("--leader", default="林洪宽", help="组长姓名")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("submission"),
        help="directory for the generated archive (default: submission/)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="only report what would be included and what is missing",
    )
    args = parser.parse_args(argv)

    archive_name = f"{args.group}-{args.leader}.zip"
    source_files = _collect(SOURCE_FILES)
    extra_files = _collect(EXTRA_FILES)
    report_files = _report_paths()

    missing: list[str] = []
    if not (REPO_ROOT / "docs" / "contribution.md").is_file():
        missing.append("docs/contribution.md（成员贡献）")
    if not any(p.suffix.lower() == ".pdf" for p in report_files):
        missing.append("report/*.pdf（技术报告）")
    if not any(p.suffix.lower() in {".ppt", ".pptx"} for p in report_files):
        missing.append("presentation/*.pptx（PPT）")

    out_dir = args.output if args.output.is_absolute() else REPO_ROOT / args.output
    manifest = _manifest(args.group, args.leader, source_files + extra_files + report_files)

    if args.check:
        print(f"archive would be {archive_name}")
        print(f"source files      : {len(source_files)}")
        print(f"tests/docs/scripts: {len(extra_files)}")
        print(f"report/slides     : {len(report_files)}")
        if missing:
            print("missing (archive would be incomplete):")
            for item in missing:
                print(f"  - {item}")
            return 1
        print("all required material present")
        return 0

    archive = out_dir / archive_name
    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as staging_name:
        staging = Path(staging_name)
        # A and B are shipped as separate runnable trees, as the requirement
        # asks for "按运行点 A、B 区分打包".
        for role in ("A", "B"):
            endpoint_dir = staging / role
            for path in source_files:
                relative = path.relative_to(REPO_ROOT)
                target = endpoint_dir / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
            (endpoint_dir / "运行说明.md").write_text(
                ENDPOINT_NOTE.format(
                    role=role,
                    command=COMMANDS[role],
                    short_command=SHORT_COMMANDS[role],
                ),
                encoding="utf-8",
            )
            (endpoint_dir / "run.ps1").write_text(
                RUN_PS1.format(role=role, short_command=SHORT_COMMANDS[role]),
                encoding="utf-8-sig",
            )
            (endpoint_dir / "run.sh").write_text(
                RUN_SH.format(role=role, short_command=SHORT_COMMANDS[role]),
                encoding="utf-8",
                newline="\n",
            )
        for path in extra_files:
            relative = path.relative_to(REPO_ROOT)
            target = staging / "shared" / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        for path in report_files:
            target = staging / "report" / path.name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
        (staging / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(staging.rglob("*")):
                if not path.is_file():
                    continue
                name = path.relative_to(staging)
                if path.name == "run.sh" and len(name.parts) == 2:
                    info = zipfile.ZipInfo(name.as_posix())
                    info.create_system = 3
                    info.external_attr = 0o100755 << 16
                    bundle.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
                else:
                    bundle.write(path, name)

    size = archive.stat().st_size / 1024
    print(f"{archive} ({size:.0f} KiB, {len(manifest['entries'])} files)")
    if missing:
        print("warning: the archive is incomplete - still missing:")
        for item in missing:
            print(f"  - {item}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
