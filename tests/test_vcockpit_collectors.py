# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The vCockpit profile's collectors, without a cockpit: frames over a socket pair, a log written
here, windows and frames made here from the public file formats. What each writes is read back by
the adapter it is written for."""

from __future__ import annotations

import ctypes
import io
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from vcockpit_support import PROFILE

import collect_can
import collect_display
import collect_lines
import hostclock
import regions as reg
import xwindow
from hopbound.instrument.adapters import make_adapter
from hopbound.instrument.events import Event

PROBES = {
    p["id"]: p
    for p in yaml.safe_load((PROFILE / "probes.yaml").read_text(encoding="utf-8"))["probes"]
}
CHAIN = yaml.safe_load((PROFILE / "chain.yaml").read_text(encoding="utf-8"))
NS = 1_000_000_000
T0 = 1_700_000_000 * NS


def decoded(probe: str, path: Path) -> tuple[list[Event], Any]:
    adapter: Any = make_adapter(PROBES[probe]["source"], "host-raw")
    return list(adapter.read(path, CHAIN, PROBES[probe])), adapter


def counted(calls: int) -> Callable[[], bool]:
    """False ``calls`` times, then True."""
    left = iter([False] * calls)
    return lambda: next(left, True)


# clocks


def test_the_offsets_of_timex_are_the_compilers(tmp_path: Path) -> None:
    source = tmp_path / "offsets.c"
    fields = ("freq", "offset", "status", "constant", "tick")
    prints = "".join(f'printf("%zu ", offsetof(struct timex, {f}));' for f in fields)
    source.write_text(
        "#include <stddef.h>\n#include <stdio.h>\n#include <sys/timex.h>\n"
        f'int main(void) {{ {prints} printf("%zu", sizeof(struct timex)); return 0; }}\n'
    )
    subprocess.run(  # noqa: S603 -- DEV-001
        ["cc", "-o", str(tmp_path / "offsets"), str(source)],  # noqa: S607 -- DEV-002
        check=True,
        timeout=30,
    )
    said = subprocess.run(  # noqa: S603 -- DEV-001
        [str(tmp_path / "offsets")], check=True, capture_output=True, text=True, timeout=10
    ).stdout
    *offsets, size = (int(x) for x in said.split())
    assert offsets == [
        hostclock.FREQ,
        hostclock.OFFSET,
        hostclock.STATUS,
        hostclock.CONSTANT,
        hostclock.TICK,
    ]
    assert size <= hostclock.BUFFER_BYTES


def test_reading_the_discipline_asks_for_no_change(monkeypatch: pytest.MonkeyPatch) -> None:
    modes = []

    class Libc:
        def adjtimex(self, buffer: Any) -> int:
            modes.append(bytes(buffer)[:4])
            ctypes.c_long.from_buffer(buffer, 88).value = 10_000
            return 5

    monkeypatch.setattr(ctypes, "CDLL", lambda *_a, **_k: Libc())
    state = hostclock.discipline()
    assert modes == [b"\0\0\0\0"]  # modes 0: a read
    assert (state.adj, state.tick) == (5, 10_000)


def test_an_anchor_is_the_tightest_of_three() -> None:
    raw = iter([0, 9, 10, 12, 20, 25])
    real = iter([100, 200, 300])
    taken = hostclock.anchor(raw.__next__, real.__next__)
    assert taken == hostclock.Anchor(10, 200, 12)


# CAN


def ancillary(stamp_ns: int, drops: int | None) -> list[tuple[int, int, bytes]]:
    sent = [(socket.SOL_SOCKET, 35, struct.pack("=qq", *divmod(stamp_ns, NS)))]
    return sent + ([] if drops is None else [(socket.SOL_SOCKET, 40, struct.pack("=I", drops))])


class FakeSocket:
    """A CAN socket with frames queued: (id, data, realtime stamp, drop counter)."""

    def __init__(self, *queued: tuple[int, bytes, int, int | None], drops: int = 0) -> None:
        self.queued = list(queued)
        self.drops = drops

    def __enter__(self) -> FakeSocket:
        return self

    def __exit__(self, *_: object) -> None:
        self.queued = []

    def recvmsg(self, *_: int) -> tuple[bytes, list[tuple[int, int, bytes]], int, None]:
        can_id, data, stamp, drops = self.queued.pop(0)
        return struct.pack("=IB3x8s", can_id, len(data), data), ancillary(stamp, drops), 0, None

    def getsockopt(self, level: int, name: int, size: int) -> bytes:
        assert (level, name) == (socket.SOL_SOCKET, 55)
        return struct.pack("=9I", *[0] * 8, self.drops)[:size]


@pytest.mark.parametrize(
    ("can_id", "data", "text"),
    [
        (0x100, b"\x10\x27", "100#1027"),
        (0x80000000 | 0x12345, b"\x01", "00012345#01"),
        (0x40000000 | 0x110, b"", "110#R"),
        (0x20000000 | 0x4, b"\0" * 8, "00000004#0000000000000000"),
    ],
)
def test_a_frame_in_candumps_format(can_id: int, data: bytes, text: str) -> None:
    fake: Any = FakeSocket((can_id, data, T0 + 1_234_567, 7))
    line = collect_can.frame_line(collect_can.received(fake), "vcan0")
    assert line == f"({T0 // NS}.001234) vcan0 {text} drops=7"


def test_a_frame_without_a_stamp_is_refused() -> None:
    with pytest.raises(OSError, match="without its kernel stamp"):
        collect_can.frame_line(collect_can.Received(b"\0" * 16, None, 0), "vcan0")


def test_can_log_is_what_the_adapter_reads(tmp_path: Path) -> None:
    now = time.clock_gettime_ns(time.CLOCK_REALTIME) + 200_000
    sock = FakeSocket(
        (0x300, bytes([1, 2, 1, 0, 9]), now, None),
        (0x110, b"\x01\x00", now + 1000, 0),
        (0x140, b"\x00\x40\x01\x00\x02", now + 2000, 0),
        (0x100, b"\xa0\x0f", now + 3000, 2),
        drops=3,
    )

    def wait(_: Any, timeout_s: float) -> bool:
        time.sleep(0.001)
        return bool(sock.queued) and timeout_s >= 0

    path = tmp_path / "can.log"
    ticks = iter(range(0, 10_000_000_000, 40_000_000))
    with path.open("w", encoding="utf-8") as out:
        collector = collect_can.Collector("vcan0", out, counted(3), wait, ticks.__next__)
        collector.run(lambda _: cast(socket.socket, sock))
    events, adapter = decoded("p-can", path)
    assert adapter.refused is None
    step, *_ = [e for e in events if e.boundary == "b0"]
    said = {k: step.attrs[k] for k in ("cmd", "signal", "value", "seq")}
    assert said == {"cmd": "set", "signal": "turn_left", "value": 1, "seq": 9}
    seen = [(e.attrs["signal"], e.attrs["value"]) for e in events if e.boundary == "b1"]
    assert seen == [("turn_left", 1), ("turn_right", 0), ("speed", 4000)]
    (notice,) = [e for e in events if e.attrs.get("kind") == "fault-notice"]
    assert (notice.attrs["mask"], notice.boundary) == (0x4000, "p-can")
    assert [(x.reason, x.count) for x in adapter.losses] == [
        ("socket drops", 2),
        ("socket drops", 1),
    ]


# logs


def test_a_log_is_followed_line_by_line(tmp_path: Path) -> None:
    source, path = tmp_path / "vecu.log", tmp_path / "vecu.stamped.jsonl"
    source.write_bytes(b"vecu: cockpit fault notice mask=0x4000 monitor_seq=1 t=5\r\nvecu: sta")
    with source.open("rb") as log, path.open("w", encoding="utf-8") as out:
        follower = collect_lines.Follower(log)
        written = iter([b"tus sent 0x100=5 0x110=6 0x120=7 send_failed=0\nhalf"])

        def sleep(_: float) -> None:
            with source.open("ab") as more:
                more.write(next(written, b""))

        ticks = iter(range(100, 200))
        entries = collect_lines.entries(follower, counted(4), ticks.__next__, sleep)
        header = '{"clock_source": "CLOCK_MONOTONIC_RAW"}'
        out.write("\n".join([header, *map(json.dumps, entries)]) + "\n")
    events, adapter = decoded("p-vecu-log", path)
    assert [e.attrs["match"] for e in events] == [["fault-notice"], ["sent-counts"]]
    assert events[0].attrs["mask"] == "0x4000"
    assert [events[1].attrs[f"sent_{i}"] for i in (100, 110, 120)] == ["5", "6", "7"]
    assert adapter.lost == 1  # the line that never ended
    assert events[0].t < events[1].t


def test_collectors_end_on_sigterm(tmp_path: Path) -> None:
    """The real process: header first, lines as they come, gone soon after the signal."""
    source, path = tmp_path / "x.log", tmp_path / "x.jsonl"
    source.write_text("one\n")
    script = PROFILE / "scripts" / "collect_lines.py"
    process = subprocess.Popen(  # noqa: S603 -- DEV-001
        [sys.executable, str(script), "x", str(source), str(path)]
    )
    try:
        deadline = time.monotonic() + 20
        while not (path.is_file() and path.read_text().count("\n") == 2):
            assert time.monotonic() < deadline
            time.sleep(0.01)
        process.send_signal(signal.SIGTERM)
        assert process.wait(2) == 0
    finally:
        process.kill()
        process.wait(5)
    header, line = (json.loads(x) for x in path.read_text().splitlines())
    assert header["clock_source"] == "CLOCK_MONOTONIC_RAW"
    assert line["line"] == "one"


# the window

W, H = 64, 36


def xwd(image: xwindow.Image, bits: int = 32, order: int = 0, pad: int = 0) -> bytes:
    """An XWD file as ``xwd`` writes it for a TrueColor window."""
    step = bits // 8
    name = b"weston\0"
    head = [100 + len(name), 7, 2, 24, image.width, image.height, 0, order, 32, order, 32, bits]
    head += [image.width * step + pad, 4, 0xFF0000, 0xFF00, 0xFF, 8, 256, 2]
    head += [image.width, image.height, 0, 0, 0]
    rows = b""
    for y in range(image.height):
        for x in range(image.width):
            r, g, b = image.rgb[3 * (y * image.width + x) :][:3]
            pixel = bytes([b, g, r, 0][:step]) if order == 0 else bytes([0, r, g, b][-step:])
            rows += pixel
        rows += b"\0" * pad
    return struct.pack(">25I", *head) + name + b"\0" * 24 + rows


def picture(lit: Sequence[str] = (), size: tuple[int, int] = (W, H)) -> xwindow.Image:
    """A dark window with telltales in its right half, green when lit; the band spans the zone."""
    rgb = bytearray(b"\x10\x10\x10" * (size[0] * size[1]))
    for name, (x0, y0, w, h) in SPOTS.items():
        for y in range(y0, y0 + h):
            for x in range(x0, x0 + w):
                at = 3 * (y * size[0] + x)
                rgb[at : at + 3] = b"\x20\xe0\x20" if name in lit else b"\x20\x30\x20"
    return xwindow.Image(*size, bytes(rgb))


SPOTS = {
    "turn_left": (36, 14, 3, 3),
    "turn_right": (56, 14, 3, 3),
    "parking_brake": (46, 20, 4, 2),
}


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> None:
    """The cockpit window at a size that is quick to work on."""
    monkeypatch.setattr(collect_display, "SIZE", (W, H))
    monkeypatch.setattr(reg, "MARGIN_PX", 2)


@pytest.mark.parametrize(("bits", "order", "pad"), [(32, 0, 0), (32, 1, 0), (24, 0, 0), (24, 1, 4)])
def test_xwd_is_read_whatever_its_byte_order(bits: int, order: int, pad: int) -> None:
    image = picture(["turn_left"])
    assert xwindow.from_xwd(xwd(image, bits, order, pad)) == image


def test_xwd_of_another_kind_is_refused() -> None:
    good = xwd(picture())

    def with_field(index: int, value: int) -> bytes:
        return good[: 4 * index] + struct.pack(">I", value) + good[4 * index + 4 :]

    for data, why in (
        (good[:50], "no header"),
        (with_field(1, 6), "version 6"),
        (with_field(2, 1), "format 1"),
        (with_field(3, 16), "depth 16"),
        (with_field(14, 0xFF), "colour masks"),
        (good[:-1], "cut short"),
    ):
        with pytest.raises(xwindow.WindowError, match=why):
            xwindow.from_xwd(data)


def test_a_frame_survives_its_file() -> None:
    part = picture().crop((30, 10, 20, 8))
    assert xwindow.from_ppm(part.ppm()) == part
    assert part.crop((36, 14, 3, 3)).mean() == (0x20, 0x30, 0x20)
    for data in (b"P6\n1 1\n255\nabc", part.ppm()[:-1]):
        with pytest.raises(xwindow.WindowError):
            xwindow.from_ppm(data)


def tools(
    tree: Sequence[str], root: tuple[int, int] = (2880, 1800), hidden: Sequence[str] = ()
) -> xwindow.Call:
    """``xwininfo`` for a screen with these windows."""

    def run(argv: Sequence[str]) -> bytes:
        if "-tree" in argv:
            return "\n".join(["xwininfo: Window id: 0x1 (the root window)", *tree]).encode()
        if "-root" in argv:
            return f"  Width: {root[0]}\n  Height: {root[1]}\n  Map State: IsViewable\n".encode()
        state = "IsUnMapped" if argv[-1] in hidden else "IsViewable"
        return f"  Map State: {state}\n".encode()

    return run


FRAME = '     0x20001 "frame": ("x" "X")  2600x1190+10+10  +10+10'
CLIENT = '        0x40002 "Weston Compositor - screen0": ()  2560x1080+20+90  +30+100'
SECOND = '     0x60003 "other": ()  2560x1080+0+0  +0+0'


def test_the_window_is_found_by_its_size() -> None:
    size = (2560, 1080)
    found = xwindow.find(size, tools([FRAME, CLIENT]))
    assert found == xwindow.Window("0x40002", *size, 30, 100)
    assert xwindow.find(size, tools([FRAME, CLIENT, SECOND], hidden=["0x60003"])) == found


@pytest.mark.parametrize(
    ("tree", "root", "why"),
    [
        ([FRAME], (2880, 1800), "found none"),
        ([CLIENT, SECOND], (2880, 1800), "found 0x40002 .* at 30,100; 0x60003 .* at 0,0"),
        ([CLIENT], (2580, 1800), "partly off the 2580x1800 screen"),
        ([CLIENT], (2880, 1100), "partly off"),
        ([CLIENT.replace("+30+100", "+-5+100")], (2880, 1800), "partly off"),
    ],
)
def test_no_other_window_will_do(tree: list[str], root: tuple[int, int], why: str) -> None:
    with pytest.raises(xwindow.WindowError, match=why):
        xwindow.find((2560, 1080), tools(tree, root))


def test_a_window_that_was_resized_is_refused() -> None:
    window = xwindow.Window("0x1", W + 2, H, 0, 0)
    with pytest.raises(xwindow.WindowError, match=f"now {W}x{H}"):
        xwindow.grab(window, lambda _: xwd(picture()))


def test_an_x_tool_that_fails_says_why() -> None:
    with pytest.raises(xwindow.WindowError, match=r"exit 3: no display"):
        xwindow.call(
            [sys.executable, "-c", "import sys; sys.stderr.write('no display'); sys.exit(3)"]
        )


# regions, the display collector and its calibration


def calibrated(tmp_path: Path) -> Path:
    """Calibrate on the pictures above; the proposal's path."""
    lit: set[str] = set()

    def show(name: str, value: int) -> None:
        (lit.add if value else lit.discard)(name)

    frames = tmp_path / "frames"
    frames.mkdir()
    waits: list[float] = []
    found = collect_display.Calibration(
        frames, show, lambda: picture(sorted(lit)), waits.append
    ).run()
    assert waits == [2.0] * 9
    found.write(tmp_path / "display-regions.json")
    return tmp_path / "display-regions.json"


