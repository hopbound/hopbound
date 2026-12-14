# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Stub stage: reads an item, busy-works ``work_us``, passes it on (b-stage-in, b-stage-out)."""

from __future__ import annotations

import argparse
import sys

from stub_io import now_ns, open_log, record, send, stop_on_term


def busy(work_ns: int) -> None:
    """Spin on the CPU for ``work_ns`` (so a CPU quota on this process slows it)."""
    end = now_ns() + work_ns
    while now_ns() < end:
        continue


def main() -> int:
    """Process items until stdin closes or the process is stopped."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--work-us", type=int, default=1000)
    args = parser.parse_args()
    stop_on_term()
    with open_log("stage") as log:
        for line in sys.stdin:
            t_in = now_ns()
            item = int(line)
            record(log, "b-stage-in", item, t_in)
            busy(args.work_us * 1000)
            record(log, "b-stage-out", item, now_ns())
            send(item)
    return 0


if __name__ == "__main__":
    sys.exit(main())
