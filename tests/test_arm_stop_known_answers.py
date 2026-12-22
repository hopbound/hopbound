# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Known answers on a recorded run of the split deployment (one container per node).

``data/arm-stop-split.jsonl`` is one run as ``stop`` converted it: camera 100 ms, stop decision
100 ms, a few seconds; only the header's reference to the raw trace, which is not kept here, is
removed. The answers come from the target's source and configuration, or from counting
the raw publish events, never from Hopbound's own output. The run is virtual: nothing here is a
result.

The last part proves that these checks can fail: two wrong adapters, planted here only, each with
the one mistake that matters most, are caught."""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from hopbound.instrument import adapters
from hopbound.instrument.adapters import Ros2ChainAdapter
from hopbound.instrument.events import Event
from hopbound.instrument.files import load
from hopbound.instrument.ledger import Ledger, build

ROOT = Path(__file__).resolve().parent.parent
PROFILE = ROOT / "profiles" / "arm-stop-pipeline"
RUN = ROOT / "tests" / "data" / "arm-stop-split.jsonl"
CAMERA_NS = 100_000_000
# work_us of each node as coded in the target (camera.cpp, detector.cpp, decision.cpp)
FLOORS_NS = {
    ("camera-start", "camera-pub"): 500_000,
    ("detector-start", "detector-pub"): 2_000_000,
    ("stop_decision-tick", "stop_decision-pub"): 1_000_000,
}


@pytest.fixture(scope="module")
def raw() -> list[dict[str, Any]]:
    return [json.loads(x) for x in RUN.read_text(encoding="utf-8").splitlines()][1:]


@pytest.fixture(scope="module")
def chain_events() -> tuple[list[Event], Ros2ChainAdapter]:
    chain = load(PROFILE / "chain.yaml", expect="chain").data
    (probe,) = load(PROFILE / "probes.yaml", expect="probes").data["probes"]
    adapter = Ros2ChainAdapter("host-mono")
    return list(adapter.read(RUN, chain, probe)), adapter


@pytest.fixture(scope="module")
def ledger(chain_events: tuple[list[Event], Ros2ChainAdapter]) -> Ledger:
    chain = load(PROFILE / "chain.yaml", expect="chain").data
    return build(chain_events[0], chain, {}, "host-mono")


def hop_times(ledger: Ledger, hop: tuple[str, str]) -> list[int]:
    return [h["delta_ns"] for r in ledger.rows for h in r["hops"] if (h["from"], h["to"]) == hop]


def frame_publishes(raw: list[dict[str, Any]]) -> list[int]:
    """Where in the run the camera publishes a frame."""
    frames = {
        (e["vpid"], e["f"]["rmw_publisher_handle"])
        for e in raw
        if e["name"] == "ros2:rcl_publisher_init" and e["f"]["topic_name"] == "/frames"
    }
    return [
        k
        for k, e in enumerate(raw)
        if e["name"] == "ros2:rmw_publish" and (e["vpid"], e["f"]["rmw_publisher_handle"]) in frames
    ]


def test_each_node_has_its_own_process_id(raw: list[dict[str, Any]]) -> None:
    """Equal ids in two containers would merge two nodes: the adapter keys handles by them."""
    named = {(e["vpid"], e["f"]["node_name"]) for e in raw if e["name"] == "ros2:rcl_node_init"}
    assert {name for _, name in named} == {"camera", "detector", "stop_decision"}
    assert len({pid for pid, _ in named}) == 3
    assert {e["vpid"] for e in raw} == {pid for pid, _ in named}


def test_nothing_is_lost(chain_events: tuple[list[Event], Ros2ChainAdapter]) -> None:
    assert (chain_events[1].lost, chain_events[1].refused) == (0, None)


@pytest.mark.parametrize("hop", FLOORS_NS, ids=lambda hop: hop[0])
def test_no_compute_hop_is_shorter_than_the_coded_work(
    ledger: Ledger, hop: tuple[str, str]
) -> None:
    times = hop_times(ledger, hop)
    assert len(times) >= 50
    assert min(times) >= FLOORS_NS[hop]


def test_the_camera_keeps_its_configured_period(
    chain_events: tuple[list[Event], Ros2ChainAdapter],
) -> None:
    starts = sorted(e.t for e in chain_events[0] if e.boundary == "camera-start")
    mean = (starts[-1] - starts[0]) / (len(starts) - 1)
    assert abs(mean / CAMERA_NS - 1) <= 0.001


def test_every_published_frame_is_accounted_for(raw: list[dict[str, Any]], ledger: Ledger) -> None:
    """Published frames = those before the first complete item + complete ones + a tail of none:
    the camera is stopped first and its last items pass the chain."""
    published = len(frame_publishes(raw))
    status = Counter(r["status"] for r in ledger.rows)
    assert set(status) == {"complete"}
    assert published == ledger.warmup_excluded + status["complete"]
    assert ledger.warmup_excluded <= 5


# the checks can fail: two planted wrong adapters


class SwappedDetector(Ros2ChainAdapter):
    """Wrong: the detector's start and publish boundaries are swapped."""

    SWAP: Mapping[str, str] = {
        "detector-start": "detector-pub",
        "detector-pub": "detector-start",
    }

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        for event in super().read(raw_path, chain, probe):
            yield replace(event, boundary=self.SWAP.get(event.boundary, event.boundary))