@pytest.mark.usefixtures("small")
def test_calibration_finds_each_telltale(tmp_path: Path) -> None:
    proposal = calibrated(tmp_path)
    known = reg.load(proposal, (W, H))
    boxes = {name: r.box for name, r in known.regions.items()}
    assert boxes == {
        "turn-left": SPOTS["turn_left"],
        "turn-right": SPOTS["turn_right"],
        "brake": SPOTS["parking_brake"],
        "qnx-zone": (32, 9, 32, 18),
    }
    assert known.confirmed is None
    assert known.regions["brake"].on == (0x20, 0xE0, 0x20)
    assert known.regions["brake"].off == (0x20, 0x30, 0x20)
    assert (tmp_path / "frames" / "annotated.ppm").is_file()
    assert len(list((tmp_path / "frames").glob("calibrate-*.ppm"))) == 9
    with pytest.raises(xwindow.WindowError, match="calibrated at 64x36, the window is 65x36"):
        reg.load(proposal, (65, 36))


@pytest.mark.usefixtures("small")
def test_a_telltale_that_changes_nothing_is_refused(tmp_path: Path) -> None:
    calibration = collect_display.Calibration(tmp_path, lambda *_: None, picture, lambda _: None)
    with pytest.raises(xwindow.WindowError, match="turn-left: nothing changed"):
        calibration.run()


