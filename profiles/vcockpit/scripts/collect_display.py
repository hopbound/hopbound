# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Collector: the regions of the cockpit window, grabbed on a fixed period.

``collect_display.py <run directory>``: the header, then one line per grab: the times before and
after it, the checksum of the frame and the state of each region of ``display-regions.json``. The
frame is the window cut to the regions; it is kept in ``frames/``, under its checksum, when a region
changed. While confirmed regions hold no warning band, every frame that differs from the one before
is kept, since a band nobody calibrated changes no region. A grab that takes too long skips the
periods it covered, which shows as missed grabs. It needs an X11 session and refuses regions made at
another window size. SIGTERM ends it.

By hand, with the cockpit running or on kept frames:

``--calibrate <run directory>``: turn each telltale on and off, keep a frame of each state, and
write a proposal: ``display-regions.json`` and ``frames/annotated.ppm`` in the run directory.
``--band <proposal> <before> <after>``: add the warning band, from two kept frames.
``--confirm <proposal> <date>``: after a person looked at the annotated frame: install the proposal
as the profile's and cut the calibration's frames to the regions.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

import regions as reg
from hostclock import CLOCK_SOURCE, raw_ns
from vcockpit_tip import DISPLAY_FILE, FRAMES_DIR, SIZE, Context, set_signal
from xwindow import Image, Window, WindowError, find, from_ppm, grab

PERIOD_NS = 200_000_000
NS_PER_S = 1_000_000_000
SETTLE_S = 2.0  # each state of a telltale is shown this long before its frame
REGIONS = Path(__file__).resolve().parent.parent / "display-regions.json"
PROPOSAL = "display-regions.json"
ANNOTATED = "annotated.ppm"
TELLTALES = (("turn-left", "turn_left"), ("turn-right", "turn_right"), ("brake", "parking_brake"))
ZONE = "qnx-zone"  # the whole guest picture: lit or black
BAND = "red-band"
BLACK = (0, 0, 0)


