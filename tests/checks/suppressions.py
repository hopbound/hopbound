# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Suppression ledger and placeholder check.

Fails when:
- a suppression (lint or type ignore, test skip or xfail, checker exclusion) does
  not cite a ``DEV-<n>`` ID on the same line, or cites an ID absent from DEVIATIONS.md;
- a DEVIATIONS.md ID is cited nowhere (it matches no code);
- a placeholder appears: the to-do and fix-me markers, the not-implemented
  exception, or a bare ``pass`` statement.

The marker strings are assembled below so that this file does not match itself.

Usage: python tests/checks/suppressions.py <root> <file>...
Python files get the AST ``pass`` check; other files (Makefile, TOML) only the text checks.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

SUPPRESSION = re.compile(
    "|".join(
        [
            "no" + "qa",
            "type:" + r"\s*ignore",
            r"pytest\.mark\." + "skip",
            r"pytest\." + "skip" + r"\(",
            r"pytest\.mark\." + "xfail",
            r"pytest\." + "xfail" + r"\(",
            "per-file-" + "ignores",
            "--exclude-" + "lines",
            "--exclude-" + "files",
            "pragma:" + r"\s*allowlist",
            "--ignore-" + "vuln",
            "ignore_missing" + "_imports",
            "follow_untyped" + "_imports",
            "untyped_calls" + "_exclude",
            "disable_error" + "_code",
        ]
    )
)
PLACEHOLDER = re.compile(
    r"\b(" + "TO" + "DO" + "|" + "FIX" + "ME" + "|" + "NotImplemented" + r"Error)\b"
)
DEV_ID = re.compile(r"\bDEV-\d{3}\b")
LEDGER_ID = re.compile(r"^\|\s*(DEV-\d{3})\s*\|", re.MULTILINE)


def ledger_ids(path: Path) -> set[str]:
    """Return the IDs listed in the first column of DEVIATIONS.md tables."""
    return set(LEDGER_ID.findall(path.read_text(encoding="utf-8")))


def scan(path: Path, rel: str, known: set[str], cited: set[str]) -> list[str]:
    """Return findings for one file and record every cited ID in ``cited``."""
    problems: list[str] = []
    text = path.read_text(encoding="utf-8")
    for number, line in enumerate(text.splitlines(), 1):
        ids = set(DEV_ID.findall(line))
        cited.update(ids)
        if SUPPRESSION.search(line):
            if not ids:
                problems.append(f"{rel}:{number}: suppression without a DEVIATIONS.md ID")
            for missing in sorted(ids - known):
                problems.append(f"{rel}:{number}: {missing} is not in DEVIATIONS.md")
        if PLACEHOLDER.search(line):
            problems.append(f"{rel}:{number}: placeholder")
    if path.suffix == ".py" or text.startswith("#!/usr/bin/env python3"):
        for node in ast.walk(ast.parse(text, filename=rel)):
            if isinstance(node, ast.Pass):
                problems.append(f"{rel}:{node.lineno}: bare pass")
    return problems


def main(argv: list[str]) -> int:
    """Run the check; return 0 when clean."""
    root = Path(argv[1])
    known = ledger_ids(root / "DEVIATIONS.md")
    cited: set[str] = set()
    problems: list[str] = []
    for name in argv[2:]:
        rel = Path(name).resolve().relative_to(root.resolve()).as_posix()
        problems.extend(scan(Path(name), rel, known, cited))
    problems.extend(f"DEVIATIONS.md: {stale} matches no code" for stale in sorted(known - cited))
    for problem in problems:
        print(f"suppressions: {problem}")
    if not problems:
        print(f"suppressions: PASS ({len(argv) - 2} files, {len(known)} deviations)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
