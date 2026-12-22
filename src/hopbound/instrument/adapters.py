# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Format adapters: native raw files to normalised boundary events.

An adapter reads one raw file for one probe and yields ``Event`` objects; a line it cannot parse
or validate is counted in ``lost`` and never raises out of ``read``. Adapters are registered by
the probe ``source`` name. Each also offers ``arm_check``: whether the probe's source is active.
"""

from __future__ import annotations

import json
import re
import struct
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

ARM_BOUND_S = 2.0
ARM_POLL_S = 0.05
ROS2_ARM_BOUND_S = 10.0  # live CTF metadata must be on disk within 10 s of `start`
ROS2_ARM_POLL_S = 0.2
ARMED_AT_READ = "armed_at_read"  # fallback: armed on the trace directory, clock checked at read


@dataclass(frozen=True)
class Event:
    """One boundary crossing (schemas: event model). ``attrs`` is what else the source says of it;
    it takes no part in comparing or hashing events."""

    boundary: str
    item: int | str
    t: int
    clock: str
    src: str
    attrs: Mapping[str, Any] = field(default_factory=dict, compare=False, hash=False)

    def as_json(self) -> dict[str, Any]:
        """The event as an ``events.jsonl`` line."""
        line: dict[str, Any] = {
            "boundary": self.boundary,
            "item": self.item,
            "t": self.t,
            "clock": self.clock,
            "src": self.src,
        }
        if self.attrs:
            line["attrs"] = dict(self.attrs)
        return line


@dataclass(frozen=True)
class Loss:
    """Something an instrument lost, and between which two times of its own clock."""

    reason: str
    count: int
    first: int
    last: int


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class Adapter(Protocol):
    """Reads one raw file of one probe.

    An adapter may also offer: ``refused`` (why its file cannot be used at all), ``unusable`` (why
    it says nothing yet, which is no fault), ``losses`` (the timed part of ``lost``) and
    ``report`` (lines for a reader)."""

    lost: int

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield the probe's events; count malformed lines in ``lost``."""
        ...


def boundaries_of(chain: Mapping[str, Any], probe_id: str) -> dict[str, str]:
    """Chain boundaries served by a probe: id -> declared clock (filled by the caller's domain)."""
    return {b["id"]: probe_id for b in chain.get("boundaries", []) if b["probe"] == probe_id}


def _lines(raw_path: Path) -> Iterator[tuple[int, str]]:
    with raw_path.open("rb") as handle:
        for number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue  # blank (ASCII whitespace only): not a line of data
            try:
                yield number, raw.decode("utf-8")
            except UnicodeDecodeError:
                yield number, "\x00"  # undecodable: parsed as invalid, so counted lost