@pytest.mark.usefixtures("small")
def test_confirming_installs_the_regions_and_crops_the_frames(tmp_path: Path) -> None:
    proposal, installed = calibrated(tmp_path), tmp_path / "installed.json"
    collect_display.confirm(proposal, "2026-12-22", installed)
    known = reg.load(installed, (W, H))
    assert known.confirmed == "2026-12-22"
    left, top, width, height = known.kept()
    assert (left, top, width, height) == (30, 7, 34, 22)
    for path in (tmp_path / "frames").glob("*.ppm"):
        image = xwindow.from_ppm(path.read_bytes())
        assert (image.x, image.y, image.width, image.height) == known.kept()
    collect_display.confirm(proposal, "2026-12-22", installed)  # again: nothing left to crop
    empty = tmp_path / "none.json"
    with pytest.raises(xwindow.WindowError, match="no regions to confirm"):
        collect_display.confirm(empty, "2026-12-22", installed)


@pytest.mark.usefixtures("small")
def test_the_band_is_added_from_two_frames(tmp_path: Path) -> None:
    proposal = calibrated(tmp_path)
    before, after = tmp_path / "frames" / "a.ppm", tmp_path / "frames" / "b.ppm"
    image = picture()
    before.write_bytes(image.ppm())
    with pytest.raises(xwindow.WindowError, match="no band"):
        collect_display.add_band(proposal, before, before)
    banded = bytearray(image.rgb)
    for y in range(9, 12):
        banded[3 * (y * W + 32) : 3 * (y * W + W)] = b"\xe0\0\0" * 32
    after.write_bytes(xwindow.Image(W, H, bytes(banded)).ppm())
    collect_display.add_band(proposal, before, after)
    band = reg.load(proposal, (W, H)).regions["red-band"]
    assert band.box == (32, 9, 32, 3)
    assert band.on == (0xE0, 0, 0)


