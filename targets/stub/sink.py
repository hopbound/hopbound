# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Stub sink: records each arriving item at boundary ``b-sink``."""

from __future__ import annotations

import sys

from stub_io import now_ns, open_log, record, stop_on_term


def main() -> int:
    """Record items until stdin closes or the process is stopped."""
    stop_on_term()
    with open_log("sink") as log:
        for line in sys.stdin:
            t = now_ns()
            record(log, "b-sink", int(line), t)
    return 0


if __name__ == "__main__":
    sys.exit(main())
