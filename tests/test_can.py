# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``socketcan-log`` on files written here: frames in candump's log format, stamped by a realtime
clock whose true relation to the raw clock the test knows."""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from instrument_support import fake_seams

from hopbound.instrument import can
from hopbound.instrument.adapters import make_adapter
from hopbound.instrument.can import Anchor, SocketcanLogAdapter, segments_of
from hopbound.instrument.capture import Options, Target, arm_check, capture
from hopbound.instrument.decode import decode
from hopbound.instrument.events import Event

MS = 1_000_000
RAW0 = 5_000_000_000_000
REAL0 = 1_800_000_000_000_000_000
HEADER = "# collector=test clock_source=CLOCK_REALTIME anchor_clock=CLOCK_MONOTONIC_RAW"
DECODE: dict[str, Any] = {
    "0x300": {
        "boundary": "b0",
        "fields": {
            "signal": {"shift": 8, "bits": 8, "names": {1: "speed", 2: "left"}},
            "value": {"shift": 16, "bits": 16},
        },
    },
    "0x100": {"boundary": "b1", "signals": {"speed": {"shift": 0, "bits": 16}}},
    "0x110": {
        "boundary": "b1",
        "signals": {"left": {"shift": 0, "bits": 1}, "right": {"shift": 1, "bits": 1}},
    },
    "0x140": {"kind": "notice", "fields": {"mask": {"shift": 0, "bits": 16}}},
}
PROBE: dict[str, Any] = {
    "id": "p-can",
    "domain": "host",
    "source": "socketcan-log",
    "args": {
        "file": "can.log",
        "timing": "mapped",
        "clock_source": "CLOCK_REALTIME",
        "anchor_clock": "CLOCK_MONOTONIC_RAW",
        "decode": DECODE,
    },
}
CHAIN: dict[str, Any] = {
    "schema": "hopbound/chain/v0",
    "path": {"id": "c"},
    "boundaries": [
        {"id": "b0", "probe": "p-can", "observed": True},
        {"id": "b1", "probe": "p-can", "observed": True},
    ],
    "hops": [{"from": "b0", "to": "b1", "visibility": "platform"}],
    "correlation": {"strategy": "stimulus-encoded", "decoder": "none-yet"},
}


def drifting(ppm: float = 20.0) -> Callable[[int], int]:
    """Realtime as a function of the time since ``RAW0``, on a steady rate."""
    return lambda since: REAL0 + since + round(since * ppm / 1e6)


@dataclass
class Log:
    """A collector's file: anchors every 100 ms, frames in between, as they are read."""

    real: Callable[[int], int] = field(default_factory=drifting)
    count: int = 8
    state: dict[str, Any] = field(default_factory=dict)  # anchor number -> fields that differ
    freq: int = 20 * 65536
    lines: list[str] = field(default_factory=lambda: [HEADER])

    def anchor(self, i: int) -> str:
        since = i * 100 * MS
        fields = {
            "adj": 0,
            "freq": self.freq,
            "offset": 0,
            "tick": 10000,
            "constant": 7,
            "status": 0x2001,
        }
        fields |= self.state.get(str(i), {})
        said = " ".join(f"{k}={v}" for k, v in fields.items())
        raw = RAW0 + since
        return f"# anchor raw={raw - 200} real={self.real(since)} raw2={raw + 200} {said}"

    def frame(self, since: int, body: str, drops: int | None = 0) -> str:
        sec, ns = divmod(self.real(since), 1_000_000_000)
        end = "" if drops is None else f" drops={drops}"
        return f"({sec}.{ns // 1000:06d}) vcan0 {body}{end}"

    def write(
        self, path: Path, frames: Sequence[tuple[int, str]] = (), stop: str = "# stop drops=0"
    ) -> Path:
        timed = [(i * 100 * MS, self.anchor(i)) for i in range(self.count)]
        timed += [(since, self.frame(since, body)) for since, body in frames]
        ordered = [text for _, text in sorted(timed, key=lambda x: x[0])]
        path.write_text("\n".join([*self.lines, *ordered, *([stop] if stop else [])]) + "\n")
        return path


SPEED = "100#4006000000000000"  # 0x0640 = 1600, little-endian


