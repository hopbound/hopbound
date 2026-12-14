# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Secrets check: ``detect-secrets`` over every file git would commit.

Scans tracked files and untracked files not ignored, so a new file is covered
before ``git add``. Any result fails the check; there is no baseline file.

Usage: python tests/checks/secrets.py <root> <detect-secrets executable>
"""

from __future__ import annotations

import json
import subprocess
import sys

TIMEOUT_S = 300


def main(argv: list[str]) -> int:
    """Run the check; return 0 when clean."""
    root, scanner = argv[1], argv[2]
    listing = subprocess.run(  # noqa: S603 -- DEV-001
        ["git", "-C", root, "ls-files", "-co", "--exclude-standard", "-z"],  # noqa: S607 -- DEV-002
        check=True,
        capture_output=True,
        timeout=TIMEOUT_S,
    )
    files = [name for name in listing.stdout.decode().split("\0") if name]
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
    if not results:
        print(f"secrets: PASS ({len(files)} files)")
    return 1 if results else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
