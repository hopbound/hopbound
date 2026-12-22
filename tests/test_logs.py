# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``vcockpit-state``, ``stamped-lines`` and ``display`` on files written here from the formats
their adapters document, and the arm checks on a collector's header."""

from __future__ import annotations

import json
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from hopbound.instrument.adapters import ARM_REASONS, make_adapter
from hopbound.instrument.capture import arm_check
from hopbound.instrument.events import Event
from hopbound.instrument.logs import arm_headed

MS = 1_000_000
RAW = "CLOCK_MONOTONIC_RAW"
CHAIN: dict[str, Any] = {
    "boundaries": [
        {"id": "b2", "signal": "x", "probe": "p-state"},
        {"id": "b3", "signal": "x", "probe": "p-state"},
        {"id": "b5", "signal": "x", "probe": "p-display"},
    ]
}


def read(source: str, path: Path, probe: dict[str, Any]) -> tuple[list[Event], Any]:
    adapter = make_adapter(source, "c")
    return list(adapter.read(path, CHAIN, probe)), adapter


def with_args(probe: dict[str, Any], **args: Any) -> dict[str, Any]:
    return {**probe, "args": {**probe["args"], **args}}


# vcockpit-state


STATE: dict[str, Any] = {
    "id": "p-state",
    "source": "vcockpit-state",
    "args": {
        "file": "state.log",
        "arm_file": "state-early.log",
        "timing": "sampled",
        "words": {
            "vehicle": {
                "boundary": "b2",
                "fields": {"speed": {"shift": 16, "bits": 16}, "left": {"shift": 0, "bits": 1}},
            },
            "commanded": {
                "boundary": "b3",
                "fields": {"left": {"shift": 0, "bits": 1}},
                "seq": {"shift": 32, "bits": 32},
                "keep": {"t_ms": {"shift": 16, "bits": 16}},
            },
            "faults": {"fields": {"mask": {"shift": 0, "bits": 16}}},
        },
    },
}


def word(value: int | None) -> str:
    return "absent" if value is None else f"0x{value:016x}"


def sample(
    t: int, commanded: int | None, vehicle: int | None, faults: int | None = 0, late: int = 0
) -> str:
    return (
        f"t_mono_ns={t} t_real_ns={t + 7} commanded={word(commanded)} vehicle={word(vehicle)} "
        f"faults={word(faults)} late={late}"
    )


def commanded(seq: int, bits: int) -> int:
    return seq << 32 | (seq * 16 & 0xFFFF) << 16 | bits


def state_file(path: Path, *lines: str) -> Path:
    path.write_text("".join(f"{line}\n" for line in lines))
    return path


def test_a_change_lies_between_the_line_before_and_the_line_after(tmp_path: Path) -> None:
    path = state_file(
        tmp_path / "s",
        sample(100, commanded(1, 0), 0),
        sample(110, commanded(2, 0), 0x0640_0001),
        sample(125, commanded(5, 1), 0x0640_0001, late=1),
        sample(130, commanded(6, 1), 0x0640_0001),
        sample(140, commanded(7, 0), 0x0640_0001, 0x4000),
    )
    events, adapter = read("vcockpit-state", path, STATE)
    first = [e for e in events if e.src == "s:1"]
    assert {(e.boundary, e.attrs["signal"], e.attrs["value"]) for e in first} == {
        ("b2", "speed", 0),
        ("b2", "left", 0),
        ("b3", "left", 0),
        ("p-state", "mask", 0),
    }
    assert {e.attrs["timing"] for e in first} == {"order"}
    speed, vehicle_left, gauge_left = (e for e in events if e.src in ("s:2", "s:3"))
    assert (speed.t, speed.attrs["t_lo"], speed.attrs["t_hi"]) == (125, 100, 125)
    assert (speed.attrs["value"], speed.attrs["timing"]) == (1600, "sampled")
    assert vehicle_left.boundary == "b2"
    assert (gauge_left.boundary, gauge_left.t, gauge_left.attrs["t_lo"]) == ("b3", 130, 110)
    said = {k: gauge_left.attrs[k] for k in ("seq", "missed", "t_ms", "late", "word")}
    assert said == {"seq": 5, "missed": 2, "t_ms": 80, "late": 1, "word": "commanded"}
    last = [e for e in events if e.src == "s:5"]
    assert [(e.attrs["signal"], e.attrs["timing"], e.t) for e in last] == [
        ("left", "order", 140),
        ("mask", "order", 140),
    ]
    assert adapter.lost == 0  # what the sampler did not see is recorded, not lost
    assert "commanded: 2 publish(es) not sampled" in adapter.report
    assert "5 line(s), 1 late" in adapter.report
    assert "bracket width ns: median 20, largest 25" in adapter.report


