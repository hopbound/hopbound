# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Dependency pin check.

Fails when a requirement line is not pinned with ``==`` and at least one
``--hash=sha256:``, when a package is pinned twice with different versions, when a
``pyproject.toml`` runtime dependency is not pinned to the version in
``requirements.txt``, or when the build backend differs from ``requirements-build.txt``.
``pip-audit`` (run separately) covers known vulnerabilities.

Usage: python tests/checks/deps.py <root>
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)==([^\s\\]+)\s*\\?$")
HASH = re.compile(r"^--hash=sha256:[0-9a-f]{64}\s*\\?$")
FILES = ("requirements-build.txt", "requirements.txt", "requirements-dev.txt")


def _norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _list_value(text: str, key: str, problems: list[str]) -> list[str]:
    """Return the strings of a one-line TOML array ``key = [...]`` (tomllib is 3.11+)."""
    match = re.search(rf"^{key} = \[(.*)\]$", text, re.MULTILINE)
    if match is None:
        problems.append(f"pyproject.toml: no one-line '{key} = [...]'")
        return []
    return re.findall(r'"([^"]+)"', match.group(1))


def read_pins(path: Path, problems: list[str]) -> dict[str, str]:
    """Return {normalised name: version}; record unpinned or unhashed entries."""
    pins: dict[str, str] = {}
    current: str | None = None
    hashed: set[str] = set()
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = PIN.match(line)
        if match:
            current = _norm(match.group(1))
            pins[current] = match.group(2)
        elif HASH.match(line) and current is not None:
            hashed.add(current)
        else:
            problems.append(f"{path.name}:{number}: not an exact pin with a sha256 hash: {line}")
    problems.extend(
        f"{path.name}: {name} has no --hash=sha256" for name in sorted(set(pins) - hashed)
    )
    return pins


def main(argv: list[str]) -> int:
    """Run the check; return 0 when clean."""
    root = Path(argv[1])
    problems: list[str] = []
    every: dict[str, str] = {}
    by_file: dict[str, dict[str, str]] = {}
    for file in FILES:
        pins = read_pins(root / file, problems)
        by_file[file] = pins
        for name, version in pins.items():
            if every.setdefault(name, version) != version:
                problems.append(f"{file}: {name}=={version} conflicts with {every[name]}")
    project = (root / "pyproject.toml").read_text(encoding="utf-8")
    for spec in _list_value(project, "dependencies", problems):
        name, _, version = spec.partition("==")
        if by_file["requirements.txt"].get(_norm(name)) != version:
            problems.append(f"pyproject.toml: {spec} not pinned as in requirements.txt")
    for spec in _list_value(project, "requires", problems):
        name, _, version = spec.partition("==")
        if by_file["requirements-build.txt"].get(_norm(name)) != version:
            problems.append(f"pyproject.toml: build {spec} not as in requirements-build.txt")
    for problem in problems:
        print(f"deps: {problem}")
    if not problems:
        print(f"deps: PASS ({len(every)} pinned packages)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
