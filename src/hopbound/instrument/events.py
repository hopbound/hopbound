# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""What every adapter builds on: the event, loss, the adapter protocol, reading lines, the bit
fields a profile declares and the clocks a collector's header names."""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

MAPPED, SAMPLED, UPPER_BOUND, ORDER = "mapped", "sampled", "upper-bound", "order"
WORD_BITS = 64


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


def is_int(value: object) -> bool:
    """An integer that is not a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)


class Adapter(Protocol):
    """Reads one raw file of one probe.

    An adapter may also offer: ``refused`` (why its file cannot be used at all), ``unusable`` (why
    it says nothing yet, which is no fault), ``losses`` (the timed part of ``lost``), ``regions``
    (what of a display its file can speak of) and ``report`` (lines for a reader)."""

    lost: int

    def read(
        self, raw_path: Path, chain: Mapping[str, Any], probe: Mapping[str, Any]
    ) -> Iterator[Event]:
        """Yield the probe's events; count malformed lines in ``lost``."""
        ...


def boundaries_of(chain: Mapping[str, Any], probe_id: str) -> dict[str, str]:
    """Chain boundaries served by a probe: id -> declared clock (filled by the caller's domain)."""
    return {b["id"]: probe_id for b in chain.get("boundaries", []) if b["probe"] == probe_id}


def lines_of(raw_path: Path) -> Iterator[tuple[int, str]]:
    """The file's lines that are not blank, numbered from 1; undecodable: ``"\\x00"``."""
    with raw_path.open("rb") as handle:
        for number, raw in enumerate(handle, 1):
            if not raw.strip():
                continue  # blank (ASCII whitespace only): not a line of data
            try:
                yield number, raw.decode("utf-8")
            except UnicodeDecodeError:
                yield number, "\x00"  # undecodable: parsed as invalid, so counted lost


def object_of(text: str) -> dict[str, Any] | None:
    """The JSON object a line holds, or None."""
    try:
        value = json.loads(text)
    except (json.JSONDecodeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def timing_of(probe: Mapping[str, Any], default: str) -> str:
    """The timing class the probe declares, else the source's own."""
    return str(probe.get("args", {}).get("timing", default))


# Bit fields: ``{shift, bits, names?}``


def table_problem(table: object, where: str) -> str | None:
    """Why a table of fields cannot be used, or None."""
    if not isinstance(table, dict) or not table:
        return f"{where}: no table of fields"
    for name, one in table.items():
        ok = isinstance(one, dict) and is_int(one.get("shift")) and is_int(one.get("bits"))
        if not ok or one["shift"] < 0 or one["bits"] < 1 or one["shift"] + one["bits"] > WORD_BITS:
            return f"{where}: field {name} needs shift and bits inside {WORD_BITS} bits"
        if not isinstance(one.get("names", {}), dict):
            return f"{where}: names of field {name} is not a table"
    return None


def word_value(word: int, where: Mapping[str, Any]) -> int:
    """A field of a word, as a number."""
    return int((word >> where["shift"]) & ((1 << where["bits"]) - 1))


def field_value(data: bytes, where: Mapping[str, Any]) -> int | str | None:
    """A field of little-endian data; its name when it has ``names``. None: beyond the data, or a
    number without a name."""
    if where["shift"] + where["bits"] > len(data) * 8:
        return None
    value = word_value(int.from_bytes(data, "little"), where)
    if "names" not in where:
        return value
    names = {str(k): str(v) for k, v in where["names"].items()}
    return names.get(str(value))


# The clocks a collector stamps with


def header_of(line: str) -> dict[str, Any]:
    """A collector's first line: a JSON object, or ``# key=value ...``."""
    text = line.strip()
    if text.startswith("#"):
        return dict(p.split("=", 1) for p in text[1:].split() if "=" in p)
    return object_of(text) or {}


def clock_problem(first_line: str, args: Mapping[str, Any]) -> str | None:
    """Why a collector's file is refused: its header must name the clocks the probe declares."""
    header = header_of(first_line)
    if "clock_source" not in args:
        return "args.clock_source is not declared"
    for key, words in (("clock_source", "clock source"), ("anchor_clock", "anchor clock")):
        if key in args and header.get(key) != args[key]:
            return f"{words} {header.get(key)} ≠ declared {args[key]}"
    return None