def test_a_word_that_goes_and_comes_back_and_a_restart(tmp_path: Path) -> None:
    path = state_file(
        tmp_path / "s",
        sample(1, commanded(9, 1), None),
        sample(2, None, None),
        sample(3, commanded(4, 1), None),
        sample(4, commanded(2, 1), None),
        sample(5, commanded(3, 1), None),
    )
    events, adapter = read("vcockpit-state", path, STATE)
    left = [(e.src, e.attrs["seq"], e.attrs["missed"]) for e in events if e.boundary == "b3"]
    assert left == [("s:1", 9, 0), ("s:3", 4, 0)]
    assert not [e for e in events if e.boundary == "b2"]
    assert "commanded: 0 publish(es) not sampled" in adapter.report


GOOD = sample(100, commanded(1, 0), 0)


@pytest.mark.parametrize(
    "line",
    [
        GOOD[:-1],
        GOOD.replace("late=0", "late=2"),
        GOOD.replace("0x", "0X", 1),
        GOOD + " more",
        sample(99, 0, 0),
        "vcockpit-state: 64 MiB written, output ends",
        "\xff",
    ],
)
def test_a_line_that_is_not_a_sample_is_lost(tmp_path: Path, line: str) -> None:
    events, adapter = read("vcockpit-state", state_file(tmp_path / "s", GOOD, line), STATE)
    assert adapter.lost == 1
    assert len(events) == 4


@pytest.mark.parametrize(
    ("words", "reason"),
    [
        (None, "not a table of commanded, vehicle, faults"),
        ({"other": {}}, "not a table of commanded"),
        ({"faults": 1}, "args.words faults: not a table"),
        ({"faults": {"fields": {}}}, "no table of fields"),
        ({"faults": {"boundary": "b5", "fields": {"m": {"shift": 0, "bits": 1}}}}, "boundary b5"),
        ({"faults": {"fields": {"m": {"shift": 0, "bits": 1}}, "seq": 3}}, "field seq needs"),
    ],
)
def test_words_that_cannot_be_split(tmp_path: Path, words: Any, reason: str) -> None:
    path = state_file(tmp_path / "s", GOOD)
    _, adapter = read("vcockpit-state", path, with_args(STATE, words=words))
    assert reason in adapter.refused and adapter.lost == 1


def test_the_state_probe_arms_on_an_early_copy(tmp_path: Path) -> None:
    path = tmp_path / "state.log"  # not there before `stop`
    assert arm_check(STATE, path) == "not_armed"
    assert ARM_REASONS["vcockpit-state"](path, STATE) == "state-early.log: no sample in it"
    state_file(tmp_path / "state-early.log", "rubbish")
    assert arm_check(STATE, path) == "not_armed"
    state_file(tmp_path / "state-early.log", "rubbish", GOOD)
    assert arm_check(STATE, path) == "armed"


# stamped-lines


LINES: dict[str, Any] = {
    "id": "p-log",
    "source": "stamped-lines",
    "args": {
        "file": "log.jsonl",
        "clock_source": RAW,
        "patterns": {"stale": r"stale mask=(?P<mask>0x[0-9a-f]+)( of (?P<all>\d+))?", "any": "a"},
    },
}


def header(**more: Any) -> dict[str, Any]:
    return {"collector": "test", "clock_source": RAW, **more}


def jsonl(path: Path, *lines: Any) -> Path:
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


def test_lines_are_matched_and_their_groups_kept(tmp_path: Path) -> None:
    path = jsonl(
        tmp_path / "l",
        header(),
        {"t": 5, "line": "got stale mask=0x20"},
        {"t": 6, "line": "fine"},
        {"t": 7, "line": "cut o", "partial": True},
    )
    events, adapter = read("stamped-lines", path, LINES)
    assert [(e.boundary, e.t, e.attrs) for e in events] == [
        (
            "p-log",
            5,
            {
                "timing": "upper-bound",
                "match": ["stale", "any"],
                "mask": "0x20",
                "line": "got stale mask=0x20",
            },
        ),
        ("p-log", 6, {"timing": "upper-bound", "match": [], "line": "fine"}),
    ]
    assert adapter.lost == 1
    assert (adapter.losses[0].reason, adapter.losses[0].first) == ("partial line", 7)
    assert adapter.report == ["1 line(s) partial or not readable"]


