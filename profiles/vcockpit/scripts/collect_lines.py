# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Collector: a text log as it grows, each line stamped when it was read.

``collect_lines.py <name> <log> <file>``: the header, then ``{"t": <ns>, "line": "<text>"}`` per
line. The log itself stays as it is and is kept whole beside this file. A last line without an end
is marked ``partial``. SIGTERM ends it, after one last read.
"""

from __future__ import annotations

import json
import signal
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from hostclock import CLOCK_SOURCE, raw_ns

POLL_S = 0.01


def text_of(raw: bytes) -> str:
    """A console line as text, without its line end."""
    return raw.decode("utf-8", "replace").rstrip("\r\n")


class Follower:
    """Splits what was added to a log into lines; an unfinished one waits for its end."""

    def __init__(self, log: BinaryIO) -> None:
        self.log = log
        self.rest = b""

    def added(self) -> list[str]:
        """The lines completed since the last call."""
        *lines, self.rest = (self.rest + self.log.read()).split(b"\n")
        return [text_of(line) for line in lines]


def entries(
    follower: Follower,
    stopping: Callable[[], bool],
    clock: Callable[[], int] = raw_ns,
    sleep: Callable[[float], None] = time.sleep,
) -> Iterator[dict[str, Any]]:
    """Stamped lines until told to stop. All lines of one read get the time after that read: a line
    was written no later than its stamp."""
    while True:
        last = stopping()
        lines = follower.added()
        now = clock()
        yield from ({"t": now, "line": line} for line in lines)
        if last:
            break
        if not lines:
            sleep(POLL_S)
    if follower.rest:
        yield {"t": now, "line": text_of(follower.rest), "partial": True}


def collect(name: str, log: BinaryIO, out: TextIO, stopping: Callable[[], bool]) -> None:
    """Write the header and every entry, each at once."""
    header = {"collector": "collect_lines", "clock_source": CLOCK_SOURCE, "log": name}
    out.write(json.dumps(header) + "\n")
    out.flush()
    for entry in entries(Follower(log), stopping):
        out.write(json.dumps(entry) + "\n")
        out.flush()


def main(argv: list[str]) -> int:
    """Run until SIGTERM."""
    name, log, path = argv
    told: list[int] = []
    signal.signal(signal.SIGTERM, lambda number, _frame: told.append(number))
    with Path(log).open("rb") as source, Path(path).open("w", encoding="utf-8") as out:
        collect(name, source, out, lambda: bool(told))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
