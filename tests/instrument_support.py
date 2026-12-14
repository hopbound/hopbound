# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Shared fakes for instrument tests: fixed environment, floor and clock, and a bundle builder."""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.instrument.capture import Observation, Seams, assemble
from hopbound.instrument.decode import read_pairs
from hopbound.instrument.files import load

DATA = Path(__file__).parent / "data"
KNOWN = DATA / "known"
STUB = Path(__file__).parent.parent / "profiles" / "stub"
CREATED = "2026-01-01T00:00:00Z"
FLOOR = {
    "clock": "host-mono",
    "getres_ns": 1,
    "reads": 10000,
    "min_step_ns": 20,
    "median_read_ns": 30,
}
ENV = {
    "governor": {"cpu0": "performance"},
    "cur_freq_khz": {"cpu0": 2000000},
    "smt": "on",
    "kernel": "6.0.0-test",
    "boot_id": "00000000-0000-0000-0000-000000000001",
    "thermal_milli_c": {"thermal_zone0": 40000},
    "loadavg": [0.0, 0.0, 0.0],
}


def env(**changes: Any) -> dict[str, Any]:
    """The fixed environment with some fields replaced."""
    result = copy.deepcopy(ENV)
    result.update(changes)
    return result


def ticking_clock(start: int, step: int) -> Callable[[], int]:
    """A fake reference clock that advances ``step`` ns per read."""
    state = {"t": start - step}

    def read() -> int:
        state["t"] += step
        return state["t"]

    return read


def fake_seams(
    pre: Mapping[str, Any] | None = None,
    post: Mapping[str, Any] | None = None,
    armed: str = "armed",
    clock: Callable[[], int] | None = None,
) -> Seams:
    """Seams that touch nothing on the host."""
    envs = iter([dict(pre or ENV), dict(post or pre or ENV)])
    return Seams(
        floor=lambda _clock: dict(FLOOR),
        environment=lambda: next(envs),
        arm=lambda _probe, _path: armed,
        clock=clock or ticking_clock(1_000_000, 1),
        sleep=lambda _s: None,
    )


@dataclass(frozen=True)
class RecordedStub:
    """The stub's profile with three recorded items (host-mono only) inside a known window."""

    probes: Path = STUB / "probes.yaml"
    chain: Path = STUB / "chain.yaml"
    files: Mapping[str, Path] = field(
        default_factory=lambda: {
            "p-source": DATA / "gt-source.jsonl",
            "p-stage": DATA / "gt-stage.jsonl",
            "p-sink": DATA / "gt-sink.jsonl",
        }
    )


STUB_FILES = RecordedStub()


@dataclass
class BundleSpec:
    """Recorded inputs of a bundle built without a capture."""

    probes_file: Path
    chain_file: Path | None
    window: tuple[int, int]
    files: Mapping[str, Path]
    pairs_probe: tuple[str, Path] | None = None
    env_post: Mapping[str, Any] | None = None
    armed: Mapping[str, str] = field(default_factory=dict)


def build_bundle(out: Path, spec: BundleSpec) -> dict[str, Any]:
    """Assemble a bundle from recorded files with a fixed window and environment."""
    probes = load(spec.probes_file, expect="probes").data
    chain = load(spec.chain_file, expect="chain").data if spec.chain_file else None
    pairs = {spec.pairs_probe[0]: read_pairs(spec.pairs_probe[1])} if spec.pairs_probe else {}
    armed = {p["id"]: "armed" for p in probes["probes"] if p["source"] != "pairs"}
    armed.update(spec.armed)
    obs = Observation(
        spec.window,
        dict(FLOOR),
        env(),
        dict(spec.env_post or env()),
        armed,
        dict(spec.files),
        pairs,
        created=CREATED,
    )
    return assemble(out, probes, chain, obs)