@pytest.mark.parametrize(
    "line", ["{", "[1]", '{"t": 1}', '{"t": "1", "line": "x"}', '{"t": 1, "line": 2}']
)
def test_a_line_that_does_not_fit_is_lost(tmp_path: Path, line: str) -> None:
    path = jsonl(tmp_path / "l", header())
    path.write_text(path.read_text() + line + "\n")
    assert read("stamped-lines", path, LINES)[1].lost == 1


@pytest.mark.parametrize(
    ("patterns", "reason"),
    [({"a": "("}, "args.patterns:"), ({"a": 1}, "not a table"), ("x", "not")],
)
def test_patterns_that_cannot_be_used(tmp_path: Path, patterns: Any, reason: str) -> None:
    path = jsonl(tmp_path / "l", header())
    assert reason in read("stamped-lines", path, with_args(LINES, patterns=patterns))[1].refused


# display


DISPLAY: dict[str, Any] = {
    "id": "p-display",
    "source": "display",
    "args": {"file": "d.jsonl", "clock_source": RAW, "timing": "sampled"},
}
CONFIRMED = header(period_ns=200 * MS, regions_confirmed=True)


def grab(slot: float, took: int = 30, **regions: str) -> dict[str, Any]:
    t0 = round(slot * 200 * MS)
    return {"t0": t0, "t1": t0 + took * MS, "frame_sha256": "ab", "regions": regions}


def test_a_region_changed_between_two_grabs(tmp_path: Path) -> None:
    path = jsonl(
        tmp_path / "d",
        CONFIRMED,
        grab(0, red="off", left="off"),
        grab(1.05, red="off", left="off"),
        grab(2, red="on", left="off"),
        grab(3, 60, red="unknown", left="off"),
    )
    events, adapter = read("display", path, DISPLAY)
    assert [(e.attrs["region"], e.attrs["was"], e.attrs["state"]) for e in events] == [
        ("left", None, "off"),
        ("red", None, "off"),
        ("red", "off", "on"),
        ("red", "on", "unknown"),
    ]
    assert [e.attrs["timing"] for e in events] == ["order", "order", "sampled", "sampled"]
    turned = events[2]
    assert turned.boundary == "b5"
    assert (turned.attrs["t_lo"], turned.t) == (210 * MS, 430 * MS)
    assert (turned.attrs["grab_ns"], turned.attrs["frame_sha256"]) == (30 * MS, "ab")
    assert turned.attrs["regions"] == {"red": "on", "left": "off"}
    assert (adapter.lost, adapter.unusable) == (0, None)
    assert "4 grab(s) of 4 expected" in adapter.report
    assert "grab_ns: median 30000000, largest 60000000" in adapter.report
    assert "1 grab(s) with a region that is neither on nor off" in adapter.report


def test_the_regions_a_file_can_speak_of(tmp_path: Path) -> None:
    path = jsonl(tmp_path / "d", CONFIRMED, grab(0, red="off"))
    assert read("display", path, DISPLAY)[1].regions == {"red"}
    named = header(period_ns=200 * MS, regions_confirmed=True, regions=["left", "red"])
    assert read("display", jsonl(tmp_path / "e", named), DISPLAY)[1].regions == {"left", "red"}


def test_the_region_that_is_lit_whenever_the_display_can_be_read(tmp_path: Path) -> None:
    probe = {**DISPLAY, "args": {**DISPLAY["args"], "lit_region": "zone"}}
    dark = [grab(0, red="off", zone="on"), grab(1, red="off", zone="off")]
    events, adapter = read("display", jsonl(tmp_path / "d", CONFIRMED, *dark), probe)
    assert {e.attrs["lit_region"] for e in events} == {"zone"}
    assert "1 grab(s) with region zone not on: not readable" in adapter.report
    assert adapter.unusable is None
    _, without = read("display", jsonl(tmp_path / "e", CONFIRMED, grab(0, red="off")), probe)
    assert without.unusable == "region zone not calibrated: not judged"


