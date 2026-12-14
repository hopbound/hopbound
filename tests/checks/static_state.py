# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Module-level mutable state check (code profile: static-storage gate).

Fails on any module-level binding to a mutable object, and on any ``global``
statement, unless ``allowlist.txt`` has a line ``<symbol> <file> <reason>`` for
it. Fails on an allowlist line that matches nothing (stale).

Usage: python tests/checks/static_state.py <root> <file>...
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

MUTABLE_CALLS = frozenset(
    {"list", "dict", "set", "bytearray", "defaultdict", "deque", "OrderedDict", "Counter"}
)
ALLOWLIST_FIELDS = 3
MUTABLE_NODES = (ast.List, ast.Dict, ast.Set, ast.ListComp, ast.DictComp, ast.SetComp)


def _is_mutable(value: ast.expr) -> bool:
    if isinstance(value, MUTABLE_NODES):
        return True
    if isinstance(value, ast.Call):
        func = value.func
        name = func.id if isinstance(func, ast.Name) else None
        if isinstance(func, ast.Attribute):
            name = func.attr
        return name in MUTABLE_CALLS
    return False


def _targets(node: ast.stmt) -> list[str]:
    names: list[str] = []
    if isinstance(node, ast.Assign):
        for target in node.targets:
            names.extend(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        names.append(node.target.id)
    return names


def _module_scope(body: list[ast.stmt]) -> list[ast.stmt]:
    """Statements that run at import time: module body, class bodies, if/try/with blocks."""
    out: list[ast.stmt] = []
    for node in body:
        out.append(node)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            continue
        for field in ("body", "orelse", "finalbody", "handlers"):
            inner = getattr(node, field, None)
            if isinstance(inner, list):
                out.extend(_module_scope([n for n in inner if isinstance(n, ast.stmt)]))
        for handler in getattr(node, "handlers", []):
            out.extend(_module_scope(handler.body))
    return out


def findings(path: Path, rel: str) -> list[tuple[str, str, str]]:
    """Return (symbol, file, what) for every module-level mutable binding and global."""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
    found: list[tuple[str, str, str]] = []
    for node in _module_scope(tree.body):
        value = node.value if isinstance(node, ast.Assign | ast.AnnAssign) else None
        if value is not None and _is_mutable(value):
            found.extend((name, rel, f"line {node.lineno}: mutable") for name in _targets(node))
    for sub in ast.walk(tree):
        if isinstance(sub, ast.Global):
            found.extend((name, rel, f"line {sub.lineno}: global") for name in sub.names)
    return found


UNSCANNED_PREFIX = "unscanned:"


def read_allowlist(path: Path) -> set[tuple[str, str]]:
    """Return the (symbol, file) pairs of the allowlist; a line without a reason is refused."""
    entries: set[tuple[str, str]] = set()
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        text = line.strip()
        if not text or text.startswith("#") or text.startswith(UNSCANNED_PREFIX):
            continue  # exclusions from the secrets check: read by tests/checks/secrets.py
        parts = text.split(maxsplit=2)
        if len(parts) < ALLOWLIST_FIELDS:
            sys.exit(f"allowlist.txt:{number}: needs <symbol> <file> <reason>")
        entries.add((parts[0], parts[1]))
    return entries


def main(argv: list[str]) -> int:
    """Run the check; return 0 when clean."""
    root = Path(argv[1])
    allowed = read_allowlist(root / "allowlist.txt")
    seen: set[tuple[str, str]] = set()
    status = 0
    for name in argv[2:]:
        rel = Path(name).resolve().relative_to(root.resolve()).as_posix()
        for symbol, file, what in findings(Path(name), rel):
            seen.add((symbol, file))
            if (symbol, file) not in allowed:
                print(f"static-state: {file}: {what} '{symbol}' not in allowlist.txt")
                status = 1
    for symbol, file in sorted(allowed - seen):
        print(f"static-state: stale allowlist line: {symbol} {file}")
        status = 1
    if status == 0:
        print(f"static-state: PASS ({len(argv) - 2} files)")
    return status


if __name__ == "__main__":
    sys.exit(main(sys.argv))