def banded(top: int = 9, red: int = 0xE0) -> xwindow.Image:
    """The dark window with a red band across the guest's picture."""
    rgb = bytearray(picture().rgb)
    for y in range(top, top + 3):
        rgb[3 * (y * W + 32) : 3 * (y * W + W)] = bytes([red, 0, 0]) * 32
    return xwindow.Image(W, H, bytes(rgb))


@pytest.mark.usefixtures("small")
def test_the_outline_surrounds_the_band_on_cropped_frames(tmp_path: Path) -> None:
    proposal = calibrated(tmp_path)
    kept = reg.load(proposal, (W, H)).kept()
    before, after = tmp_path / "frames" / "a.ppm", tmp_path / "frames" / "b.ppm"
    before.write_bytes(picture().crop(kept).ppm())
    after.write_bytes(banded(14).crop(kept).ppm())
    collect_display.add_band(proposal, before, after)
    assert reg.load(proposal, (W, H)).regions["red-band"].box == (32, 14, 32, 3)
    shown = xwindow.from_ppm((tmp_path / "frames" / "annotated.ppm").read_bytes())
    assert (shown.x, shown.y, shown.width, shown.height) == kept
    line = tuple(reg.OUTLINE)
    # above, below and left of the band; its right side is the window's edge
    assert shown.crop((30, 12, 34, 1)).mean() == line
    assert shown.crop((30, 18, 34, 1)).mean() == line
    assert shown.crop((30, 12, 1, 7)).mean() == line
    assert shown.crop((32, 14, 32, 3)).mean() == (0xE0, 0, 0)


