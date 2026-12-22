# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""What this host lets an instrument do, read before any window opens (``host.json``).

Kernel release and boot id; the tracing and probe options of the kernel's configuration; whether
this user can read tracefs; for each binary a probe might attach to: its path, checksum, build id
and whether it still has a symbol table; and the virtual machines already running on the host, which
are load. Everything is read as the user: no root, nothing written, no process but ``ldd``.

A path under the user's home directory is written with ``~``.
"""

from __future__ import annotations

import datetime
import hashlib
import os
import shutil
import struct
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.instrument.files import check, dump_json

CONFIG_OPTIONS = (
    "CONFIG_UPROBE_EVENTS",
    "CONFIG_KPROBE_EVENTS",
    "CONFIG_BPF_SYSCALL",
    "CONFIG_FTRACE",
    "CONFIG_DRM_SCHED",
)
EMULATOR = "qemu-system-x86_64"
RENDERER = "libvirglrenderer"  # found through the emulator's own dependencies
DEFAULT_BINARIES = (EMULATOR, RENDERER, "automotive-dbus-proxy")
LDD = "/usr/bin/ldd"
LDD_TIMEOUT_S = 20
ELF_MAGIC = b"\x7fELF"
ELF64, LITTLE_ENDIAN = 2, 1
SHT_SYMTAB, SHT_NOTE = 2, 7
NT_GNU_BUILD_ID = 3
SECTION = struct.Struct("<IIQQQQIIQQ")
NOTE = struct.Struct("<III")


def _home() -> Path | None:
    """The user's home directory; None for a user without one, as in some containers."""
    try:
        return Path.home()
    except RuntimeError:
        return None


@dataclass(frozen=True)
class Roots:
    """Where the host is read (tests point these elsewhere)."""

    boot: Path = Path("/boot")
    proc: Path = Path("/proc")
    tracefs: Path = Path("/sys/kernel/tracing")
    home: Path | None = field(default_factory=_home)


def _shown(path: Path, home: Path | None) -> str:
    if home is None or not path.is_relative_to(home):
        return str(path)
    return f"~/{path.relative_to(home)}"


def _text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def kernel_config(path: Path) -> dict[str, str | None] | None:
    """The options of interest: ``y``, ``m``, another value, or None when not set. None as a whole
    when the file cannot be read."""
    text = _text(path)
    if text is None:
        return None
    found = dict(line.split("=", 1) for line in text.splitlines() if "=" in line and line[0] != "#")
    return {name: found.get(name) for name in CONFIG_OPTIONS}


def _sections(data: bytes) -> list[tuple[int, bytes]]:
    """(type, content) of every section of a 64-bit little-endian ELF file."""
    if data[:4] != ELF_MAGIC or data[4] != ELF64 or data[5] != LITTLE_ENDIAN:
        raise ValueError("not a 64-bit little-endian ELF file")
    (offset,) = struct.unpack_from("<Q", data, 0x28)
    size, count = struct.unpack_from("<HH", data, 0x3A)
    sections = []
    for index in range(count):
        _, kind, _, _, start, length, *_ = SECTION.unpack_from(data, offset + index * size)
        sections.append((kind, data[start : start + length]))
    return sections


def _build_id(note: bytes) -> str | None:
    at = 0
    while at + NOTE.size <= len(note):
        name_size, size, kind = NOTE.unpack_from(note, at)
        name = at + NOTE.size
        value = name + (name_size + 3) // 4 * 4
        if kind == NT_GNU_BUILD_ID and note[name : name + name_size] == b"GNU\0":
            return note[value : value + size].hex()
        at = value + (size + 3) // 4 * 4
    return None


def elf_identity(data: bytes) -> tuple[str | None, bool]:
    """(build id, whether a symbol table is present); ValueError when the file is no such ELF."""
    try:
        sections = _sections(data)
    except (struct.error, IndexError) as exc:
        raise ValueError("a truncated ELF file") from exc
    ids = [_build_id(content) for kind, content in sections if kind == SHT_NOTE]
    return next((i for i in ids if i), None), any(kind == SHT_SYMTAB for kind, _ in sections)