def _object(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


class JsonlAdapter:
    """The stub's JSON Lines: ``{"b": <boundary>, "id": <int>, "t": <ns>, "clock": <clock>}``.

    A line is lost when it does not parse, misses a field, has a non-integer ``id`` or ``t``, names
    a boundary this probe does not serve, or names another clock than the probe's domain clock.
    """

    def __init__(self, clock: str) -> None:
        self.clock = clock
        self.lost = 0

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield events in file order."""
        served = boundaries_of(chain, str(probe["id"]))
        for number, text in _lines(raw_path):
            data = _object(text)
            if (
                data is None
                or set(data) != {"b", "id", "t", "clock"}
                or not isinstance(data["b"], str)
                or data["b"] not in served
                or not _is_int(data["id"])
                or not _is_int(data["t"])
                or data["clock"] != self.clock
            ):
                self.lost += 1
                continue
            yield Event(data["b"], data["id"], data["t"], self.clock, f"{raw_path.name}:{number}")


class EdgesAdapter:
    """Ground-truth edge file, one per timer input.

    Lines: ``{"edge": <int>, "t": <ns>, "clock": <clock>}``.

    Every line is a crossing, by item ``edge``, of the one chain boundary this probe serves.
    """

    def __init__(self, clock: str) -> None:
        self.clock = clock
        self.lost = 0

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield events in file order; a probe serving other than one boundary yields nothing."""
        served = sorted(boundaries_of(chain, str(probe["id"])))
        for number, text in _lines(raw_path):
            data = _object(text)
            if (
                len(served) != 1
                or data is None
                or set(data) != {"edge", "t", "clock"}
                or not _is_int(data["edge"])
                or not _is_int(data["t"])
                or data["clock"] != self.clock
            ):
                self.lost += 1
                continue
            yield Event(served[0], data["edge"], data["t"], self.clock, f"{raw_path.name}:{number}")


class Ros2ChainAdapter:
    """ros2_tracing events converted by ``ctf2jsonl`` -> the boundaries of a ROS 2 chain.

    The first line is the converter's header; its clock must be ``monotonic`` at 1 GHz, else the
    file is refused: every line is lost and ``refused`` names the reason. Event time is the
    snapshot's ``cycles`` on the probe's domain clock. Stages come from ``args.stages`` (kinds in
    ``STAGE_KINDS``). A publish links to a take by ``rmw_publish.timestamp ==
    rmw_take.source_timestamp``; a take on a chain topic that matches no publish is lost
    (``unlinked_take``), never linked to a nearby publish. The item id is the first stage's
    publish timestamp as a decimal string (a link key, not a sequence). Handles are per process,
    so every handle is keyed by ``vpid``. Publishes and takes on topics outside the chain are
    ignored and counted per topic in ``ignored``.
    """

    def __init__(self, clock: str) -> None:
        self.clock = clock
        self.lost = 0
        self.reasons: Counter[str] = Counter()
        self.ignored: Counter[str] = Counter()
        self.refused: str | None = None

    def _lose(self, reason: str) -> None:
        self.lost += 1
        self.reasons[reason] += 1

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield the chain's boundary events in trace order."""
        lines = list(_lines(raw_path))
        stages, problem = parse_stages(probe.get("args", {}).get("stages"))
        header = _object(lines[0][1]) if lines else None
        if problem is None:
            problem = header_problem(header)
        if problem is not None:
            self.refused = problem
            for _ in lines:
                self._lose("refused")
            return
        state = _ChainState(stages, set(boundaries_of(chain, str(probe["id"]))))
        for number, text in lines[1:]:
            data = _object(text)
            if data is None or not _event_shape(data):
                self._lose("malformed")
                continue
            for boundary, item, t in state.step(data, self):
                yield Event(boundary, item, t, self.clock, f"{raw_path.name}:{number}")


STAGE_KINDS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "timer-source": ("node", "publishes"),
        "subscription-transform": ("node", "takes", "publishes"),
        "sampled-timer": ("node", "caches", "publishes"),
    }
)
CLOCK_NAME = "monotonic"
CLOCK_HZ = 1_000_000_000


def parse_stages(value: object) -> tuple[list[dict[str, str]], str | None]:
    """The probe's stages, or a reason they cannot be used."""
    if not isinstance(value, list) or not value:
        return [], "args.stages is not a non-empty list"
    stages: list[dict[str, str]] = []
    for index, stage in enumerate(value):
        kind = stage.get("kind") if isinstance(stage, dict) else None
        if not isinstance(kind, str) or kind not in STAGE_KINDS:
            return [], f"stage {index}: unknown kind {kind!r}"
        keys = ("kind", *STAGE_KINDS[kind])
        if set(stage) != set(keys) or not all(isinstance(stage[k], str) for k in keys):
            return [], f"stage {index} ({kind}): needs exactly {', '.join(keys)} (strings)"
        stages.append(dict(stage))
    if stages[0]["kind"] != "timer-source":
        return [], "the first stage must be a timer-source"
    if len({s["node"] for s in stages}) != len(stages):
        return [], "two stages name the same node"
    return stages, None


def header_problem(header: Mapping[str, Any] | None) -> str | None:
    """Why a converter header is refused, or None."""
    if header is None or header.get("converter") != "ctf2jsonl":
        return "no ctf2jsonl header on the first line"
    clock = header.get("clock")
    if not isinstance(clock, dict):
        return "header has no clock class"
    if clock.get("name") != CLOCK_NAME or clock.get("frequency") != CLOCK_HZ:
        return (
            f"clock class {clock.get('name')!r} at {clock.get('frequency')!r} Hz; "
            f"needs {CLOCK_NAME!r} at {CLOCK_HZ} Hz"
        )
    return None


def _event_shape(data: Mapping[str, Any]) -> bool:
    return (
        _is_int(data.get("cycles"))
        and isinstance(data.get("name"), str)
        and _is_int(data.get("vpid"))
        and _is_int(data.get("vtid"))
        and isinstance(data.get("f"), dict)
    )


@dataclass
class _Callback:
    start: int
    node: str | None
    topic: str | None  # the subscription's topic; None for a timer
    item: str | None = None  # the item a linked take carries
    consumes: str | None = None  # the item a sampled timer consumes