def kept_frames(tmp_path: Path, known: reg.Regions, shown: Sequence[xwindow.Image]) -> int:
    """How many frames a collector with these regions keeps of what is shown."""
    frames = tmp_path / f"kept-{len(list(tmp_path.iterdir()))}"
    frames.mkdir()
    images = iter(shown)
    collector = collect_display.Collector(
        io.StringIO(),
        frames,
        known,
        counted(len(shown)),
        lambda: next(images),
        sleep=lambda _: None,
    )
    collector.run()
    return len(list(frames.glob("*.ppm")))


@pytest.mark.usefixtures("small")
def test_a_band_that_changes_no_region_leaves_a_frame(tmp_path: Path) -> None:
    proposal, installed = calibrated(tmp_path), tmp_path / "installed.json"
    proposed = reg.load(proposal, (W, H))
    # so dark that the mean of the whole zone keeps its state too
    dim = 0x40
    shown = [picture(), picture(), banded(9, dim), banded(9, dim), banded(10, dim)]
    assert len({tuple(proposed.states(i).items()) for i in shown}) == 1
    assert kept_frames(tmp_path, proposed, shown) == 1  # not confirmed: only a changed region
    collect_display.confirm(proposal, "2026-12-22", installed)
    confirmed = reg.load(installed, (W, H))
    assert kept_frames(tmp_path, confirmed, shown) == 3
    band = reg.Region((32, 9, 32, 3), (0xE0, 0, 0), (0x10, 0x10, 0x10))
    with_band = reg.Regions((W, H), "2026-12-22", {**confirmed.regions, "red-band": band})
    moved = [picture(), banded(23, dim), banded(), banded()]
    assert kept_frames(tmp_path, with_band, moved) == 2


