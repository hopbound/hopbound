# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The clocks the collectors and verbs read. Time discipline is read, never set."""

from __future__ import annotations

import ctypes
import os
import time
from collections.abc import Callable
from dataclasses import dataclass

CLOCK_SOURCE = "CLOCK_MONOTONIC_RAW"  # every stamp taken here
BUFFER_BYTES = 512  # larger than struct timex (208 bytes on 64-bit Linux)
# byte offsets of struct timex in <sys/timex.h>, 64-bit Linux
FREQ, OFFSET, STATUS, CONSTANT, TICK = 16, 8, 40, 48, 88
TRIES = 3


def raw_ns() -> int:
    """The raw monotonic clock, which nothing steers."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC_RAW)


def real_ns() -> int:
    """The realtime clock, which time discipline steers."""
    return time.clock_gettime_ns(time.CLOCK_REALTIME)


@dataclass(frozen=True)
class Discipline:
    """What ``adjtimex`` says of the discipline of the realtime clock."""

    adj: int
    freq: int
    offset: int
    tick: int
    constant: int
    status: int


def discipline() -> Discipline:
    """``adjtimex`` with ``modes`` 0: a read, which needs no privilege and changes nothing."""
    libc = ctypes.CDLL(None, use_errno=True)
    buffer = ctypes.create_string_buffer(BUFFER_BYTES)
    state = int(libc.adjtimex(buffer))

    def long_at(at: int) -> int:
        return int(ctypes.c_long.from_buffer(buffer, at).value)

    status = int(ctypes.c_int.from_buffer(buffer, STATUS).value)
    return Discipline(
        state, long_at(FREQ), long_at(OFFSET), long_at(TICK), long_at(CONSTANT), status
    )


@dataclass(frozen=True)
class Anchor:
    """Realtime read between two reads of the raw clock."""

    raw: int
    real: int
    raw2: int


def anchor(raw: Callable[[], int] = raw_ns, real: Callable[[], int] = real_ns) -> Anchor:
    """The tightest of three taken back to back."""
    taken = [Anchor(raw(), real(), raw()) for _ in range(TRIES)]
    return min(taken, key=lambda a: a.raw2 - a.raw)


def anchor_line(taken: Anchor, state: Discipline) -> str:
    """An anchor as ``can.log`` holds it."""
    return (
        f"# anchor raw={taken.raw} real={taken.real} raw2={taken.raw2} adj={state.adj} "
        f"freq={state.freq} offset={state.offset} tick={state.tick} constant={state.constant} "
        f"status={state.status}"
    )


def nominal_tick_us() -> int:
    """The tick length of an undisciplined clock."""
    return 1_000_000 // os.sysconf("SC_CLK_TCK")
