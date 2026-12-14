# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Format adapters: native raw files to normalised boundary events.

An adapter reads one raw file for one probe and yields ``Event`` objects; a line it cannot parse
or validate is counted in ``lost`` and never raises out of ``read``. Adapters are registered by
the probe ``source`` name. Each also offers ``arm_check``: whether the probe's source is active.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Protocol

ARM_BOUND_S = 2.0
ARM_POLL_S = 0.05


@dataclass(frozen=True)
class Event:
    """One boundary crossing (schemas: event model)."""

    boundary: str
    item: int | str
    t: int
    clock: str
    src: str

    def as_json(self) -> dict[str, Any]:
        """The event as an ``events.jsonl`` line."""
        return {
            "boundary": self.boundary,
            "item": self.item,
            "t": self.t,
            "clock": self.clock,
            "src": self.src,
        }


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class Adapter(Protocol):
    """Reads one raw file of one probe."""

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


ADAPTERS: Mapping[str, type[JsonlAdapter] | type[EdgesAdapter]] = MappingProxyType(
    {"jsonl": JsonlAdapter, "edges": EdgesAdapter}
)
ARM_CHECKS = MappingProxyType({"jsonl": arm_jsonl, "edges": arm_edges})
