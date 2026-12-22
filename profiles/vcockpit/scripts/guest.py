# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The command path into the QNX guest: one form of ``ssh``, and only the commands that
``guest-commands.json`` lists.

The key's path comes from ``VCOCKPIT_QNX_KEY``; nothing here opens the key, and no message names its
path. A status of 1 from ``slay`` is no error: it is a count, and one process got the signal.
"""

from __future__ import annotations

import json
import selectors
import subprocess
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from hostclock import raw_ns

COMMANDS_FILE = Path(__file__).resolve().parent.parent / "guest-commands.json"
ONE_SIGNALLED = 1
CALL_S = 20.0
PAIRS = 5
STAMP_FIELD = "t_mono_ns="
KEY_VARIABLE = "VCOCKPIT_QNX_KEY"


class GuestError(Exception):
    """The guest did not do what it was asked."""


def key_path(env: Mapping[str, str]) -> str:
    """Where the guest's key is; there is no default."""
    path = env.get(KEY_VARIABLE)
    if not path:
        raise GuestError(f"{KEY_VARIABLE} (the path of the guest's key) is not set")
    return path


def ssh(env: Mapping[str, str], name: str) -> list[str]:
    """The one way into the guest, for a command by its name in the list."""
    command = str(json.loads(COMMANDS_FILE.read_text(encoding="utf-8"))[name])
    options = ["-p", "2223", "-i", key_path(env), "-o", "IdentitiesOnly=yes"]
    return ["ssh", *options, "root@127.0.0.1", command]


Run = Callable[[Sequence[str], float], "subprocess.CompletedProcess[bytes]"]


def run(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
    """Run a command (no shell on this side) with nothing on its standard input."""
    return subprocess.run(  # noqa: S603 -- DEV-001
        list(argv), stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=False
    )


def ask(env: Mapping[str, str], name: str, wanted: int = 0, call: Run = run) -> bytes:
    """Run one command in the guest; its output. Another exit status than ``wanted`` is an error."""
    try:
        done = call(ssh(env, name), CALL_S)
    except subprocess.TimeoutExpired:  # its own text would show the whole command
        raise GuestError(f"guest: {name}: no answer within {CALL_S:g} s") from None
    if done.returncode != wanted:
        said = done.stderr.decode("utf-8", "replace").replace(key_path(env), "<key>")
        said = said.strip()[-300:]
        raise GuestError(f"guest: {name}: exit {done.returncode}, not {wanted}: {said}")
    return done.stdout


def stamp_of(line: bytes) -> int:
    """The guest's monotonic time on a line of ``vcockpit-state``."""
    first = line.decode("utf-8", "replace").split(" ", 1)[0]
    digits = first.removeprefix(STAMP_FIELD)
    if first == digits or not digits.isdecimal():
        raise GuestError(f"guest: not a sample: {line[:80]!r}")
    return int(digits)


def pairs(env: Mapping[str, str], count: int = PAIRS) -> list[dict[str, int]]:
    """Exchanges over one session: a line goes in, the guest samples once, its line comes back. The
    first exchange also pays for starting the program and is not used."""
    with subprocess.Popen(  # noqa: S603 -- DEV-001
        ssh(env, "sample_per_line"),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        bufsize=0,
    ) as session:
        try:
            return [_exchange(session) for _ in range(count + 1)][1:]
        finally:
            session.kill()


def _exchange(session: subprocess.Popen[bytes]) -> dict[str, int]:
    if session.stdin is None or session.stdout is None:
        raise GuestError("guest: the session has no streams")
    sent = raw_ns()
    session.stdin.write(b"x\n")
    line = b""
    with selectors.DefaultSelector() as ready:
        ready.register(session.stdout, selectors.EVENT_READ)
        while not line.endswith(b"\n"):
            if not ready.select(CALL_S):
                raise GuestError("guest: no answer to a clock exchange")
            more = session.stdout.read(4096)
            if not more:
                raise GuestError("guest: the session ended during a clock exchange")
            line += more
    came = raw_ns()
    return {"t_ref_send": sent, "t_other": stamp_of(line), "t_ref_recv": came}
