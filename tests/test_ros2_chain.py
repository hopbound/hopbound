# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The ``ros2-chain`` adapter, its arm check and the ``ctf2jsonl`` converter (with fakes).

Fixture traces are JSON Lines written here, in the converter's format: three processes (camera,
detector, stop decision), whose handle and callback values repeat across processes on purpose,
so every lookup must be keyed by ``vpid``.
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hopbound.instrument import ctf2jsonl
from hopbound.instrument.adapters import (
    ARMED_AT_READ,
    CTF_MAGIC,
    Ros2ChainAdapter,
    arm_ros2_chain,
    arm_ros2_chain_explained,
    metadata_clocks,
    metadata_text,
    parse_stages,
)
from hopbound.instrument.events import Event

CAMERA, DETECTOR, DECISION = 10, 11, 12
STAGES: list[dict[str, str]] = [
    {"kind": "timer-source", "node": "camera", "publishes": "/frames"},
    {
        "kind": "subscription-transform",
        "node": "detector",
        "takes": "/frames",
        "publishes": "/detections",
    },
    {
        "kind": "sampled-timer",
        "node": "stop_decision",
        "caches": "/detections",
        "publishes": "/cmd",
    },
]
BOUNDARIES = [
    "camera-start",
    "camera-pub",
    "detector-start",
    "detector-pub",
    "stop_decision-cached",
    "stop_decision-tick",
    "stop_decision-pub",
]
PROBE: dict[str, Any] = {
    "id": "p-ros2",
    "source": "ros2-chain",
    "args": {"file": "ros2.jsonl", "trace": "ctf/s", "stages": STAGES},
}
CHAIN: dict[str, Any] = {"boundaries": [{"id": b, "probe": "p-ros2"} for b in BOUNDARIES]}
MONOTONIC = {
    "name": "monotonic",
    "frequency": 1_000_000_000,
    "offset_seconds": 1_700_000_000,
    "offset_cycles": 5,
    "origin_is_unix_epoch": True,
}


def header(**clock: Any) -> dict[str, Any]:
    return {
        "converter": "ctf2jsonl",
        "clock": {**MONOTONIC, **clock},
        "ctf": {"path": "ctf/s", "sha256": "0" * 64},
    }


def ev(t: int, name: str, vpid: int, **f: Any) -> dict[str, Any]:
    return {
        "cycles": t,
        "name": f"ros2:{name}",
        "vpid": vpid,
        "vtid": vpid,
        "procname": "p",
        "f": f,
    }


def init_lines() -> list[dict[str, Any]]:
    """Node, publisher, subscription and timer set-up of the three processes."""
    lines = []
    for vpid, node, pub in ((CAMERA, "camera", "/frames"), (DETECTOR, "detector", "/detections")):
        lines += [
            ev(1, "rcl_node_init", vpid, node_handle=1, node_name=node, namespace="/"),
            ev(
                2,
                "rcl_publisher_init",
                vpid,
                rmw_publisher_handle=100,
                node_handle=1,
                topic_name=pub,
            ),
            ev(
                3,
                "rcl_publisher_init",
                vpid,
                rmw_publisher_handle=101,
                node_handle=1,
                topic_name="/rosout",
            ),
        ]
    lines += [
        ev(1, "rcl_node_init", DECISION, node_handle=1, node_name="stop_decision", namespace="/"),
        ev(
            2,
            "rcl_publisher_init",
            DECISION,
            rmw_publisher_handle=100,
            node_handle=1,
            topic_name="/cmd",
        ),
    ]
    for vpid, topic in ((DETECTOR, "/frames"), (DECISION, "/detections")):
        lines += [
            ev(
                4,
                "rcl_subscription_init",
                vpid,
                subscription_handle=7,
                rmw_subscription_handle=200,
                node_handle=1,
                topic_name=topic,
            ),
            ev(5, "rclcpp_subscription_init", vpid, subscription_handle=7, subscription=70),
            ev(6, "rclcpp_subscription_callback_added", vpid, subscription=70, callback=60),
        ]
    for vpid in (CAMERA, DECISION):
        lines += [
            ev(7, "rclcpp_timer_callback_added", vpid, timer_handle=5, callback=50),
            ev(8, "rclcpp_timer_link_node", vpid, timer_handle=5, node_handle=1),
        ]
    return lines


