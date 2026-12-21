# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Known answers on a recorded run of the split deployment (one container per node).

``data/arm-stop-split.jsonl`` is one run as ``stop`` converted it: camera 100 ms, stop decision
100 ms, a few seconds; only the header's reference to the raw trace, which is not kept here, is
removed. The answers come from the target's source and configuration, or from counting
the raw publish events, never from Hopbound's own output. The run is virtual: nothing here is a
result."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from hopbound.instrument.adapters import Event, Ros2ChainAdapter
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
    times = [h["delta_ns"] for r in ledger.rows for h in r["hops"] if (h["from"], h["to"]) == hop]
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
    frames = {
        (e["vpid"], e["f"]["rmw_publisher_handle"])
        for e in raw
        if e["name"] == "ros2:rcl_publisher_init" and e["f"]["topic_name"] == "/frames"
    }
    published = sum(
        e["name"] == "ros2:rmw_publish" and (e["vpid"], e["f"]["rmw_publisher_handle"]) in frames
        for e in raw
    )
    status = Counter(r["status"] for r in ledger.rows)
    assert set(status) == {"complete"}
    assert published == ledger.warmup_excluded + status["complete"]
    assert ledger.warmup_excluded <= 5