def test_a_covered_region_is_unknown() -> None:
    region = reg.Region((36, 14, 3, 3), (32, 224, 32), (32, 48, 32))
    white = xwindow.Image(W, H, b"\xff" * (3 * W * H))
    assert [reg.state_of(i, region) for i in (picture(["turn_left"]), picture(), white)] == [
        "on",
        "off",
        "unknown",
    ]


@pytest.mark.usefixtures("small")
def test_the_display_log_is_what_the_adapter_reads(tmp_path: Path) -> None:
    proposal = calibrated(tmp_path)
    collect_display.confirm(proposal, "2026-12-22", tmp_path / "installed.json")
    known = reg.load(tmp_path / "installed.json", (W, H))
    frames = tmp_path / "run"
    frames.mkdir()
    shown: Iterator[list[str]] = iter([[], [], ["turn_left"], ["turn_left"], []])
    clock = [0]

    def take() -> xwindow.Image:
        clock[0] += 450_000_000 if clock[0] == 400_000_000 else 50_000_000  # the third is slow
        return picture(next(shown))

    def sleep(seconds: float) -> None:
        clock[0] += round(seconds * NS)

    path = tmp_path / "display.jsonl"
    with path.open("w", encoding="utf-8") as out:
        collector = collect_display.Collector(
            out, frames, known, counted(5), take, lambda: clock[0], sleep
        )
        collector.header(xwindow.Window("0x1", W, H, 0, 0))
        collector.run()
    events, adapter = decoded("p-display", path)
    assert adapter.unusable is None
    changes = [
        (e.attrs["region"], e.attrs["state"], e.attrs["t_lo"], e.t)
        for e in events
        if e.attrs["timing"] == "sampled"
    ]
    # grabs at 0, 200, 400 (until 850), 1000 and 1200 ms
    assert changes == [
        ("turn-left", "on", 200_000_000, 850_000_000),
        ("turn-left", "off", 1_000_000_000, 1_250_000_000),
    ]
    assert [(x.reason, x.count) for x in adapter.losses] == [("missed grabs", 2)]
    saved = {p.stem for p in frames.glob("*.ppm")}
    assert saved == {e.attrs["frame_sha256"] for e in events}