def camera(t: int, stamp: int) -> list[dict[str, Any]]:
    return [
        ev(t, "callback_start", CAMERA, callback=50, is_intra_process=0),
        ev(t + 5, "rmw_publish", CAMERA, rmw_publisher_handle=100, timestamp=stamp),
        ev(t + 6, "callback_end", CAMERA, callback=50),
    ]


def detector(t: int, source: int, stamp: int) -> list[dict[str, Any]]:
    return [
        ev(t, "rmw_take", DETECTOR, rmw_subscription_handle=200, source_timestamp=source, taken=1),
        ev(t + 1, "callback_start", DETECTOR, callback=60, is_intra_process=0),
        ev(t + 10, "rmw_publish", DETECTOR, rmw_publisher_handle=100, timestamp=stamp),
        ev(t + 11, "callback_end", DETECTOR, callback=60),
    ]


def cache(t: int, source: int) -> list[dict[str, Any]]:
    return [
        ev(t, "rmw_take", DECISION, rmw_subscription_handle=200, source_timestamp=source, taken=1),
        ev(t + 1, "callback_start", DECISION, callback=60, is_intra_process=0),
        ev(t + 2, "callback_end", DECISION, callback=60),
    ]


def tick(t: int, stamp: int | None) -> list[dict[str, Any]]:
    """A decision timer tick; it publishes only when ``stamp`` is given (something cached)."""
    body = [ev(t + 5, "rmw_publish", DECISION, rmw_publisher_handle=100, timestamp=stamp)]
    return [
        ev(t, "callback_start", DECISION, callback=50, is_intra_process=0),
        *(body if stamp is not None else []),
        ev(t + 6, "callback_end", DECISION, callback=50),
    ]


def item(k: int, base: int = 1_000_000) -> list[dict[str, Any]]:
    """One complete propagation of item k: S = 9000+k, F = 8000+k, C = 7000+k."""
    t = base + 100_000 * k
    return [
        *camera(t, 9000 + k),
        *detector(t + 100, 9000 + k, 8000 + k),
        *cache(t + 200, 8000 + k),
        *tick(t + 300, 7000 + k),
    ]


def write(path: Path, lines: list[dict[str, Any]], head: dict[str, Any] | None = None) -> Path:
    text = json.dumps(head or header()) + "\n" + "".join(json.dumps(x) + "\n" for x in lines)
    path.write_text(text, encoding="utf-8")
    return path


def read(path: Path, probe: dict[str, Any] | None = None) -> tuple[list[Event], Ros2ChainAdapter]:
    adapter = Ros2ChainAdapter("host-mono")
    return list(adapter.read(path, CHAIN, probe or PROBE)), adapter


# adapter: every stage kind, linking, no fallback, refusals


def test_every_stage_kind_gives_its_boundaries(tmp_path: Path) -> None:
    events, adapter = read(write(tmp_path / "t.jsonl", [*init_lines(), *item(0)]))
    t = 1_000_000
    assert [(e.boundary, e.item, e.t) for e in events] == [
        ("camera-start", "9000", t),
        ("camera-pub", "9000", t + 5),
        ("detector-start", "9000", t + 101),
        ("detector-pub", "9000", t + 110),
        ("stop_decision-cached", "9000", t + 202),
        ("stop_decision-tick", "9000", t + 300),
        ("stop_decision-pub", "9000", t + 305),
    ]
    assert all(e.clock == "host-mono" for e in events)
    assert adapter.lost == 0
    assert adapter.refused is None


def test_item_id_is_the_first_publish_timestamp_as_a_string(tmp_path: Path) -> None:
    events, _ = read(write(tmp_path / "t.jsonl", [*init_lines(), *item(0), *item(1)]))
    assert {e.item for e in events} == {"9000", "9001"}


def test_unlinked_take_is_lost_never_linked_to_a_nearby_publish(tmp_path: Path) -> None:
    lines = [*init_lines(), *camera(1_000_000, 9000), *detector(1_000_100, 1234, 8000)]
    events, adapter = read(write(tmp_path / "t.jsonl", lines))
    assert [e.boundary for e in events] == ["camera-start", "camera-pub"]
    assert adapter.lost == 1
    assert adapter.reasons == {"unlinked_take": 1}