def read(path: Path, probe: dict[str, Any] | None = None) -> tuple[list[Event], Any]:
    adapter = make_adapter("socketcan-log", "host-raw")
    return list(adapter.read(path, CHAIN, probe or PROBE)), adapter


def test_frames_become_an_event_per_signal(tmp_path: Path) -> None:
    frames = [
        (10 * MS, "300#0101400601000000"),
        (120 * MS, SPEED),
        (130 * MS, "110#0200000000000000"),
        (140 * MS, "140#0040050001000000"),
        (150 * MS, "7FF#00"),
        (160 * MS, "100#R"),
    ]
    events, adapter = read(Log().write(tmp_path / "can.log", frames))
    said = [
        (e.boundary, *(e.attrs.get(k) for k in ("can_id", "signal", "value", "kind", "mask")))
        for e in events
    ]
    assert said == [
        ("b0", "0x300", "speed", 1600, None, None),
        ("b1", "0x100", "speed", 1600, None, None),
        ("b1", "0x110", "left", 0, None, None),
        ("b1", "0x110", "right", 1, None, None),
        ("p-can", "0x140", None, None, "notice", 0x4000),
    ]
    assert [e.item for e in events] == [0, 1, 2, 3, 4]
    assert events[2].src == events[3].src  # one frame
    assert {e.attrs["timing"] for e in events} == {"mapped"}
    assert events[0].attrs["data"] == "0101400601000000"
    assert (adapter.lost, adapter.refused) == (0, None)
    assert "unknown-id 0x7ff: 1 frame(s)" in adapter.report
    assert "unknown-id 0x100: 1 frame(s)" in adapter.report  # a remote frame has no data


@pytest.mark.parametrize("ppm", [-480.0, 0.0, 20.0, 480.0])
def test_the_true_time_lies_within_both_errors(tmp_path: Path, ppm: float) -> None:
    at = [i * 7 * MS + 1234 for i in range(1, 95)]
    log = Log(drifting(ppm), freq=round(ppm * 65536))
    events, _ = read(log.write(tmp_path / "can.log", [(t, SPEED) for t in at]))
    assert len(events) == len(at)
    for event, since in zip(events, at, strict=True):
        assert abs(event.t - (RAW0 + since)) <= event.attrs["err_est_ns"]
        assert event.attrs["err_est_ns"] <= event.attrs["err_bound_ns"]


def test_a_rate_that_changes_at_an_anchor_stays_within_the_errors(tmp_path: Path) -> None:
    change = 300 * MS

    def real(since: int) -> int:
        return drifting(0.0)(since) + max(since - change, 0) * 100 // 1_000_000

    states = {str(i): {"freq": 100 * 65536} for i in range(3, 8)}
    log = Log(real, state=states, freq=0)
    at = [i * 9 * MS for i in range(1, 75)]
    events, adapter = read(log.write(tmp_path / "can.log", [(t, SPEED) for t in at]))
    assert {e.attrs["timing"] for e in events} == {"mapped"}
    for event, since in zip(events, at, strict=True):
        assert abs(event.t - (RAW0 + since)) <= event.attrs["err_est_ns"]
    estimates = [e.attrs["err_est_ns"] for e in events]
    assert max(estimates) > min(estimates) + 9000  # the segments beside the change say so
    assert any("largest err_est_ns" in line for line in adapter.report)


def steps_at(at_ns: int, size: int) -> Callable[[int], int]:
    return lambda since: drifting()(since) + (size if since >= at_ns else 0)


@pytest.mark.parametrize("size", [-2_000_000_000, -300_000, 300_000, 5 * MS])
@pytest.mark.parametrize("segment", [0, 3, 6])
def test_a_realtime_step_voids_its_segment_and_no_other(
    tmp_path: Path, size: int, segment: int
) -> None:
    real = steps_at(segment * 100 * MS + 50 * MS, size)
    at = [i * 10 * MS + 5 * MS for i in range(70)]
    events, adapter = read(Log(real).write(tmp_path / "can.log", [(t, SPEED) for t in at]))
    for event, since in zip(events, at, strict=True):
        if since // (100 * MS) == segment:
            assert event.attrs["timing"] == "order"
            assert "err_est_ns" not in event.attrs
        else:
            assert event.attrs["timing"] == "mapped"
            assert abs(event.t - (RAW0 + since)) <= event.attrs["err_est_ns"]
    assert [line for line in adapter.report if "realtime stepped" in line] != []
    assert "10 frame(s) only ordered: step" in adapter.report