def _linked(program: Path, library: str) -> Path | None:
    """The library a program is linked with, as the dynamic loader finds it."""
    try:
        done = subprocess.run(  # noqa: S603 -- DEV-001
            [LDD, str(program)], capture_output=True, text=True, check=False, timeout=LDD_TIMEOUT_S
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in done.stdout.splitlines():
        name, arrow, rest = line.strip().partition(" => ")
        if arrow and name.startswith(library) and rest.startswith("/"):
            return Path(rest.split(" (")[0])
    return None


def _find(name: str, given: Mapping[str, Path], search: Sequence[Path]) -> Path | None:
    if name in given:
        return given[name]
    if name == RENDERER:
        emulator = _find(EMULATOR, given, search)
        return _linked(emulator, RENDERER) if emulator is not None else None
    path = os.pathsep.join([os.environ.get("PATH", os.defpath), *map(str, search)])
    found = shutil.which(name, path=path)
    return Path(found) if found else None


def _binary(name: str, path: Path | None, home: Path | None) -> dict[str, Any]:
    if path is None:
        return {"name": name, "found": False, "reason": "not found"}
    path = path.resolve()
    try:
        data = path.read_bytes()
        build_id, symbols = elf_identity(data)
    except OSError as exc:
        return {"name": name, "found": False, "reason": f"cannot be read: {exc.strerror}"}
    except ValueError as exc:
        return {"name": name, "found": False, "reason": str(exc)}
    return {
        "name": name,
        "found": True,
        "path": _shown(path, home),
        "sha256": hashlib.sha256(data).hexdigest(),
        "build_id": build_id,
        "symbols": symbols,
    }


def virtual_machines(proc: Path) -> list[dict[str, str | None]]:
    """Every QEMU system emulator running now: its name, CPUs and memory as given to it."""
    machines = []
    for entry in sorted(proc.glob("[0-9]*/cmdline")):
        args = (_text(entry) or "").split("\0")
        if not Path(args[0]).name.startswith("qemu-system"):
            continue
        given = dict(zip(args, args[1:], strict=False))
        machines.append(
            {
                "name": given.get("-name", "unnamed"),
                "cpus": given.get("-smp"),
                "memory": given.get("-m"),
            }
        )
    return machines


def _tracefs_readable(path: Path) -> bool:
    try:
        return bool(os.listdir(path))
    except OSError:
        return False


def read_host(
    names: Sequence[str] = (),
    given: Mapping[str, Path] | None = None,
    search: Sequence[Path] = (),
    roots: Roots | None = None,
) -> dict[str, Any]:
    """The capability document. ``names``: the binaries to identify (default
    ``DEFAULT_BINARIES``); ``given``: where some of them are, each also identified; ``search``:
    directories to look in after ``PATH``."""
    roots, given = roots or Roots(), given or {}
    release = os.uname().release
    config = roots.boot / f"config-{release}"
    options = kernel_config(config)
    boot_id = _text(roots.proc / "sys/kernel/random/boot_id")
    wanted = dict.fromkeys([*(names or DEFAULT_BINARIES), *given])
    return {
        "schema": "hopbound/host/v0",
        "created": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "kernel": release,
        "boot_id": boot_id.strip() if boot_id else None,
        "config": {
            "path": str(config),
            "readable": options is not None,
            "options": options or {},
        },
        "tracefs": {"path": str(roots.tracefs), "readable": _tracefs_readable(roots.tracefs)},
        "binaries": [_binary(name, _find(name, given, search), roots.home) for name in wanted],
        "load": {
            "loadavg": list(os.getloadavg()),
            "virtual_machines": virtual_machines(roots.proc),
        },
    }


def write_host(document: Mapping[str, Any], path: Path) -> Path:
    """Validate and write the document."""
    check(document, "host", path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(dump_json(document), encoding="utf-8")
    return path
