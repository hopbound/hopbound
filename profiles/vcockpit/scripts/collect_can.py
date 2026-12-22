# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Collector: the frames on a CAN interface, in candump's log format, with the kernel's stamps.

``collect_can.py <interface> <file>``. The first line names the clocks. An anchor (realtime between
two reads of the raw clock, and the state of time discipline) is written before the first frame,
every 100 ms and at the end; each frame carries the socket's drop counter; the last line gives what
the socket dropped in all. It only listens. SIGTERM ends it.
"""

from __future__ import annotations

import select
import signal
import socket
import struct
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from hostclock import CLOCK_SOURCE, anchor, anchor_line, discipline, raw_ns

HEADER = f"# collector=collect_can clock_source=CLOCK_REALTIME anchor_clock={CLOCK_SOURCE}"
ANCHOR_NS = 100_000_000
NS_PER_S = 1_000_000_000
# <asm-generic/socket.h>; Python's socket module has no names for them
SO_TIMESTAMPNS, SO_RXQ_OVFL, SO_MEMINFO = 35, 40, 55
SK_MEMINFO_DROPS, SK_MEMINFO_VARS = 8, 9  # <linux/sock_diag.h>
FRAME = struct.Struct("=IB3x8s")  # struct can_frame
STAMP = struct.Struct("=qq")
COUNT = struct.Struct("=I")
EXTENDED, REMOTE, ERROR = 0x80000000, 0x40000000, 0x20000000
ID_BITS, STANDARD_BITS = 0x1FFFFFFF, 0x7FF
RECEIVE_BYTES = 1 << 20  # asked for; the kernel gives at most net.core.rmem_max
ANCILLARY_BYTES = 256


@dataclass(frozen=True)
class Received:
    """One frame as the kernel handed it over."""

    frame: bytes
    stamp_ns: int | None
    drops: int


def received(sock: socket.socket) -> Received:
    """Read one frame with its receive stamp and, once there were any, the drop count."""
    frame, ancillary, _, _ = sock.recvmsg(FRAME.size, ANCILLARY_BYTES)
    stamp, drops = None, 0
    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == SO_TIMESTAMPNS:
            sec, ns = STAMP.unpack(data[: STAMP.size])
            stamp = sec * NS_PER_S + ns
        elif level == socket.SOL_SOCKET and kind == SO_RXQ_OVFL:
            (drops,) = COUNT.unpack(data[: COUNT.size])
    return Received(frame, stamp, drops)


def frame_line(got: Received, interface: str) -> str:
    """A frame in candump's log format, with the drop counter after it."""
    if got.stamp_ns is None:
        raise OSError("a frame came without its kernel stamp")
    can_id, length, data = FRAME.unpack(got.frame)
    number = can_id & (ID_BITS if can_id & EXTENDED else STANDARD_BITS)
    name = f"{number:08X}" if can_id & (EXTENDED | ERROR) else f"{number:03X}"
    body = "R" if can_id & REMOTE else data[:length].hex().upper()
    sec, ns = divmod(got.stamp_ns, NS_PER_S)
    return f"({sec}.{ns // 1000:06d}) {interface} {name}#{body} drops={got.drops}"


def total_drops(sock: socket.socket) -> int:
    """What the socket dropped since it was opened."""
    info = sock.getsockopt(socket.SOL_SOCKET, SO_MEMINFO, SK_MEMINFO_VARS * COUNT.size)
    (drops,) = COUNT.unpack_from(info, SK_MEMINFO_DROPS * COUNT.size)
    return int(drops)


def open_socket(interface: str) -> socket.socket:
    """A raw CAN socket that stamps frames and counts what it drops."""
    sock = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
    sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, RECEIVE_BYTES)
    sock.bind((interface,))
    return sock


Wait = Callable[[socket.socket, float], bool]


def readable(sock: socket.socket, timeout_s: float) -> bool:
    """Whether a frame comes in within the time."""
    return bool(select.select([sock], [], [], timeout_s)[0])


@dataclass
class Collector:
    """Writes the file; ``stopping`` is asked between frames."""

    interface: str
    out: TextIO
    stopping: Callable[[], bool]
    wait: Wait = readable
    clock: Callable[[], int] = raw_ns

    def _anchor(self) -> None:
        self.out.write(anchor_line(anchor(), discipline()) + "\n")
        self.out.flush()

    def run(self, opened: Callable[[str], socket.socket] = open_socket) -> None:
        """Collect until told to stop, then take what is still queued."""
        self.out.write(HEADER + "\n")
        self._anchor()
        with opened(self.interface) as sock:
            due = self.clock() + ANCHOR_NS
            while not self.stopping():
                left = (due - self.clock()) / NS_PER_S
                if left > 0 and self.wait(sock, left):
                    self.out.write(frame_line(received(sock), self.interface) + "\n")
                if self.clock() >= due:
                    self._anchor()
                    due = self.clock() + ANCHOR_NS
            while self.wait(sock, 0):
                self.out.write(frame_line(received(sock), self.interface) + "\n")
            self._anchor()
            self.out.write(f"# stop drops={total_drops(sock)}\n")


def main(argv: list[str]) -> int:
    """Run until SIGTERM."""
    interface, path = argv
    told: list[int] = []
    signal.signal(signal.SIGTERM, lambda number, _frame: told.append(number))
    with Path(path).open("w", encoding="utf-8") as out:
        Collector(interface, out, lambda: bool(told)).run()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