@pytest.mark.parametrize("ppm", [-500.0, 500.0])
def test_a_steady_drift_is_no_step(ppm: float) -> None:
    log = Log(drifting(ppm), freq=0)
    anchors = [can._anchor(log.anchor(i)) for i in range(2)]
    # even alone, where only the rate the kernel was told to run at can be compared with
    assert [s.void for s in segments_of([a for a in anchors if a is not None])] == [None]


@pytest.mark.parametrize(
    ("changed", "why"),
    [
        ({"tick": 10001}, "discipline-changed"),
        ({"constant": 6}, "discipline-changed"),
        ({"status": 0x2041}, "discipline-changed"),
        ({"adj": -1}, "adjtimex failed"),
    ],
)
def test_a_changed_discipline_marks_the_segments_beside_it(
    tmp_path: Path, changed: dict[str, int], why: str
) -> None:
    at = [i * 100 * MS + 50 * MS for i in range(7)]
    log = Log(state={"4": changed})
    events, adapter = read(log.write(tmp_path / "can.log", [(t, SPEED) for t in at]))
    assert [e.attrs["timing"] == "order" for e in events] == [i in (3, 4) for i in range(7)]
    assert f"2 frame(s) only ordered: {why}" in adapter.report


@pytest.mark.parametrize("status", [0x2001, 0x0001])  # an offset in ns, and in us
def test_an_offset_being_worked_off_is_mapped_within_the_bound(tmp_path: Path, status: int) -> None:
    """5 ms, worked off by 1/512 of what is left each second: the rate differs by up to 10 ppm."""
    offset = 5 * MS if status & 0x2000 else 5000
    states = {str(i): {"offset": offset, "status": status} for i in range(8)}
    log = Log(drifting(20.0 + 5000 / 512), state=states)
    at = [i * 9 * MS for i in range(1, 75)]
    events, adapter = read(log.write(tmp_path / "can.log", [(t, SPEED) for t in at]))
    assert {e.attrs["timing"] for e in events} == {"mapped"}
    assert not any("only ordered" in line for line in adapter.report)
    for event, since in zip(events, at, strict=True):
        assert abs(event.t - (RAW0 + since)) <= event.attrs["err_bound_ns"]


def test_frames_outside_the_anchors_are_only_ordered(tmp_path: Path) -> None:
    frames = [(-5 * MS, SPEED), (50 * MS, SPEED), (705 * MS, SPEED)]
    events, adapter = read(Log().write(tmp_path / "can.log", frames))
    assert [e.attrs["timing"] for e in events] == ["order", "mapped", "order"]
    assert "1 frame(s) only ordered: before the first anchor" in adapter.report
    assert "1 frame(s) only ordered: after the last anchor" in adapter.report
    assert adapter.lost == 0


def test_a_frame_read_after_the_next_anchor_is_mapped_where_it_was_stamped(
    tmp_path: Path,
) -> None:
    log = Log()
    late = [log.anchor(0), log.anchor(1), log.frame(80 * MS, SPEED), log.anchor(2)]
    path = tmp_path / "can.log"
    path.write_text("\n".join([HEADER, *late, log.frame(190 * MS, SPEED), "# stop drops=0"]))
    events, _ = read(path)
    assert [e.attrs["timing"] for e in events] == ["mapped", "mapped"]
    assert abs(events[0].t - (RAW0 + 80 * MS)) <= events[0].attrs["err_est_ns"]
    path.write_text("\n".join([HEADER, log.anchor(0), log.anchor(1), log.frame(-1, SPEED)]))
    assert read(path)[0][0].attrs["timing"] == "order"
    path.write_text("\n".join([HEADER, log.anchor(0), log.frame(150 * MS, SPEED), log.anchor(1)]))
    assert read(path)[0][0].attrs["timing"] == "order"  # ahead of the anchor after it
    path.write_text("\n".join([HEADER, log.anchor(0), log.frame(10 * MS, SPEED)]))
    assert read(path)[0][0].attrs["timing"] == "order"  # one anchor maps nothing


