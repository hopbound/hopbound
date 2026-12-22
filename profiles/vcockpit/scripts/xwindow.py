# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""One X11 window as pixels: found by its size with ``xwininfo``, grabbed with ``xwd``.

The window must be the only viewable one of its size and lie fully on the screen: ``xwd`` cannot
read what is outside it. Whether something covers it cannot be asked here; that shows in the pixels.
"""

from __future__ import annotations

import re
import struct
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass

CALL_S = 10.0
XWD_VERSION = 7
Z_PIXMAP = 2
DEPTHS, PIXEL_BITS = (24, 32), (24, 32)
MASKS = (0xFF0000, 0x00FF00, 0x0000FF)
HEADER = struct.Struct(">25I")
COLOR_BYTES = 12
_CHILD = re.compile(r"^\s+(0x[0-9a-f]+) .*\s(\d+)x(\d+)\+(-?\d+)\+(-?\d+)\s+\+(-?\d+)\+(-?\d+)\s*$")
_FIELD = re.compile(r"^\s*(Width|Height|Map State):\s*(\S+)\s*$", re.MULTILINE)


class WindowError(Exception):
    """The window cannot be grabbed, and why."""


@dataclass(frozen=True)
class Window:
    """A window: its id, size and place on the screen."""

    id: str
    width: int
    height: int
    x: int
    y: int

    def __str__(self) -> str:
        return f"{self.id} {self.width}x{self.height} at {self.x},{self.y}"


@dataclass(frozen=True)
class Image:
    """Pixels as RGB, three bytes each, row by row. ``x``, ``y``: their place in the window."""

    width: int
    height: int
    rgb: bytes
    x: int = 0
    y: int = 0

    def crop(self, box: Sequence[int]) -> Image:
        """The part inside ``box`` (x, y, width, height, in the window's coordinates)."""
        x, y, width, height = box
        rows = (
            self.rgb[start : start + 3 * width]
            for start in (
                3 * ((row - self.y) * self.width + x - self.x) for row in range(y, y + height)
            )
        )
        return Image(width, height, b"".join(rows), x, y)

    def ppm(self) -> bytes:
        """The image as a binary PPM file; its place in the window is a comment."""
        head = f"P6\n# origin {self.x} {self.y}\n{self.width} {self.height}\n255\n"
        return head.encode() + self.rgb

    def mean(self) -> tuple[int, int, int]:
        """The mean colour."""
        count = self.width * self.height
        red, green, blue = (sum(self.rgb[i::3]) // count for i in range(3))
        return red, green, blue


_PPM = re.compile(rb"P6\n# origin (\d+) (\d+)\n(\d+) (\d+)\n255\n")


def from_ppm(data: bytes) -> Image:
    """An image as ``Image.ppm`` wrote it."""
    match = _PPM.match(data)
    if match is None:
        raise WindowError("not a frame written by this profile")
    x, y, width, height = (int(g) for g in match.groups())
    rgb = data[match.end() :]
    if len(rgb) != 3 * width * height:
        raise WindowError("a frame that is cut short")
    return Image(width, height, rgb, x, y)


def from_xwd(data: bytes) -> Image:
    """The pixels of an XWD file: ZPixmap, 24 or 32 bits a pixel, eight bits a colour."""
    if len(data) < HEADER.size:
        raise WindowError("xwd: no header")
    head = HEADER.unpack_from(data)
    size, version, kind, depth, width, height, _, order, *_ = head
    bits, stride = head[11], head[12]
    masks, colors = head[14:17], head[19]
    if version != XWD_VERSION or kind != Z_PIXMAP or depth not in DEPTHS or bits not in PIXEL_BITS:
        raise WindowError(
            f"xwd: version {version}, format {kind}, depth {depth}, {bits} bits a pixel: not read"
        )
    if masks != MASKS:
        raise WindowError(f"xwd: colour masks {', '.join(hex(m) for m in masks)}: not read")
    start, step = size + colors * COLOR_BYTES, bits // 8
    if stride < width * step or len(data) < start + stride * height:
        raise WindowError("xwd: the image is cut short")
    if stride == width * step:
        pixels = data[start : start + stride * height]
    else:
        rows = (start + stride * row for row in range(height))
        pixels = b"".join(data[at : at + width * step] for at in rows)
    # least significant byte first: blue, green, red (, unused); else the other way round
    places = (2, 1, 0) if order == 0 else (step - 3, step - 2, step - 1)
    rgb = bytearray(3 * width * height)
    for i, place in enumerate(places):
        rgb[i::3] = pixels[place::step]
    return Image(width, height, bytes(rgb))


Call = Callable[[Sequence[str]], bytes]


def call(argv: Sequence[str]) -> bytes:
    """Run an X tool; its output."""
    done = subprocess.run(  # noqa: S603 -- DEV-001
        list(argv), stdin=subprocess.DEVNULL, capture_output=True, timeout=CALL_S, check=False
    )
    if done.returncode != 0:
        said = done.stderr.decode("utf-8", "replace").strip()[-300:]
        raise WindowError(f"{argv[0]}: exit {done.returncode}: {said}")
    return done.stdout


def _fields(text: str) -> dict[str, str]:
    return {m.group(1): m.group(2) for m in _FIELD.finditer(text)}


def windows_of(tree: str, size: tuple[int, int]) -> list[Window]:
    """The windows of a size in the output of ``xwininfo -root -tree``."""
    found = []
    for line in tree.splitlines():
        match = _CHILD.match(line)
        if match is not None and (int(match.group(2)), int(match.group(3))) == size:
            found.append(Window(match.group(1), *size, int(match.group(6)), int(match.group(7))))
    return found


def find(size: tuple[int, int], run: Call = call) -> Window:
    """The one viewable window of this size, fully on the screen; refused otherwise."""
    tree = run(["xwininfo", "-root", "-tree"]).decode("utf-8", "replace")
    viewable = []
    for window in windows_of(tree, size):
        state = _fields(run(["xwininfo", "-id", window.id]).decode("utf-8", "replace"))
        if state.get("Map State") == "IsViewable":
            viewable.append(window)
    wanted = f"{size[0]}x{size[1]}"
    if len(viewable) != 1:
        listed = "; ".join(map(str, viewable)) or "none"
        raise WindowError(f"needs exactly one viewable {wanted} window; found {listed}")
    (window,) = viewable
    root = _fields(run(["xwininfo", "-root"]).decode("utf-8", "replace"))
    width, height = int(root["Width"]), int(root["Height"])
    inside = window.x >= 0 and window.y >= 0
    if not inside or window.x + size[0] > width or window.y + size[1] > height:
        raise WindowError(f"window {window} is partly off the {width}x{height} screen")
    return window


def grab(window: Window, run: Call = call) -> Image:
    """The window's pixels now."""
    image = from_xwd(run(["xwd", "-silent", "-id", window.id]))
    if (image.width, image.height) != (window.width, window.height):
        raise WindowError(f"window {window.id} is now {image.width}x{image.height}")
    return image