def test_untaken_and_unrelated_topics_are_ignored_and_counted(tmp_path: Path) -> None:
    lines = [
        *init_lines(),
        ev(10, "rmw_publish", CAMERA, rmw_publisher_handle=101, timestamp=1),  # /rosout
        ev(11, "rmw_publish", CAMERA, rmw_publisher_handle=999, timestamp=2),  # unknown handle
        ev(12, "rmw_take", DETECTOR, rmw_subscription_handle=200, source_timestamp=0, taken=0),
        ev(
            13,
            "rcl_subscription_init",
            CAMERA,
            subscription_handle=8,
            rmw_subscription_handle=300,
            node_handle=1,
            topic_name="/parameter_events",
        ),
        ev(14, "rmw_take", CAMERA, rmw_subscription_handle=300, source_timestamp=1, taken=1),
        ev(15, "rmw_publish", CAMERA, rmw_publisher_handle=100, timestamp=3),  # outside a callback
        *item(0),
    ]
    events, adapter = read(write(tmp_path / "t.jsonl", lines))
    assert len(events) == 7
    assert adapter.ignored == {"/rosout": 1, "<unknown>": 1, "/parameter_events": 1, "/frames": 1}
    assert adapter.lost == 0


def test_sampled_stage_overwrite_leaves_the_first_item_without_tick(tmp_path: Path) -> None:
    t = 1_000_000
    lines = [
        *init_lines(),
        *camera(t, 9000),
        *detector(t + 100, 9000, 8000),
        *cache(t + 200, 8000),
        *camera(t + 1000, 9001),
        *detector(t + 1100, 9001, 8001),
        *cache(t + 1200, 8001),  # overwrites item 9000 before any tick
        *tick(t + 1300, 7001),
        *tick(t + 1400, None),  # nothing new: publishes nothing
    ]
    events, adapter = read(write(tmp_path / "t.jsonl", lines))
    by_item: dict[str | int, set[str]] = {}
    for e in events:
        by_item.setdefault(e.item, set()).add(e.boundary)
    assert by_item["9000"] == set(BOUNDARIES) - {"stop_decision-tick", "stop_decision-pub"}
    assert by_item["9001"] == set(BOUNDARIES)
    assert adapter.lost == 0


@pytest.mark.parametrize(
    "clock",
    [{"name": "realtime"}, {"frequency": 1_000_000}, {"name": None}],
    ids=["realtime", "1-MHz", "no-name"],
)
def test_non_monotonic_header_refused_every_line_lost(
    tmp_path: Path, clock: dict[str, Any]
) -> None:
    path = write(tmp_path / "t.jsonl", [*init_lines(), *item(0)], header(**clock))
    events, adapter = read(path)
    assert events == []
    assert adapter.lost == len(path.read_text(encoding="utf-8").splitlines())
    assert adapter.refused is not None
    assert "needs 'monotonic' at 1000000000 Hz" in adapter.refused


def test_file_without_header_refused(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in item(0)), encoding="utf-8")
    events, adapter = read(path)
    assert events == []
    assert adapter.refused == "no ctf2jsonl header on the first line"


@pytest.mark.parametrize(
    ("stages", "reason"),
    [
        (None, "args.stages is not a non-empty list"),
        ([{"kind": "nope", "node": "a", "publishes": "/x"}], "unknown kind 'nope'"),
        ([{"kind": "timer-source", "node": "a"}], "needs exactly kind, node, publishes"),
        (STAGES[1:], "the first stage must be a timer-source"),
        ([STAGES[0], {**STAGES[1], "node": "camera"}], "two stages name the same node"),
    ],
)
def test_unusable_stages_refused(tmp_path: Path, stages: Any, reason: str) -> None:
    assert reason in (parse_stages(stages)[1] or "")
    probe = {**PROBE, "args": {**PROBE["args"], "stages": stages}}
    events, adapter = read(write(tmp_path / "t.jsonl", [*init_lines(), *item(0)]), probe)
    assert events == []
    assert adapter.refused is not None