@pytest.mark.usefixtures("small")
def test_before_calibration_nothing_is_decoded_or_kept(tmp_path: Path) -> None:
    path = tmp_path / "display.jsonl"
    known = reg.load(tmp_path / "absent.json", (W, H))
    with path.open("w", encoding="utf-8") as out:
        collector = collect_display.Collector(out, tmp_path, known, counted(2), picture)
        collector.header(xwindow.Window("0x1", W, H, 0, 0))
        collector.run()
    assert not list(tmp_path.glob("*.ppm"))
    events, adapter = decoded("p-display", path)
    assert (events, adapter.unusable, adapter.lost) == ([], "regions not confirmed", 0)


def test_only_an_x11_session_will_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    monkeypatch.setattr(signal, "signal", lambda *_: None)
    assert collect_display.main([str(tmp_path)]) == 1
    assert "needs an X11 session" in capsys.readouterr().err
    assert collect_display.main(["--calibrate"]) == 2
    assert not list(tmp_path.iterdir())


def test_a_grab_of_the_real_size_is_quick_enough() -> None:
    """Reading and decoding must leave room in the 200 ms period: a loose bound, not a result."""
    size = (2560, 1080)
    header = xwd(xwindow.Image(1, 1, b"\0\0\0"))[:100]
    fields = list(struct.unpack(">25I", header))
    fields[0], fields[4], fields[5], fields[12], fields[19] = 100, *size, size[0] * 4, 0
    data = struct.pack(">25I", *fields) + os.urandom(1 << 10) * (size[0] * size[1] * 4 >> 10)
    known = reg.Regions(
        size, None, {"qnx-zone": reg.Region(reg.qnx_zone(size), (90, 90, 90), (0, 0, 0))}
    )
    took = []
    for _ in range(3):
        start = time.perf_counter()
        image = xwindow.from_xwd(data)
        image.crop(known.kept()).ppm()
        known.states(image)
        took.append(time.perf_counter() - start)
    assert min(took) < 0.15


def test_letters_are_drawn_for_every_region_name() -> None:
    names = [*(n for n, _ in collect_display.TELLTALES), "qnx-zone", "red-band"]
    assert set("".join(names)) <= set(reg.LETTERS)
    assert all(len(rows) == reg.LETTER_ROWS for rows in reg.LETTERS.values())
    out = io.BytesIO(reg.outlined(picture(), {}).ppm())
    assert out.getvalue() == picture().ppm()
