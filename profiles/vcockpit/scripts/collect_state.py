# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Collector: the target's own sampler in the guest, ``vcockpit-state``, over SSH.

It writes a file in the guest, which is fetched twice: once right after its start, to show that it
samples, and whole once it was stopped. Nothing crosses the network while it samples.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from pathlib import Path

from guest import ONE_SIGNALLED, GuestError, Run, ask, run

FILE, EARLY_FILE = "state.log", "state-early.log"
FIRST_LINES_S = 0.5


def begin(
    env: Mapping[str, str],
    run_dir: Path,
    call: Run = run,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Start the sampler and fetch its first lines."""
    ask(env, "sampler_start", call=call)
    sleep(FIRST_LINES_S)
    early = ask(env, "sampler_fetch", call=call)
    if b"\n" not in early:
        raise GuestError("guest: the sampler wrote nothing")
    (run_dir / EARLY_FILE).write_bytes(early)


def end(env: Mapping[str, str], run_dir: Path, call: Run = run) -> None:
    """Stop the sampler and fetch everything it wrote."""
    ask(env, "sampler_stop", ONE_SIGNALLED, call)
    (run_dir / FILE).write_bytes(ask(env, "sampler_fetch", call=call))