class _LatestEarlier(dict[int, str]):
    """Published items by timestamp; a lookup gives the latest one not after it."""

    def get(self, key: int, default: Any = None) -> Any:
        earlier = [t for t in self if t <= key]
        return self[max(earlier)] if earlier else default


class _NearbyState(adapters._ChainState):
    def __post_init__(self) -> None:
        super().__post_init__()
        self.items = {topic: _LatestEarlier() for topic in self.topics}


class NearbyPublish(Ros2ChainAdapter):
    """Wrong: a take is linked to the latest earlier publish, not to the exact timestamp."""

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(adapters, "_ChainState", _NearbyState)
            events = list(super().read(raw_path, chain, probe))
        yield from events


def measured_with(adapter: Ros2ChainAdapter, run: Path) -> Ledger:
    chain = load(PROFILE / "chain.yaml", expect="chain").data
    (probe,) = load(PROFILE / "probes.yaml", expect="probes").data["probes"]
    return build(list(adapter.read(run, chain, probe)), chain, {}, "host-mono")


def test_the_floors_catch_swapped_boundaries(ledger: Ledger) -> None:
    hop = ("detector-start", "detector-pub")
    wrong = measured_with(SwappedDetector("host-mono"), RUN)
    assert len(hop_times(wrong, hop)) == len(hop_times(ledger, hop))
    assert max(hop_times(wrong, hop)) < FLOORS_NS[hop] <= min(hop_times(ledger, hop))


def test_an_undisturbed_run_does_not_tell_nearby_from_exact(ledger: Ledger) -> None:
    """Why the next test removes a line: here each take follows its own publish."""
    adapter = NearbyPublish("host-mono")
    assert measured_with(adapter, RUN).rows == ledger.rows
    assert adapter.lost == 0


def test_the_lost_count_catches_a_link_to_a_nearby_publish(
    tmp_path: Path, raw: list[dict[str, Any]], ledger: Ledger
) -> None:
    """One publish line of a frame in mid-run is removed. Exact matching loses the detector's take
    of that frame and the decision node's take of the detection made from it: two takes, one item.
    Linking to a nearby publish reports no loss at all."""
    publishes = frame_publishes(raw)
    gone = publishes[len(publishes) // 2]
    lines = RUN.read_text(encoding="utf-8").splitlines()
    del lines[1 + gone]  # the header is the first line
    altered = tmp_path / "altered.jsonl"
    altered.write_text("\n".join(lines) + "\n", encoding="utf-8")

    right = Ros2ChainAdapter("host-mono")
    found = measured_with(right, altered)
    assert (right.lost, dict(right.reasons)) == (2, {"unlinked_take": 2})
    item = str(raw[gone]["f"]["timestamp"])
    assert list(found.rows) == [r for r in ledger.rows if r["item"] != item]
    assert len(found.rows) == len(ledger.rows) - 1

    wrong = NearbyPublish("host-mono")
    measured_with(wrong, altered)
    assert wrong.lost == 0
