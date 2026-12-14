# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Layer direction: method -> fixture -> instrument, never back.

Core code never imports ``targets``.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "hopbound"
FORBIDDEN = {
    "instrument": ("hopbound.fixture", "hopbound.method", "targets"),
    "fixture": ("hopbound.method", "targets"),
    "method": ("targets",),
}
CORE_FORBIDDEN = ("targets",)


def imported_modules(path: Path, src: Path) -> list[tuple[int, str]]:
    """Return (line, absolute module name) for every import in a file under ``src``."""
    package = ".".join(path.relative_to(src.parent).with_suffix("").parts[:-1])
    found: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            found.extend((node.lineno, alias.name) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = package.split(".")
                parent = ".".join(parts[: len(parts) - node.level + 1])
                base = f"{parent}.{base}" if base else parent
            found.append((node.lineno, base))
            found.extend((node.lineno, f"{base}.{alias.name}") for alias in node.names)
    return found


def violations(src: Path) -> list[str]:
    """Return every import that goes against the layer direction."""
    problems: list[str] = []
    for path in sorted(src.rglob("*.py")):
        rel = path.relative_to(src).parts
        layer = rel[0] if len(rel) > 1 else ""
        banned = FORBIDDEN.get(layer, CORE_FORBIDDEN)
        for line, module in imported_modules(path, src):
            if any(module == b or module.startswith(b + ".") for b in banned):
                problems.append(
                    f"{path.relative_to(src)}:{line}: {layer or 'core'} imports {module}"
                )
    return problems


def test_layers_depend_one_way() -> None:
    assert violations(SRC) == []


def test_reverse_import_is_detected(tmp_path: Path) -> None:
    pkg = tmp_path / "hopbound" / "instrument"
    pkg.mkdir(parents=True)
    (pkg / "bad.py").write_text("from ..method import run\nimport targets.stub\n")
    found = violations(tmp_path / "hopbound")
    assert found == [
        "instrument/bad.py:1: instrument imports hopbound.method",
        "instrument/bad.py:1: instrument imports hopbound.method.run",
        "instrument/bad.py:2: instrument imports targets.stub",
    ]
