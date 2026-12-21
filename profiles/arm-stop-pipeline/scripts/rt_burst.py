# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""A real-time neighbour: busy for part of every period on one CPU, then gone.

Usage: ``rt_burst.py <busy ms> <period ms> <life s>``, in a container pinned to one CPU whose limits
allow real-time priority 1. It runs under SCHED_FIFO at the lowest priority, which goes before every
ordinary task. It refuses more than half of the CPU, more than one CPU, and more than five minutes,
so it can take neither the host nor the CPU for good.
"""

from __future__ import annotations

import os
import sys
import time

ARGUMENTS = 3
MAX_LIFE_S = 300
NS_PER_MS = 1_000_000
NS_PER_S = 1_000_000_000


def refusal(busy_ms: int, period_ms: int, life_s: int, cpus: int) -> str | None:
    """Why these values are not allowed, or None."""
    if not 0 < 2 * busy_ms <= period_ms:
        return "busy for more than half of the period"
    if not 0 < life_s <= MAX_LIFE_S:
        return f"life outside 1 to {MAX_LIFE_S} s"
    return None if cpus == 1 else f"allowed on {cpus} CPUs, not on one"


def main(argv: list[str]) -> int:
    """Burst until the end of its life; exit 2 on values it refuses."""
    if len(argv) != ARGUMENTS:
        print("usage: rt_burst.py <busy ms> <period ms> <life s>", file=sys.stderr)
        return 2
    busy_ms, period_ms, life_s = map(int, argv)
    problem = refusal(busy_ms, period_ms, life_s, len(os.sched_getaffinity(0)))
    if problem:
        print(f"rt_burst: {problem}", file=sys.stderr)
        return 2
    os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(1))
    begin = time.monotonic_ns()
    end = begin + life_s * NS_PER_S
    while begin < end:
        while time.monotonic_ns() - begin < busy_ms * NS_PER_MS:
            continue
        begin += period_ms * NS_PER_MS
        time.sleep(max(0, begin - time.monotonic_ns()) / NS_PER_S)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