BASE = Anchor(0, 0, 100, 0, 0, 0, 10000, 7, 0x2001)


def test_the_bound_by_hand() -> None:
    """Half the wider bracket, 1 us of stamp, then (rate change + offset slew + 500 ppm) x L / 2.
    MAX_TICKADJ is `#define MAX_TICKADJ 500LL /* usecs */`, Linux v6.8 kernel/time/ntp.c:43: the
    most adjtime() slews a second by."""
    assert abs(can.MAX_TICKADJ - 500e-6) < 1e-12
    after = replace(BASE, raw1=100_000_000, real=100_000_050, raw2=100_000_300)
    (plain,) = segments_of([BASE, after])
    assert plain.bound == 150 + 1000 + 25_001  # L is 100 000 100 ns
    (freq,) = segments_of([BASE, replace(after, freq=10 * 65536)])
    assert freq.bound == 150 + 1000 + 25_501  # 10 ppm more
    (nano,) = segments_of([BASE, replace(after, offset=-512_000)])  # 512 us >> 9: 1000 ns a second
    assert nano.bound == 150 + 1000 + 25_051
    micro = [replace(a, status=1) for a in (BASE, replace(after, offset=512))]
    assert segments_of(micro)[0].bound == nano.bound
    assert plain.est == plain.bound  # nothing beside it to estimate from


# Loss


def test_what_the_socket_dropped_is_lost_when_it_was(tmp_path: Path) -> None:
    log = Log()
    body = [log.anchor(0), log.frame(10 * MS, SPEED), log.frame(20 * MS, SPEED, 3), log.anchor(1)]
    path = tmp_path / "can.log"
    path.write_text("\n".join([HEADER, *body, "# stop drops=5"]) + "\n")
    _, adapter = read(path)
    assert adapter.lost == 5
    first, second = adapter.losses
    assert (first.reason, first.count, second.count) == ("socket drops", 3, 2)
    assert abs(first.first - (RAW0 + 10 * MS)) < MS and abs(first.last - (RAW0 + 20 * MS)) < MS
    assert second.last == RAW0 + 100 * MS + 200


def test_a_missing_stop_line_and_malformed_lines_are_loss(tmp_path: Path) -> None:
    log = Log()
    path = log.write(tmp_path / "can.log", [(10 * MS, SPEED)], stop="")
    assert read(path)[1].lost == 1
    with path.open("a") as handle:
        handle.write("(12.5) vcan0 100#00\n# anchor raw=1\n" + log.anchor(0) + "\n# stop drops=0\n")
    _, adapter = read(path)
    assert adapter.lost == 3  # the last anchor runs back in time
    assert "3 malformed line(s)" in adapter.report


@given(st.lists(st.one_of(st.text(max_size=60), st.binary(max_size=40)), max_size=8))
def test_any_lines_between_good_ones_never_raise(noise: list[str | bytes]) -> None:
    raw = [n.encode("utf-8", "surrogatepass") if isinstance(n, str) else n for n in noise]
    with tempfile.TemporaryDirectory() as root:
        path = Log().write(Path(root) / "can.log", [(10 * MS, SPEED)])
        path.write_bytes(path.read_bytes() + b"\n".join(raw))
        events, adapter = read(path)
        assert len(events) == 1
        broken = [x for x in b"\n".join(raw).split(b"\n") if x.strip()]
        assert adapter.lost == len(broken)


# What is refused


def bad(**args: Any) -> dict[str, Any]:
    return {**PROBE, "args": {**PROBE["args"], **args}}


@pytest.mark.parametrize(
    ("decode_table", "reason"),
    [
        ("x", "not a table of identifiers"),
        ({"256": DECODE["0x100"]}, "not an identifier in lower-case hexadecimal"),
        ({"0x100": {}}, "needs signals or fields"),
        ({"0x100": {**DECODE["0x100"], "boundary": "b9"}}, "boundary b9 is not this probe's"),
        ({"0x100": {"signals": {}}}, "no table of fields"),
        ({"0x100": {"signals": {"a": {"shift": 60, "bits": 5}}}}, "inside 64 bits"),
        ({"0x100": {"signals": {"a": {"shift": 0, "bits": 5, "names": 1}}}}, "names of field a"),
    ],
)
def test_a_decode_table_that_cannot_be_used(tmp_path: Path, decode_table: Any, reason: str) -> None:
    path = Log().write(tmp_path / "can.log")
    events, adapter = read(path, bad(decode=decode_table))
    assert events == [] and adapter.lost > 0
    assert reason in adapter.refused


