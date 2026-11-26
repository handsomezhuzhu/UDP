"""Fail fast when documentation links point to missing local files."""

from __future__ import annotations

from pathlib import Path
import re
import sys


LINK_PATTERN = re.compile(r"\]\(\./([^\)]+)\)")


def main() -> int:
    docs = Path("docs")
    errors: list[str] = []
    for document in docs.glob("*.md"):
        for line_number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), 1):
            if line.rstrip() != line:
                errors.append(f"{document}:{line_number}: trailing whitespace")
            for target in LINK_PATTERN.findall(line):
                if not (document.parent / target).exists():
                    errors.append(f"{document}:{line_number}: missing link target {target}")

    if errors:
        print("\n".join(errors))
        return 1
    print(f"audited {len(list(docs.glob('*.md')))} markdown files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
