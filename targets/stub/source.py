# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Stub source: emits item ``id`` every ``period_ms`` at boundary ``b-emit`` and on stdout."""

from __future__ import annotations

import argparse
import sys
import time

from stub_io import now_ns, open_log, record, send, stop_on_term


def main() -> int:
    """Emit items until stopped."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--period-ms", type=float, default=10.0)
    args = parser.parse_args()
    stop_on_term()
    period_ns = int(args.period_ms * 1_000_000)
    item = 0
    with open_log("source") as log:
        deadline = now_ns()
        while True:
            t = now_ns()
            record(log, "b-emit", item, t)
            send(item)
            item += 1
            deadline += period_ns
            time.sleep(max(0, deadline - now_ns()) / 1e9)


if __name__ == "__main__":
    sys.exit(main())