@dataclass
class Collector:
    """Grabs until told to stop. What a test replaces: the grab, the clock and the sleep."""

    out: TextIO
    frames: Path
    known: reg.Regions
    stopping: Callable[[], bool]
    take: Callable[[], Image]
    clock: Callable[[], int] = raw_ns
    sleep: Callable[[float], None] = time.sleep
    last: Mapping[str, str] = field(default_factory=dict)
    last_sha256: str = ""

    def header(self, window: Window) -> None:
        """The first line: the clock, the period, the window and the regions."""
        self._write(
            {
                "collector": "collect_display",
                "clock_source": CLOCK_SOURCE,
                "period_ns": PERIOD_NS,
                "window": str(window),
                "regions": sorted(self.known.regions),
                "regions_confirmed": self.known.confirmed is not None,
            }
        )

    def _write(self, line: Mapping[str, object]) -> None:
        self.out.write(json.dumps(line) + "\n")
        self.out.flush()

    def _seeks_band(self) -> bool:
        """Whether a band could appear that no region would show."""
        return self.known.confirmed is not None and BAND not in self.known.regions

    def once(self) -> None:
        """One grab, its line and, when it is worth a look, its frame."""
        t0 = self.clock()
        image = self.take()
        t1 = self.clock()
        frame = image.crop(self.known.kept()).ppm()
        sha256 = hashlib.sha256(frame).hexdigest()
        states = self.known.states(image)
        if states != self.last or (self._seeks_band() and sha256 != self.last_sha256):
            (self.frames / f"{sha256}.ppm").write_bytes(frame)
        self.last, self.last_sha256 = states, sha256
        self._write({"t0": t0, "t1": t1, "frame_sha256": sha256, "regions": states})

    def run(self) -> None:
        """One grab per period, on a fixed grid."""
        start, slot = self.clock(), 0
        while not self.stopping():
            self.once()
            slot = max(slot + 1, -((start - self.clock()) // PERIOD_NS))
            self.sleep(max(start + slot * PERIOD_NS - self.clock(), 0) / NS_PER_S)


def need_x11(env: Mapping[str, str]) -> None:
    """A grab under Wayland is black, so nothing but X11 will do."""
    session = env.get("XDG_SESSION_TYPE")
    if session != "x11":
        raise WindowError(f"needs an X11 session; XDG_SESSION_TYPE is {session!r}")


def collect(run_dir: Path) -> None:
    """Collect into the run directory until SIGTERM."""
    told: list[int] = []
    signal.signal(signal.SIGTERM, lambda number, _frame: told.append(number))
    need_x11(os.environ)
    known = reg.load(REGIONS, SIZE)
    window = find(SIZE)
    frames = run_dir / FRAMES_DIR
    frames.mkdir(exist_ok=True)
    with (run_dir / DISPLAY_FILE).open("w", encoding="utf-8") as out:
        collector = Collector(out, frames, known, lambda: bool(told), lambda: grab(window))
        collector.header(window)
        collector.run()


@dataclass
class Calibration:
    """Shows each telltale alone and keeps a frame of every state."""

    frames: Path
    show: Callable[[str, int], None]
    take: Callable[[], Image]
    sleep: Callable[[float], None] = time.sleep

    def _frame(self, name: str) -> Image:
        self.sleep(SETTLE_S)
        image = self.take()
        (self.frames / f"calibrate-{name}.ppm").write_bytes(image.ppm())
        return image

    def run(self) -> reg.Regions:
        """The proposal; a telltale that changed nothing is refused."""
        zone = reg.qnx_zone(SIZE)
        for _, name in TELLTALES:
            self.show(name, 0)
        found = {}
        for region, name in TELLTALES:
            off = self._frame(f"{region}-off")
            self.show(name, 1)
            on = self._frame(f"{region}-on")
            self.show(name, 0)
            again = self._frame(f"{region}-off-again")
            between = reg.region_between(off, on, zone, again)
            if between is None:
                raise WindowError(f"{region}: nothing changed in the guest's picture")
            found[region] = between
        found[ZONE] = reg.Region(zone, again.crop(zone).mean(), BLACK)
        (self.frames / ANNOTATED).write_bytes(reg.outlined(again, found).ppm())
        return reg.Regions(SIZE, None, found)


def calibrate(run_dir: Path) -> None:
    """Calibrate on the running cockpit; propose, never install."""
    need_x11(os.environ)
    window = find(SIZE)
    frames = run_dir / FRAMES_DIR
    frames.mkdir(exist_ok=True)
    ctx = Context(run_dir, dict(os.environ))
    proposal = Calibration(frames, lambda n, v: set_signal(ctx, n, v), lambda: grab(window)).run()
    proposal.write(run_dir / PROPOSAL)


def add_band(proposal: Path, before: Path, after: Path) -> None:
    """Add the band that appeared between two frames of a run with a fault."""
    known = reg.load(proposal, SIZE)
    first, second = (from_ppm(p.read_bytes()) for p in (before, after))
    zone = reg.qnx_zone(SIZE)
    band = reg.region_between(first, second, zone)
    if band is None:
        raise WindowError("no band: the two frames do not differ in the guest's picture")
    found = reg.Regions(SIZE, None, {**known.regions, BAND: band})
    found.write(proposal)
    (after.parent / ANNOTATED).write_bytes(reg.outlined(second, {BAND: band}).ppm())


def confirm(proposal: Path, date: str, installed: Path = REGIONS) -> None:
    """Install a proposal a person confirmed; its frames keep only what the regions need."""
    known = reg.load(proposal, SIZE)
    if not known.regions:
        raise WindowError(f"{proposal}: no regions to confirm")
    reg.Regions(SIZE, date, known.regions).write(installed)
    for path in sorted((proposal.parent / FRAMES_DIR).glob("*.ppm")):
        image = from_ppm(path.read_bytes())
        if (image.width, image.height) == SIZE:
            path.write_bytes(image.crop(known.kept()).ppm())


def main(argv: Sequence[str]) -> int:
    """The collector, or one of the calibration steps."""
    try:
        match list(argv):
            case ["--calibrate", run_dir]:
                calibrate(Path(run_dir))
            case ["--band", proposal, before, after]:
                add_band(Path(proposal), Path(before), Path(after))
            case ["--confirm", proposal, date]:
                confirm(Path(proposal), date)
            case [run_dir] if not run_dir.startswith("--"):
                collect(Path(run_dir))
            case _:
                print(__doc__, file=sys.stderr)
                return 2
    except WindowError as exc:
        print(f"collect_display: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
