#!/usr/bin/env python3
"""Print the CHANGELOG.md section for a release version.

Usage: release_notes.py [version]

If the version has no section (or no version is given), the "Unreleased"
section is used.
"""

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"
HEADING = re.compile(r"^## \[([^\]]+)\]")


def extract_section(text: str, version: str) -> str:
    lines = text.splitlines()
    start = None
    if version:
        for i, line in enumerate(lines):
            match = HEADING.match(line)
            if match and match.group(1) == version:
                start = i
                break
    if start is None:
        for i, line in enumerate(lines):
            match = HEADING.match(line)
            if match and match.group(1).lower() == "unreleased":
                start = i
                break
    if start is None:
        return ""

    body = []
    for line in lines[start + 1 :]:
        if HEADING.match(line):
            break
        body.append(line)
    return "\n".join(body).strip() + "\n"


def main() -> int:
    version = sys.argv[1] if len(sys.argv) > 1 else ""
    notes = extract_section(CHANGELOG.read_text(), version)
    if not notes:
        notes = (
            "See the "
            "[changelog](https://github.com/codesam88/dcagent/blob/main/CHANGELOG.md).\n"
        )
    sys.stdout.write(notes)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