@dataclass
class _ChainState:
    """Handle tables and per-thread callback state while reading one trace."""

    stages: list[dict[str, str]]
    served: set[str]
    nodes: dict[tuple[int, int], str] = field(default_factory=dict)
    pub_topic: dict[tuple[int, int], str] = field(default_factory=dict)
    sub_topic: dict[tuple[int, int], tuple[str, str | None]] = field(default_factory=dict)
    rcl_sub: dict[tuple[int, int], int] = field(default_factory=dict)
    sub_of_rclcpp: dict[tuple[int, int], int] = field(default_factory=dict)
    sub_callbacks: dict[tuple[int, int], int] = field(default_factory=dict)
    timer_callbacks: dict[tuple[int, int], int] = field(default_factory=dict)
    timer_nodes: dict[tuple[int, int], str] = field(default_factory=dict)
    takes: dict[tuple[int, int], tuple[str, int]] = field(default_factory=dict)
    current: dict[tuple[int, int], _Callback] = field(default_factory=dict)
    items: dict[str, dict[int, str]] = field(default_factory=dict)
    latest: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.by_node = {s["node"]: s for s in self.stages}
        self.topics = {
            s[k] for s in self.stages for k in ("publishes", "takes", "caches") if k in s
        }

    def _emit(self, node: str, suffix: str, item: str, t: int) -> list[tuple[str, str, int]]:
        boundary = f"{node}-{suffix}"
        return [(boundary, item, t)] if boundary in self.served else []

    def step(self, e: Mapping[str, Any], adapter: Ros2ChainAdapter) -> list[tuple[str, str, int]]:
        """Consume one event line; return the boundary crossings it completes."""
        name, f, pid = e["name"], e["f"], e["vpid"]
        thread = (pid, e["vtid"])
        try:
            handler = _HANDLERS.get(name)
            return handler(self, e, f, pid, thread, adapter) if handler else []
        except (KeyError, TypeError):
            adapter._lose("malformed")
            return []

    def node_init(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        self.nodes[(pid, f["node_handle"])] = str(f["node_name"])
        return []

    def publisher_init(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        self.pub_topic[(pid, f["rmw_publisher_handle"])] = str(f["topic_name"])
        return []

    def subscription_init(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        node = self.nodes.get((pid, f["node_handle"]))
        self.sub_topic[(pid, f["rmw_subscription_handle"])] = (str(f["topic_name"]), node)
        self.rcl_sub[(pid, f["subscription_handle"])] = f["rmw_subscription_handle"]
        return []

    def rclcpp_subscription(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        self.sub_of_rclcpp[(pid, f["subscription"])] = f["subscription_handle"]
        return []

    def sub_callback(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        rcl = self.sub_of_rclcpp[(pid, f["subscription"])]
        self.sub_callbacks[(pid, f["callback"])] = self.rcl_sub[(pid, rcl)]
        return []

    def timer_callback(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        self.timer_callbacks[(pid, f["callback"])] = f["timer_handle"]
        return []

    def timer_node(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        node = self.nodes.get((pid, f["node_handle"]))
        if node is not None:
            self.timer_nodes[(pid, f["timer_handle"])] = node
        return []

    def take(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        if not f["taken"]:
            return []
        topic, _ = self.sub_topic.get((pid, f["rmw_subscription_handle"]), ("<unknown>", None))
        if topic not in self.topics:
            a.ignored[topic] += 1
            return []
        self.takes[thread] = (topic, f["source_timestamp"])
        return []

    def callback_start(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        key = (pid, f["callback"])
        take = self.takes.pop(thread, None)
        if key in self.sub_callbacks:
            topic, node = self.sub_topic[(pid, self.sub_callbacks[key])]
            cb = _Callback(e["cycles"], node, topic)
            if take is not None and take[0] == topic and topic in self.topics:
                cb.item = self.items.get(topic, {}).get(take[1])
                if cb.item is None:
                    a._lose("unlinked_take")
        elif key in self.timer_callbacks:
            node = self.timer_nodes.get((pid, self.timer_callbacks[key]))
            cb = _Callback(e["cycles"], node, None)
            stage = self.by_node.get(node or "")
            if stage is not None and stage["kind"] == "sampled-timer":
                cb.consumes = self.latest.get(stage["node"])
        else:
            cb = _Callback(e["cycles"], None, None)
        self.current[thread] = cb
        return []

    def callback_end(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        cb = self.current.pop(thread, None)
        stage = self.by_node.get(cb.node or "") if cb else None
        if cb is None or stage is None or stage["kind"] != "sampled-timer":
            return []
        if cb.topic == stage["caches"] and cb.item is not None:
            self.latest[stage["node"]] = cb.item
            return self._emit(stage["node"], "cached", cb.item, e["cycles"])
        return []

    def publish(self, e: Any, f: Any, pid: int, thread: Any, a: Any) -> list[Any]:
        topic = self.pub_topic.get((pid, f["rmw_publisher_handle"]), "<unknown>")
        if topic not in self.topics:
            a.ignored[topic] += 1
            return []
        cb = self.current.get(thread)
        stage = self.by_node.get(cb.node or "") if cb else None
        if cb is None or stage is None or stage["publishes"] != topic:
            a.ignored[topic] += 1
            return []
        kind, node, t = stage["kind"], stage["node"], e["cycles"]
        if kind == "timer-source" and cb.topic is None:
            item = str(f["timestamp"])
            first = "start"
        elif kind == "subscription-transform" and cb.topic == stage["takes"] and cb.item:
            item, first = cb.item, "start"
        elif kind == "sampled-timer" and cb.topic is None and cb.consumes:
            item, first = cb.consumes, "tick"
        else:
            return []
        self.items.setdefault(topic, {})[f["timestamp"]] = item
        return [*self._emit(node, first, item, cb.start), *self._emit(node, "pub", item, t)]


_HANDLERS: Mapping[str, Any] = MappingProxyType(
    {
        "ros2:rcl_node_init": _ChainState.node_init,
        "ros2:rcl_publisher_init": _ChainState.publisher_init,
        "ros2:rcl_subscription_init": _ChainState.subscription_init,
        "ros2:rclcpp_subscription_init": _ChainState.rclcpp_subscription,
        "ros2:rclcpp_subscription_callback_added": _ChainState.sub_callback,
        "ros2:rclcpp_timer_callback_added": _ChainState.timer_callback,
        "ros2:rclcpp_timer_link_node": _ChainState.timer_node,
        "ros2:rmw_take": _ChainState.take,
        "ros2:callback_start": _ChainState.callback_start,
        "ros2:callback_end": _ChainState.callback_end,
        "ros2:rmw_publish": _ChainState.publish,
    }
)


def make_adapter(source: str, clock: str) -> Adapter:
    """The adapter registered for a probe source."""
    factory = ADAPTERS.get(source)
    if factory is None:
        raise KeyError(f"no adapter for probe source '{source}'")
    return factory(clock)


def arm_jsonl(path: Path, bound_s: float = ARM_BOUND_S) -> str:
    """Armed when the probe's file exists and grows within the bound."""
    deadline = time.monotonic() + bound_s
    start = path.stat().st_size if path.exists() else -1
    while time.monotonic() < deadline:
        time.sleep(ARM_POLL_S)
        if path.exists() and path.stat().st_size > max(start, 0):
            return "armed"
    return "not_armed"


def arm_edges(path: Path, bound_s: float = ARM_BOUND_S) -> str:
    """Armed when the (replayed) file is present, not empty, and every line parses."""
    del bound_s  # replayed, not live: nothing to wait for
    if not path.is_file():
        return "not_armed"
    lines = list(_lines(path))
    return "armed" if lines and all(_object(text) is not None for _, text in lines) else "not_armed"


CTF_MAGIC = 0x75D11D57
CTF_MAGIC_BYTES = 4
CTF_PACKET_HEADER = 37  # magic, uuid, checksum, content and packet size (bits), 5 single bytes
_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_CLOCK = re.compile(r"\bclock\s*\{(.*?)\}\s*;", re.DOTALL)
_CLOCK_NAME = re.compile(r"\bname\s*=\s*\"?([^\";]*)\"?\s*;")
_CLOCK_FREQ = re.compile(r"\bfreq\s*=\s*(\d+)\s*;")


def metadata_text(data: bytes) -> str | None:
    """TSDL text of a CTF metadata file: plain, or packetised (complete packets only)."""
    if data.startswith(b"/* CTF"):
        return data.decode("utf-8", "replace")
    for order in ("<", ">"):
        head = data[:CTF_MAGIC_BYTES]
        if len(head) == CTF_MAGIC_BYTES and struct.unpack(f"{order}I", head)[0] == CTF_MAGIC:
            break
    else:
        return None
    parts: list[str] = []
    offset = 0
    while offset + CTF_PACKET_HEADER <= len(data):
        magic, content_bits, packet_bits = struct.unpack(
            f"{order}I20xII", data[offset : offset + 32]
        )
        content, packet = content_bits // 8, packet_bits // 8
        if (
            magic != CTF_MAGIC
            or content < CTF_PACKET_HEADER
            or packet < content
            or offset + content > len(data)
        ):
            break  # a packet still being written, or not metadata: keep what is complete
        parts.append(data[offset + CTF_PACKET_HEADER : offset + content].decode("utf-8", "replace"))
        offset += packet
    return "".join(parts)


def metadata_clocks(text: str) -> list[tuple[str | None, int | None]]:
    """(name, freq) of every clock block in TSDL text."""
    clocks = []
    for block in _CLOCK.findall(_COMMENT.sub("", text)):
        name, freq = _CLOCK_NAME.search(block), _CLOCK_FREQ.search(block)
        clocks.append(
            (name.group(1).strip() if name else None, int(freq.group(1)) if freq else None)
        )
    return clocks


def ros2_arm_state(trace_dir: Path) -> tuple[str | None, str]:
    """One look at a live trace: (state or None to keep waiting, reason)."""
    clocks = []
    for meta in sorted(trace_dir.rglob("metadata")) if trace_dir.is_dir() else []:
        text = metadata_text(meta.read_bytes())
        clocks += metadata_clocks(text or "")
    if not clocks:
        return None, f"no clock block in CTF metadata under {trace_dir}"
    bad = [c for c in clocks if c != (CLOCK_NAME, CLOCK_HZ)]
    if bad:
        return (
            "not_armed",
            f"clock class {bad[0][0]!r} at {bad[0][1]!r} Hz; needs monotonic at 1 GHz",
        )
    return "armed", f"clock monotonic at 1 GHz in {len(clocks)} metadata clock block(s)"


def ros2_trace_dir(path: Path, probe: Mapping[str, Any]) -> Path:
    """The live CTF directory: ``args.trace``, relative to the probe file's directory."""
    return path.parent / str(probe.get("args", {}).get("trace", ""))


def arm_ros2_chain_explained(
    path: Path,
    probe: Mapping[str, Any],
    bound_s: float = ROS2_ARM_BOUND_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[str, str]:
    """Arm on the live CTF trace.

    A probe finalised at ``stop``: ``armed`` as soon as the trace directory exists, ``not_armed``
    when it does not within the bound. Its metadata is looked at once: a clock block that is there
    and wrong is ``not_armed``; none is the normal case, since a live session's metadata is empty.
    The clock is asserted at read, from the converter's header.

    Any other probe: ``armed`` when every clock block is monotonic at 1 GHz; ``not_armed`` at once
    when one is not; when no clock block is on disk within the bound, the recorded fallback:
    ``armed_at_read`` if the trace directory exists (the header's clock is then asserted by
    ``read``), else ``not_armed``.
    """
    trace = ros2_trace_dir(path, probe)
    deadline = clock() + bound_s
    if probe.get("finalized_by") == "stop":
        while not trace.is_dir():
            if clock() >= deadline:
                return "not_armed", f"trace directory {trace} absent after {bound_s:g} s"
            sleep(ROS2_ARM_POLL_S)
        state, reason = ros2_arm_state(trace)
        return state or "armed", reason
    while True:
        state, reason = ros2_arm_state(trace)
        if state is not None:
            return state, reason
        if clock() >= deadline:
            break
        sleep(ROS2_ARM_POLL_S)
    if trace.is_dir():
        return ARMED_AT_READ, f"{reason} within {bound_s:g} s; clock asserted at read time"
    return "not_armed", f"trace directory {trace} absent after {bound_s:g} s"


def arm_ros2_chain(path: Path, probe: Mapping[str, Any]) -> str:
    """The arm state of a ``ros2-chain`` probe (see ``arm_ros2_chain_explained``)."""
    return arm_ros2_chain_explained(path, probe)[0]


ArmChecker = Callable[[Path, Mapping[str, Any]], str]
ADAPTERS: Mapping[str, type[JsonlAdapter] | type[EdgesAdapter] | type[Ros2ChainAdapter]] = (
    MappingProxyType({"jsonl": JsonlAdapter, "edges": EdgesAdapter, "ros2-chain": Ros2ChainAdapter})
)
ARM_CHECKS: Mapping[str, ArmChecker] = MappingProxyType(
    {
        "jsonl": lambda path, probe: arm_jsonl(path),
        "edges": lambda path, probe: arm_edges(path),
        "ros2-chain": arm_ros2_chain,
    }
)
ARM_REASONS: Mapping[str, Callable[[Path, Mapping[str, Any]], str]] = MappingProxyType(
    {"ros2-chain": lambda path, probe: arm_ros2_chain_explained(path, probe, bound_s=0)[1]}
)