@settings(max_examples=200, deadline=None)
@given(
    junk=st.lists(
        st.one_of(
            st.text(max_size=40),
            st.dictionaries(
                st.text(max_size=8), st.integers() | st.text(max_size=4), max_size=4
            ).map(json.dumps),
            st.builds(
                lambda name, f: json.dumps(
                    {"cycles": 1, "name": name, "vpid": 1, "vtid": 1, "f": f}
                ),
                st.sampled_from(sorted(ctf2jsonl.FIELDS)),
                st.dictionaries(
                    st.sampled_from(
                        [
                            "callback",
                            "rmw_publisher_handle",
                            "timestamp",
                            "taken",
                            "node_handle",
                            "topic_name",
                            "subscription",
                        ]
                    ),
                    st.integers() | st.text(max_size=3) | st.lists(st.integers(), max_size=2),
                    max_size=4,
                ),
            ),
        ),
        max_size=15,
    )
)
def test_malformed_lines_never_raise_and_are_counted(junk: list[str]) -> None:
    lines = [json.dumps(header())] + [json.dumps(x) for x in init_lines()] + junk
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "fuzz.jsonl"
        path.write_text("\n".join(x.replace("\n", " ") for x in lines) + "\n", encoding="utf-8")
        events, adapter = read(path)
    not_objects = sum(1 for x in junk if x.strip() and not _is_event_object(x))
    assert adapter.lost >= not_objects
    assert all(e.boundary in BOUNDARIES for e in events)


def _is_event_object(text: str) -> bool:
    try:
        data = json.loads(text)
    except ValueError:
        return False
    return isinstance(data, dict) and isinstance(data.get("f"), dict) and "cycles" in data


# arm check: live CTF metadata, the bound and the recorded fallback


def tsdl(name: str = "monotonic", freq: int = 1_000_000_000) -> str:
    return (
        "/* CTF 1.8 */\ntrace { major = 1; minor = 8; };\n"
        f'clock {{\n\tname = "{name}";\n\t/* freq = 5; */\n\tfreq = {freq}; /* Hz */\n'
        "\toffset = 1700000000;\n};\n"
    )


def packets(text: str, order: str = "<", size: int = 64, partial: bool = False) -> bytes:
    """``text`` as packetised CTF metadata: 37-byte headers, sizes in bits."""
    body, out = text.encode(), b""
    chunks = [body[i : i + size] for i in range(0, len(body), size)]
    for chunk in chunks:
        content = 37 + len(chunk)
        packet = content + 3  # padding after the content
        out += struct.pack(
            f"{order}I16sIII5B", CTF_MAGIC, b"u" * 16, 0, content * 8, packet * 8, 0, 0, 0, 1, 8
        )
        out += chunk + b"\0" * 3
    if partial:
        out += struct.pack(f"{order}I", CTF_MAGIC) + b"\0" * 10  # a packet still being written
    return out


@pytest.mark.parametrize("order", ["<", ">"])
def test_metadata_packetised_and_plain(order: str) -> None:
    assert metadata_text(packets(tsdl(), order)) == tsdl()
    assert metadata_text(packets(tsdl(), order, partial=True)) == tsdl()
    whole = packets(tsdl(), order)
    assert metadata_text(whole[:-10]) == tsdl()[: -(len(tsdl()) % 64 or 64)]  # last one cut
    assert metadata_text(tsdl().encode()) == tsdl()
    assert metadata_text(b"\x00\x01\x02\x03 not metadata") is None
    assert metadata_clocks(tsdl()) == [("monotonic", 1_000_000_000)]
    assert metadata_clocks("clock { };") == [(None, None)]


def live(run: Path, metadata: bytes | None) -> Path:
    trace = run / "ctf" / "s" / "ust" / "uid" / "1000" / "64-bit"
    trace.mkdir(parents=True)
    if metadata is not None:
        (trace / "metadata").write_bytes(metadata)
    return run / "ros2.jsonl"