def test_missed_grabs_are_lost_when_they_were(tmp_path: Path) -> None:
    path = jsonl(tmp_path / "d", CONFIRMED, *(grab(s, red="off") for s in (0, 1, 4, 5)))
    _, adapter = read("display", path, DISPLAY)
    assert adapter.lost == 2
    (loss,) = adapter.losses
    assert (loss.count, loss.first, loss.last) == (2, 200 * MS, 800 * MS)
    assert "4 grab(s) of 6 expected" in adapter.report


def test_regions_nobody_confirmed_make_the_probe_unusable(tmp_path: Path) -> None:
    path = jsonl(tmp_path / "d", header(period_ns=1, regions_confirmed=False), grab(0))
    events, adapter = read("display", path, DISPLAY)
    assert (events, adapter.unusable) == ([], "regions not confirmed")
    assert (adapter.lost, adapter.refused) == (0, None)


@pytest.mark.parametrize(
    "changed",
    [{"t0": "1"}, {"t1": 0}, {"regions": 1}, {"regions": {"r": "red"}}, {"frame_sha256": 1}],
)
def test_a_grab_that_does_not_fit_is_lost(tmp_path: Path, changed: dict[str, Any]) -> None:
    path = jsonl(tmp_path / "d", CONFIRMED, {**grab(1), **changed})
    assert read("display", path, DISPLAY)[1].lost == 1


def test_a_display_header_needs_its_period(tmp_path: Path) -> None:
    path = jsonl(tmp_path / "d", header(regions_confirmed=True), grab(1))
    assert read("display", path, DISPLAY)[1].refused == "header has no period_ns"


# All of them


NOISE = st.lists(
    st.one_of(
        st.text(max_size=60).map(lambda s: s.encode("utf-8", "surrogatepass")),
        st.binary(max_size=40),
        st.dictionaries(
            st.sampled_from(["t", "line", "t0", "t1", "regions", "frame_sha256", "partial"]),
            st.one_of(st.none(), st.integers(), st.text(max_size=4), st.booleans()),
        ).map(lambda d: json.dumps(d).encode()),
    ),
    max_size=8,
)


@given(NOISE)
def test_any_lines_never_raise(noise: list[bytes]) -> None:
    for probe, first in ((STATE, GOOD), (LINES, json.dumps(header())), (DISPLAY, "")):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "f"
            start = first or json.dumps(CONFIRMED)
            path.write_bytes(start.encode() + b"\n" + b"\n".join(noise))
            events, adapter = read(probe["source"], path, probe)
            assert adapter.lost >= 0
            assert all(isinstance(e.t, int) for e in events)


@pytest.mark.parametrize("probe", [LINES, DISPLAY])
def test_a_header_with_another_clock_is_refused(tmp_path: Path, probe: dict[str, Any]) -> None:
    path = jsonl(tmp_path / "f", {**CONFIRMED, "clock_source": "CLOCK_MONOTONIC"}, grab(0))
    why = f"clock source CLOCK_MONOTONIC ≠ declared {RAW}"
    assert read(probe["source"], path, probe)[1].refused == why
    assert arm_check(probe, path) == "not_armed"
    assert ARM_REASONS[probe["source"]](path, probe) == why


def test_arming_a_quiet_log_and_a_growing_file(tmp_path: Path) -> None:
    path = jsonl(tmp_path / "f", CONFIRMED)
    assert arm_check(LINES, path) == "armed"  # a log may be quiet
    assert arm_headed(path, DISPLAY, True, 0.1) == ("not_armed", "f: no growth within 0.1 s")

    def grow() -> None:
        for n in range(20):
            time.sleep(0.05)
            with path.open("a") as handle:
                handle.write(json.dumps(grab(n)) + "\n")

    writer = threading.Thread(target=grow)
    writer.start()
    assert arm_check(DISPLAY, path) == "armed"
    writer.join()
    absent = arm_headed(tmp_path / "absent", LINES, False, 0.1)
    assert absent == ("not_armed", "absent: no header line within 0.1 s")
    path.write_text('{"clock_source": "CLOCK_MON')  # still being written
    assert arm_headed(path, LINES, False, 0)[0] == "not_armed"