def test_a_field_beyond_the_data_and_a_number_without_a_name(tmp_path: Path) -> None:
    frames = [(10 * MS, "110#"), (20 * MS, "300#0109000000000000")]
    events, adapter = read(Log().write(tmp_path / "can.log", frames))
    assert [(e.boundary, e.attrs["signal"]) for e in events] == [("b0", None)]
    assert adapter.lost == 0


@pytest.mark.parametrize(
    ("header", "reason"),
    [
        (HEADER.replace("REALTIME", "MONOTONIC"), "clock source CLOCK_MONOTONIC ≠ declared"),
        (HEADER.replace("MONOTONIC_RAW", "BOOTTIME"), "anchor clock CLOCK_BOOTTIME ≠ declared"),
        ("# no clocks named", "clock source None ≠ declared CLOCK_REALTIME"),
    ],
)
def test_a_header_with_another_clock_refuses_the_window_and_the_file(
    tmp_path: Path, header: str, reason: str
) -> None:
    path = Log(lines=[header]).write(tmp_path / "can.log", [(10 * MS, SPEED)])
    assert reason in read(path)[1].refused
    assert arm_check(PROBE, path) == "not_armed"
    probes = {
        "schema": "hopbound/probes/v0",
        "target": {"name": "t", "version": "0"},
        "reference_clock": "host-raw",
        "domains": [{"id": "host", "kind": "host", "clock": "host-raw", "binding": "x"}],
        "probes": [PROBE],
    }
    seams = fake_seams()
    seams.arm = arm_check
    target = Target(probes, CHAIN, tmp_path)
    with pytest.raises(Exception, match=reason) as refused:
        capture(target, 1, tmp_path / "b", Options(seams=seams))
    assert "window not opened" in str(refused.value)
    assert not (tmp_path / "b").exists()


def test_no_anchor_and_no_declared_clock_refuse_the_file(tmp_path: Path) -> None:
    path = tmp_path / "can.log"
    path.write_text(f"{HEADER}\n{Log().frame(0, SPEED)}\n# stop drops=0\n")
    assert read(path)[1].refused == "no anchor: no stamp can be mapped"
    path.write_text("")
    assert "clock source None" in read(path)[1].refused
    probe = {**PROBE, "args": {"decode": DECODE}}
    assert read(path, probe)[1].refused == "args.clock_source is not declared"


# In a bundle


def test_loss_before_the_window_is_not_the_window_s(tmp_path: Path) -> None:
    log = Log()
    early = [log.anchor(0), log.frame(10 * MS, SPEED), log.frame(20 * MS, SPEED, 2)]
    late = [log.anchor(1), log.frame(150 * MS, SPEED, 2), log.anchor(2), "# stop drops=2"]
    (tmp_path / "can.log").write_text("\n".join([HEADER, *early, *late]) + "\n")
    probes = {
        "schema": "hopbound/probes/v0",
        "target": {"name": "t", "version": "0"},
        "reference_clock": "host-raw",
        "domains": [{"id": "host", "kind": "host", "clock": "host-raw", "binding": "x"}],
        "probes": [PROBE],
    }
    for start, lost, seen in ((RAW0 + 100 * MS, 0, 1), (RAW0 + 15 * MS, 2, 2)):
        seams = fake_seams(clock=iter([start, start, RAW0 + 200 * MS]).__next__)
        out = tmp_path / f"b{lost}"
        bundle = capture(Target(probes, CHAIN, tmp_path), 1e-9, out, Options(seams=seams))
        assert bundle["counts"]["p-can"]["lost"] == lost
        assert bundle["counts"]["p-can"]["events"] == seen
        assert decode(out, bundle).reports["p-can"][0] == "mapped over 2 segment(s)"


def test_the_adapter_is_registered() -> None:
    assert isinstance(make_adapter("socketcan-log", "host-raw"), SocketcanLogAdapter)