@dataclass
class FakeTime:
    now: float = 0.0
    sleeps: list[float] = field(default_factory=list)

    def clock(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


def test_arm_on_monotonic_metadata(tmp_path: Path) -> None:
    path = live(tmp_path, packets(tsdl()))
    assert arm_ros2_chain(path, PROBE) == "armed"


def test_planted_non_monotonic_metadata_refused_at_arm_time(tmp_path: Path) -> None:
    fake = FakeTime()
    path = live(tmp_path, packets(tsdl(name="realtime")))
    state, reason = arm_ros2_chain_explained(path, PROBE, 10, fake.clock, fake.sleep)
    assert state == "not_armed"
    assert "'realtime'" in reason
    assert fake.sleeps == []  # refused at once, no waiting
    path2 = live(tmp_path / "b", packets(tsdl(freq=1_000_000)))
    assert arm_ros2_chain_explained(path2, PROBE, 10, fake.clock, fake.sleep)[0] == "not_armed"


def test_metadata_absent_within_the_bound_takes_the_recorded_fallback(tmp_path: Path) -> None:
    fake = FakeTime()
    path = live(tmp_path, None)
    state, reason = arm_ros2_chain_explained(path, PROBE, 10, fake.clock, fake.sleep)
    assert state == ARMED_AT_READ
    assert "within 10 s; clock asserted at read time" in reason
    assert fake.now >= 10  # waited the whole bound
    # then the clock is asserted at read time: a non-monotonic header is refused
    write(path, [*init_lines(), *item(0)], header(name="realtime"))
    events, adapter = read(path)
    assert events == []
    assert adapter.refused is not None


FINALIZED = {**PROBE, "finalized_by": "stop"}


@pytest.mark.parametrize("metadata", [None, b"", packets(tsdl())])
def test_finalized_by_stop_arms_on_the_directory_without_waiting(
    tmp_path: Path, metadata: bytes | None
) -> None:
    fake = FakeTime()
    path = live(tmp_path, metadata)
    assert arm_ros2_chain_explained(path, FINALIZED, 10, fake.clock, fake.sleep)[0] == "armed"
    assert fake.sleeps == []


def test_finalized_by_stop_refuses_a_wrong_clock_that_is_there(tmp_path: Path) -> None:
    fake = FakeTime()
    path = live(tmp_path, packets(tsdl(name="realtime")))
    state, reason = arm_ros2_chain_explained(path, FINALIZED, 10, fake.clock, fake.sleep)
    assert (state, "'realtime'" in reason, fake.sleeps) == ("not_armed", True, [])


def test_finalized_by_stop_waits_for_the_directory_within_the_bound(tmp_path: Path) -> None:
    fake, path = FakeTime(), tmp_path / "ros2.jsonl"
    state, reason = arm_ros2_chain_explained(path, FINALIZED, 10, fake.clock, fake.sleep)
    assert (state, "absent after 10 s" in reason) == ("not_armed", True)
    assert 10 <= fake.now < 11

    def appears(s: float) -> None:
        fake.sleep(s)
        if fake.now >= 13:
            live(tmp_path, None)

    assert arm_ros2_chain_explained(path, FINALIZED, 10, fake.clock, appears)[0] == "armed"
    assert 13 <= fake.now < 14


def test_no_trace_directory_is_not_armed(tmp_path: Path) -> None:
    fake = FakeTime()
    state, reason = arm_ros2_chain_explained(
        tmp_path / "ros2.jsonl", PROBE, 1, fake.clock, fake.sleep
    )
    assert state == "not_armed"
    assert "absent" in reason


# converter, with fake bt2 messages


@dataclass
class FakeOffset:
    seconds: int = 1_700_000_000
    cycles: int = 5


@dataclass
class FakeClockClass:
    name: str | None = "monotonic"
    frequency: int = 1_000_000_000
    offset: FakeOffset = field(default_factory=FakeOffset)
    origin_is_unix_epoch: bool = True


@dataclass
class FakeStreamClass:
    default_clock_class: FakeClockClass | None


@dataclass
class FakeStream:
    cls: FakeStreamClass


@dataclass
class FakeEvent:
    name: str
    payload_field: dict[str, Any] | None
    common_context_field: dict[str, Any] | None
    stream: FakeStream


@dataclass
class FakeSnapshot:
    value: int
    ns_from_origin: int = -1  # never written


@dataclass
class FakeMessage:
    event: FakeEvent
    default_clock_snapshot: FakeSnapshot


@dataclass
class FakeBegin:
    stream: FakeStream


STREAM = FakeStream(FakeStreamClass(FakeClockClass()))
CONTEXT = {"vtid": 3, "vpid": 2, "procname": "camera_node"}


def message(name: str, cycles: int, **payload: Any) -> FakeMessage:
    return FakeMessage(FakeEvent(name, payload, CONTEXT, STREAM), FakeSnapshot(cycles))


def convert(messages: list[Any]) -> list[dict[str, Any]]:
    out = io.StringIO()
    ctf2jsonl.convert(
        messages, lambda m: isinstance(m, FakeMessage), {"converter": "ctf2jsonl"}, out
    )
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_converter_header_first_then_listed_events_in_order() -> None:
    lines = convert(
        [
            FakeBegin(STREAM),
            message("ros2:rmw_publish", 10, rmw_publisher_handle=1, timestamp=7, message=99),
            message("ros2:rclcpp_publish", 11, publisher_handle=1),  # not listed: dropped
            message("ros2:callback_end", 12, callback=4),
        ]
    )
    assert lines[0] == {
        "converter": "ctf2jsonl",
        "clock": {
            "name": "monotonic",
            "frequency": 1_000_000_000,
            "offset_seconds": 1_700_000_000,
            "offset_cycles": 5,
            "origin_is_unix_epoch": True,
        },
    }
    assert lines[1:] == [
        {
            "cycles": 10,
            "name": "ros2:rmw_publish",
            "vtid": 3,
            "vpid": 2,
            "procname": "camera_node",
            "f": {"rmw_publisher_handle": 1, "timestamp": 7},
        },
        {
            "cycles": 12,
            "name": "ros2:callback_end",
            "vtid": 3,
            "vpid": 2,
            "procname": "camera_node",
            "f": {"callback": 4},
        },
    ]
    assert all("ns_from_origin" not in json.dumps(x) for x in lines)


def test_converter_clock_from_the_first_event_when_no_stream_message_precedes() -> None:
    lines = convert([message("ros2:callback_end", 1, callback=4)])
    assert lines[0]["clock"]["name"] == "monotonic"
    assert len(lines) == 2


def test_converter_without_any_clock_class_writes_a_null_clock_the_adapter_refuses(
    tmp_path: Path,
) -> None:
    bare = FakeStream(FakeStreamClass(None))
    msg = FakeMessage(FakeEvent("ros2:callback_end", {"callback": 4}, None, bare), FakeSnapshot(1))
    lines = convert([msg])
    assert lines[0]["clock"] is None
    assert lines[1]["vtid"] is None
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    assert read(path)[1].refused == "header has no clock class"


def test_directory_sha256_by_its_definition(tmp_path: Path) -> None:
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "x").write_bytes(b"1")
    (tmp_path / "y").write_bytes(b"22")
    expected = "".join(
        f"{rel}\0{hashlib.sha256(data).hexdigest()}\n"
        for rel, data in sorted([("a/b/x", b"1"), ("y", b"22")])
    )
    assert ctf2jsonl.directory_sha256(tmp_path) == hashlib.sha256(expected.encode()).hexdigest()


