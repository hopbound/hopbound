# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Regions of the cockpit window: where a telltale shows, its colour on and off, and how a frame is
read by them.

``display-regions.json`` is written by a calibration and used only once a person has confirmed that
each region names what it outlines. It is tied to the size of the window it was made at.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from xwindow import Image, WindowError

MARGIN_PX = 20  # kept around the regions in a saved frame
CHANGED = 24  # a pixel changed when a colour differs by more than this, of 255
OUTLINE = b"\xff\x00\xff"
# letters, three pixels wide and five high: one octal digit a row, 4 is the left pixel
LETTERS = MappingProxyType(
    {
        "a": "25755",
        "b": "65656",
        "c": "34443",
        "d": "65556",
        "e": "74647",
        "f": "74644",
        "g": "34553",
        "h": "55755",
        "i": "72227",
        "j": "11152",
        "k": "55655",
        "l": "44447",
        "m": "57755",
        "n": "65555",
        "o": "25552",
        "p": "65644",
        "q": "25563",
        "r": "65655",
        "s": "34216",
        "t": "72222",
        "u": "55557",
        "v": "55552",
        "w": "55775",
        "x": "55255",
        "y": "55222",
        "z": "71247",
        "-": "00700",
    }
)
LETTER_ROWS, LETTER_COLUMNS, SCALE = 5, 3, 4
Box = tuple[int, int, int, int]
Colour = tuple[int, int, int]


@dataclass(frozen=True)
class Region:
    """A box of the window and its mean colour when on and when off."""

    box: Box
    on: Colour
    off: Colour

    def as_json(self) -> dict[str, Any]:
        """The region as the file holds it."""
        return {"box": list(self.box), "on": list(self.on), "off": list(self.off)}


def _distance(a: Sequence[int], b: Sequence[int]) -> float:
    return float(sum((x - y) ** 2 for x, y in zip(a, b, strict=True)) ** 0.5)


def state_of(image: Image, region: Region) -> str:
    """``on`` or ``off`` by the nearer colour; ``unknown`` when the mean is farther from both than
    half the distance between them."""
    seen = image.crop(region.box).mean()
    on, off = _distance(seen, region.on), _distance(seen, region.off)
    if min(on, off) > _distance(region.on, region.off) / 2:
        return "unknown"
    return "on" if on < off else "off"


@dataclass(frozen=True)
class Regions:
    """The content of ``display-regions.json``."""

    size: tuple[int, int]
    confirmed: str | None  # the date a person confirmed them
    regions: Mapping[str, Region]

    def kept(self) -> Box:
        """What a saved frame shows: every region and a margin; without regions, everything."""
        width, height = self.size
        if not self.regions:
            return 0, 0, width, height
        boxes = [r.box for r in self.regions.values()]
        left = max(min(x for x, _, _, _ in boxes) - MARGIN_PX, 0)
        top = max(min(y for _, y, _, _ in boxes) - MARGIN_PX, 0)
        right = min(max(x + w for x, _, w, _ in boxes) + MARGIN_PX, width)
        bottom = min(max(y + h for _, y, _, h in boxes) + MARGIN_PX, height)
        return left, top, right - left, bottom - top

    def states(self, image: Image) -> dict[str, str]:
        """The state of every region in a frame."""
        return {name: state_of(image, region) for name, region in self.regions.items()}

    def write(self, path: Path) -> None:
        """Write the file."""
        data = {
            "width": self.size[0],
            "height": self.size[1],
            "confirmed": self.confirmed,
            "regions": {name: r.as_json() for name, r in sorted(self.regions.items())},
        }
        path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


def load(path: Path, size: tuple[int, int]) -> Regions:
    """Read the file, or no regions when there is none; refuse one made at another size."""
    if not path.is_file():
        return Regions(size, None, {})
    data = json.loads(path.read_text(encoding="utf-8"))
    made = (int(data["width"]), int(data["height"]))
    if made != size:
        raise WindowError(
            f"{path.name}: calibrated at {made[0]}x{made[1]}, the window is {size[0]}x{size[1]}"
        )
    found = {}
    for name, one in data["regions"].items():
        x, y, width, height = one["box"]
        on, off = tuple(one["on"]), tuple(one["off"])
        found[name] = Region((x, y, width, height), on, off)
    return Regions(size, data["confirmed"], found)


def qnx_zone(size: tuple[int, int]) -> Box:
    """The right half of the window, 16:9, centred: where the launcher places the QNX guest."""
    width = size[0] // 2
    height = width * 9 // 16 // 2 * 2
    return width, (size[1] - height) // 2, width, height


def changed_box(before: Image, during: Image, zone: Box, after: Image | None = None) -> Box | None:
    """The box around the pixels in ``zone`` that differ between ``before`` and ``during``. A pixel
    that also differs between ``before`` and ``after`` changes by itself and is left out."""
    one, two = before.crop(zone), during.crop(zone)
    three = after.crop(zone) if after is not None else one
    columns: set[int] = set()
    rows: list[int] = []
    width = 3 * zone[2]
    for row in range(zone[3]):
        a, b, c = (i.rgb[row * width : (row + 1) * width] for i in (one, two, three))
        if a == b:
            continue
        hit = {
            i // 3
            for i, (x, y, z) in enumerate(zip(a, b, c, strict=True))
            if abs(x - y) > CHANGED >= abs(x - z)
        }
        if hit:
            columns |= hit
            rows.append(row)
    if not rows:
        return None
    left, top = min(columns), rows[0]
    return zone[0] + left, zone[1] + top, max(columns) - left + 1, rows[-1] - top + 1


def region_between(
    off: Image, on: Image, zone: Box, off_again: Image | None = None
) -> Region | None:
    """The region that turned on between two frames, with its two colours."""
    box = changed_box(off, on, zone, off_again)
    if box is None:
        return None
    return Region(box, on.crop(box).mean(), off.crop(box).mean())


def outlined(image: Image, regions: Mapping[str, Region]) -> Image:
    """The frame with a line around every region and its name below, for a person to look at. A
    region's box is in the window's coordinates, also when the frame shows a part of the window."""
    rgb = bytearray(image.rgb)

    def dot(in_window_x: int, in_window_y: int) -> None:
        x, y = in_window_x - image.x, in_window_y - image.y
        if 0 <= x < image.width and 0 <= y < image.height:
            at = 3 * (y * image.width + x)
            rgb[at : at + 3] = OUTLINE

    def write(text: str, left: int, top: int) -> None:
        for n, letter in enumerate(text):
            rows = LETTERS.get(letter, "77777")
            for i in range(LETTER_ROWS * SCALE):
                for j in range(LETTER_COLUMNS * SCALE):
                    if int(rows[i // SCALE]) & (4 >> (j // SCALE)):
                        dot(left + n * (LETTER_COLUMNS + 1) * SCALE + j, top + i)

    for name, region in regions.items():
        x, y, width, height = region.box
        write(name, x, y + height + 6)
        for i in range(-2, width + 2):
            dot(x + i, y - 2)
            dot(x + i, y + height + 1)
        for i in range(-2, height + 2):
            dot(x - 2, y + i)
            dot(x + width + 1, y + i)
    return Image(image.width, image.height, bytes(rgb), image.x, image.y)
