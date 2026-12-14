# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Secrets check: ``detect-secrets`` over every file git would commit.

Scans tracked files and untracked files not ignored, so a new file is covered
before ``git add``. Any result fails the check; there is no baseline file.

Exclusions: ``allowlist.txt`` lines ``unscanned: <path pattern> <reason>``, for Hopbound output
files under ``tests/data/`` whose checksum fields trip the scan. A pattern outside
``tests/data/``, without a reason, or matching no file fails the check.

Usage: python tests/checks/secrets.py <root> <detect-secrets executable>
"""

from __future__ import annotations

import fnmatch
import json
import subprocess
import sys
from pathlib import Path

TIMEOUT_S = 300
PREFIX = "unscanned:"
SCOPE = "tests/data/"
FIELDS = 2  # pattern and reason


def read_exclusions(path: Path) -> list[str]:
    """The exclusion patterns of ``allowlist.txt``; a malformed or out-of-scope line exits."""
    patterns = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        text = line.strip()
        if not text.startswith(PREFIX):
            continue
        parts = text[len(PREFIX) :].split(maxsplit=1)
        if len(parts) < FIELDS:
            sys.exit(f"allowlist.txt:{number}: needs unscanned: <path pattern> <reason>")
        if not parts[0].startswith(SCOPE) or ".." in parts[0]:
            sys.exit(f"allowlist.txt:{number}: secrets exclusion outside {SCOPE}: {parts[0]}")
        patterns.append(parts[0])
    return patterns


def main(argv: list[str]) -> int:
    """Run the check; return 0 when clean."""
    root, scanner = argv[1], argv[2]
    listing = subprocess.run(  # noqa: S603 -- DEV-001
        ["git", "-C", root, "ls-files", "-co", "--exclude-standard", "-z"],  # noqa: S607 -- DEV-002
        check=True,
        capture_output=True,
        timeout=TIMEOUT_S,
    )
    listed = [name for name in listing.stdout.decode().split("\0") if name]
    patterns = read_exclusions(Path(root) / "allowlist.txt")
    stale = [p for p in patterns if not any(fnmatch.fnmatchcase(f, p) for f in listed)]
    for pattern in stale:
        print(f"secrets: exclusion matches no file: {pattern}")
    files = [f for f in listed if not any(fnmatch.fnmatchcase(f, p) for p in patterns)]
    scan = subprocess.run(  # noqa: S603 -- DEV-001
        [scanner, "scan", *files],
        check=True,
        capture_output=True,
        cwd=root,
        timeout=TIMEOUT_S,
    )
    results = json.loads(scan.stdout)["results"]
    for path, found in sorted(results.items()):
        for item in found:
            print(f"secrets: {path}:{item['line_number']}: {item['type']}")
    if not results and not stale:
        print(f"secrets: PASS ({len(files)} files, {len(listed) - len(files)} excluded)")
    return 1 if results or stale else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
