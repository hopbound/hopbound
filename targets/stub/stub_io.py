# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Shared helpers for the reference stub processes (standard library only).

Each process writes one JSON object per boundary crossing to its own file under
``$HOPBOUND_RUN_DIR``: ``{"b": <boundary>, "id": <item>, "t": <ns>, "clock": "host-mono"}``,
timestamped with ``CLOCK_MONOTONIC``. Items travel between processes as decimal ids on pipes.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import time
from pathlib import Path
from typing import TextIO

CLOCK = "host-mono"


def now_ns() -> int:
    """Read the reference clock (CLOCK_MONOTONIC), integer ns."""
    return time.clock_gettime_ns(time.CLOCK_MONOTONIC)


def open_log(name: str) -> TextIO:
    """Open ``$HOPBOUND_RUN_DIR/<name>.jsonl`` for appending, line-buffered."""
    run_dir = Path(os.environ["HOPBOUND_RUN_DIR"])
    return (run_dir / f"{name}.jsonl").open("a", encoding="utf-8", buffering=1)


def record(log: TextIO, boundary: str, item: int, t: int) -> None:
    """Write one boundary crossing."""
    log.write(json.dumps({"b": boundary, "id": item, "t": t, "clock": CLOCK}) + "\n")


def send(item: int) -> None:
    """Pass an item downstream; a closed pipe (downstream stopped) ends this process quietly."""
    try:
        sys.stdout.write(f"{item}\n")
        sys.stdout.flush()
    except BrokenPipeError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        raise SystemExit(0) from None


def stop_on_term() -> None:
    """Turn SIGTERM into SystemExit so files are flushed and closed on stop."""

    def handler(signum: int, frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, handler)
