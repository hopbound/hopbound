# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The host capability read, on files the tests write and on this host."""

from __future__ import annotations

import importlib.util
import os
import struct
import sys
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

from hopbound.cli import main
from hopbound.instrument import host
from hopbound.instrument.files import load
from hopbound.instrument.host import (
    CONFIG_OPTIONS,
    NOTE,
    SECTION,
    Roots,
    elf_identity,
    kernel_config,
    read_host,
    virtual_machines,
    write_host,
)

BUILD_ID = bytes(range(20))


def elf(build_id: bytes | None = BUILD_ID, symbols: bool = True) -> bytes:
    """A 64-bit ELF file with nothing but a header, notes and a section table."""
    other = NOTE.pack(4, 3, 1) + b"GNU\0" + b"abc\0"  # another note first, with padding
    note = other + (NOTE.pack(4, len(build_id), 3) + b"GNU\0" + build_id if build_id else b"")
    kinds = [(0, 0, 0), (7, 64, len(note))] + ([(2, 0, 0)] if symbols else [])
    table = b"".join(SECTION.pack(0, k, 0, 0, at, size, 0, 0, 0, 0) for k, at, size in kinds)
    head = bytearray(64)
    head[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<Q", head, 0x28, 64 + len(note))
    struct.pack_into("<HH", head, 0x3A, SECTION.size, len(kinds))
    return bytes(head) + note + table


def roots(tmp_path: Path) -> Roots:
    """A small fake host."""
    (tmp_path / "boot").mkdir()
    (tmp_path / "boot" / f"config-{os.uname().release}").write_text(
        "# CONFIG_FTRACE is not set\nCONFIG_UPROBE_EVENTS=y\nCONFIG_DRM_SCHED=m\nCONFIG_X=y\n"
    )
    proc = tmp_path / "proc"
    (proc / "sys/kernel/random").mkdir(parents=True)
    (proc / "sys/kernel/random/boot_id").write_text("abc\n")
    for pid, args in (
        ("10", ["/usr/bin/qemu-system-x86_64", "-name", "one", "-smp", "2", "-m", "4G"]),
        ("11", ["qemu-system-aarch64", "-m", "1G"]),
        ("12", ["grep", "qemu-system-x86_64"]),
        ("13", [""]),
    ):
        (proc / pid).mkdir()
        (proc / pid / "cmdline").write_text("\0".join(args) + "\0")
    return Roots(tmp_path / "boot", proc, tmp_path / "none", tmp_path)


def test_a_complete_document_from_a_fake_host(tmp_path: Path) -> None:
    program = tmp_path / "bin" / "prog"
    program.parent.mkdir()
    program.write_bytes(elf())
    document = read_host(["prog", "gone"], {"prog": program}, roots=roots(tmp_path))
    path = write_host(document, tmp_path / "out" / "host.json")
    assert load(path, expect="host").data == document
    assert document["boot_id"] == "abc"
    assert document["config"]["options"] == {
        "CONFIG_UPROBE_EVENTS": "y",
        "CONFIG_KPROBE_EVENTS": None,
        "CONFIG_BPF_SYSCALL": None,
        "CONFIG_FTRACE": None,
        "CONFIG_DRM_SCHED": "m",
    }
    assert document["tracefs"]["readable"] is False
    first, second = document["binaries"]
    assert (first["path"], first["build_id"], first["symbols"]) == (
        "~/bin/prog",
        BUILD_ID.hex(),
        True,
    )
    assert second == {"name": "gone", "found": False, "reason": "not found"}
    assert document["load"]["virtual_machines"] == [
        {"name": "one", "cpus": "2", "memory": "4G"},
        {"name": "unnamed", "cpus": None, "memory": "1G"},
    ]


def test_elf_identity() -> None:
    assert elf_identity(elf()) == (BUILD_ID.hex(), True)
    assert elf_identity(elf(None, symbols=False)) == (None, False)
    with pytest.raises(ValueError, match="64-bit"):
        elf_identity(b"#!/bin/sh\n")
    with pytest.raises(ValueError, match="truncated"):
        elf_identity(elf()[:-10])


@given(st.binary(max_size=300))
def test_any_bytes_give_an_identity_or_a_value_error(data: bytes) -> None:
    for candidate in (data, b"\x7fELF\x02\x01" + data):
        try:
            elf_identity(candidate)
        except ValueError:
            continue


def test_a_file_that_is_no_elf_is_reported_not_found_with_the_reason(tmp_path: Path) -> None:
    script = tmp_path / "script"
    script.write_text("#!/bin/sh\n")
    (binary,) = read_host(["s"], {"s": script}, roots=roots(tmp_path))["binaries"]
    assert (binary["found"], "ELF" in binary["reason"]) == (False, True)


def test_the_renderer_is_found_through_the_emulator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    library = tmp_path / "libvirglrenderer.so.1"
    library.write_bytes(elf())
    ldd = tmp_path / "ldd"
    ldd.write_text(f"#!/bin/sh\necho '\tlibvirglrenderer.so.1 => {library} (0x00007f)'\n")
    ldd.chmod(0o755)
    emulator = tmp_path / "qemu"
    emulator.write_bytes(elf())
    monkeypatch.setattr(host, "LDD", str(ldd))
    found = {b["name"]: b for b in read_host(given={host.EMULATOR: emulator})["binaries"]}
    assert found[host.RENDERER]["sha256"] == found[host.EMULATOR]["sha256"]
    monkeypatch.setattr(host, "LDD", str(tmp_path / "absent"))
    found = {b["name"]: b for b in read_host(given={host.EMULATOR: emulator})["binaries"]}
    assert not found[host.RENDERER]["found"]


def test_an_unreadable_configuration_is_none(tmp_path: Path) -> None:
    assert kernel_config(tmp_path / "absent") is None
    assert virtual_machines(tmp_path) == []


def test_a_user_without_a_home_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """As in a container that runs under a number no user has."""

    def none() -> Path:
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(Path, "home", none)
    spec = importlib.util.spec_from_file_location("host_again", str(host.__file__))
    assert spec is not None and spec.loader is not None
    again = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "host_again", again)
    spec.loader.exec_module(again)
    program = tmp_path / "prog"
    program.write_bytes(elf())
    (binary,) = again.read_host(["prog"], {"prog": program})["binaries"]
    assert binary["path"] == str(program)


def test_cli_host_on_this_host(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    program = tmp_path / "prog"
    program.write_bytes(elf())
    program.chmod(0o755)
    out = tmp_path / "host.json"
    assert main(["host", "prog", "absent", "--search", str(tmp_path), "--out", str(out)]) == 0
    document = load(out, expect="host").data
    assert [b["found"] for b in document["binaries"]] == [True, False]
    assert set(document["config"]["options"]) in (set(), set(CONFIG_OPTIONS))
    assert f"prog: {BUILD_ID.hex()}" in capsys.readouterr().out
