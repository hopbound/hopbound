# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Thermal settle for ``make first-ledger``: before the window, wait until every thermal zone
moves less than 1 degC over 5 s, at most 60 s. The wait and whether it settled are printed and
recorded. After the ledger, a verdict degraded only by the thermal rule gets a one-line note.

``capture`` does not wait: this belongs to the first-ledger walk-through only.

Usage: ``python -m hopbound.instrument.settle wait <record.json>`` and
``python -m hopbound.instrument.settle note <bundle-dir>``.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from hopbound.instrument.capture import read_environment
from hopbound.instrument.decode import load_bundle
from hopbound.instrument.files import dump_json

STEP_S = 5.0
LIMIT_S = 60.0
TOLERANCE_MILLI_C = 1000  # 1 degC, declared, not tuned
THERMAL_REASON = "thermal "
COMMAND_ARGS = 2  # a command and its one path

ZoneReader = Callable[[], Mapping[str, int | None]]


@dataclass(frozen=True)
class Settled:
    """How long the settle waited and whether every zone settled."""

    waited_s: float
    settled: bool


def read_zones() -> dict[str, int | None]:
    """Every thermal zone of the host, milli-degC (None where unreadable)."""
    zones: dict[str, int | None] = read_environment()["thermal_milli_c"]
    return zones


def _readable(reading: Mapping[str, int | None]) -> dict[str, int]:
    return {zone: value for zone, value in reading.items() if value is not None}


def settle(
    read: ZoneReader,
    sleep: Callable[[float], None],
    step_s: float = STEP_S,
    limit_s: float = LIMIT_S,
) -> Settled:
    """Wait in steps until no readable zone moves by 1 degC or more over one step."""
    before = _readable(read())
    if not before:
        return Settled(0.0, True)
    waited = 0.0
    while waited < limit_s:
        sleep(step_s)
        waited += step_s
        after = _readable(read())
        zones = set(before) & set(after)
        if all(abs(after[z] - before[z]) < TOLERANCE_MILLI_C for z in zones):
            return Settled(waited, True)
        before = after
    return Settled(waited, False)


def describe(result: Settled) -> str:
    """One line for the console."""
    if result.settled:
        return f"thermal settle: settled after {result.waited_s:g} s"
    return f"thermal settle: not settled after {result.waited_s:g} s (limit)"


def write(result: Settled, path: Path) -> None:
    """Record the wait as JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "waited_s": result.waited_s,
        "settled": result.settled,
        "limit_s": LIMIT_S,
        "step_s": STEP_S,
    }
    path.write_text(dump_json(record), encoding="utf-8")


def thermal_only(verdict: str, reasons: Sequence[str]) -> bool:
    """True when the verdict is degraded by the thermal rule and nothing else."""
    return (
        verdict == "degraded"
        and bool(reasons)
        and all(r.startswith(THERMAL_REASON) for r in reasons)
    )


def note(bundle_dir: Path) -> str | None:
    """The one-line note for a bundle degraded only by the thermal rule, else None."""
    calibration = load_bundle(bundle_dir)["calibration"]
    if not thermal_only(calibration["verdict"], calibration["reasons"]):
        return None
    return (
        "note: the verdict is degraded only by the thermal rule (a zone moved more than "
        "10 degC across the window); the host was still warming or cooling"
    )


def main(argv: Sequence[str]) -> int:
    """``wait <record.json>`` or ``note <bundle-dir>``."""
    if len(argv) == COMMAND_ARGS and argv[0] == "wait":
        result = settle(read_zones, time.sleep)
        print(describe(result))
        write(result, Path(argv[1]))
        return 0
    if len(argv) == COMMAND_ARGS and argv[0] == "note":
        line = note(Path(argv[1]))
        if line is not None:
            print(line)
        return 0
    print("usage: settle wait <record.json> | settle note <bundle-dir>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
