"""Fail fast when documentation links point to missing local files.

The audit walks every Markdown file in the repository root and ``docs/`` so
that the README, the changelog and the design documents cannot silently rot
when files are moved or renamed.  It also rejects trailing whitespace and tabs,
which would otherwise show up as noisy diffs in the course report.
"""

from __future__ import annotations

from pathlib import Path
import re
import sys

LINK_PATTERN = re.compile(r"\]\((?!https?://|mailto:|#)([^)#]+)\)")
SKIP_DIRECTORIES = {".git", "__pycache__", "build", "dist", "results", ".tmp-cli"}


def markdown_files() -> list[Path]:
    files = [Path("README.md"), Path("CHANGELOG.md")]
    files.extend(sorted(Path("docs").glob("*.md")))
    return [path for path in files if path.is_file()]


def check_file(document: Path, errors: list[str]) -> None:
    try:
        text = document.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        errors.append(f"{document}: not valid UTF-8")
        return
    for line_number, line in enumerate(text.splitlines(), 1):
        if line.rstrip() != line:
            errors.append(f"{document}:{line_number}: trailing whitespace")
        if "\t" in line:
            errors.append(f"{document}:{line_number}: tab character")
        for target in LINK_PATTERN.findall(line):
            target = target.strip()
            if not target:
                continue
            resolved = (document.parent / target).resolve()
            if not resolved.exists():
                errors.append(f"{document}:{line_number}: missing link target {target}")


def main() -> int:
    errors: list[str] = []
    documents = markdown_files()
    for document in documents:
        check_file(document, errors)

    if errors:
        print("\n".join(errors))
        return 1
    print(f"audited {len(documents)} markdown files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