def test_converter_main_usage_and_missing_bindings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert ctf2jsonl.main([]) == 2
    assert ctf2jsonl.main([str(tmp_path / "absent"), str(tmp_path / "o.jsonl")]) == 2
    assert "not a directory" in capsys.readouterr().err
    if (
        not ctf2jsonl.bindings_available()
    ):  # the host: no bindings, so the converter says where to run it
        with pytest.raises(RuntimeError, match="inside the target's container"):
            ctf2jsonl.main([str(tmp_path), str(tmp_path / "o.jsonl")])


def test_converter_output_is_what_the_adapter_reads(tmp_path: Path) -> None:
    """Converter lines for one propagation, read back by the adapter."""
    out = io.StringIO()
    raw = [*init_lines(), *item(0)]
    msgs = [
        FakeMessage(
            FakeEvent(
                r["name"], r["f"], {"vtid": r["vtid"], "vpid": r["vpid"], "procname": "p"}, STREAM
            ),
            FakeSnapshot(r["cycles"]),
        )
        for r in raw
    ]
    ctf2jsonl.convert(msgs, lambda m: True, {"converter": "ctf2jsonl"}, out)
    path = tmp_path / "t.jsonl"
    path.write_text(out.getvalue(), encoding="utf-8")
    events, adapter = read(path)
    assert [e.boundary for e in events] == BOUNDARIES
    assert adapter.lost == 0
