# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Reading and validating Hopbound files (``schema: hopbound/<kind>/v0``).

Human-written files are YAML, records JSON, events and ledgers JSON Lines whose first line is a
header carrying ``schema``. Every file is validated against ``hopbound/schemas/<kind>.json``.
This module is the only place the YAML and JSON Schema libraries are called.

A chain gets one check more, wherever it enters (its own file, or the copy a bundle carries): its
hops must form paths that branch out only, or the ledger built on it would be wrong. So do probes,
in the same two places: a timing class a probe declares (``args.timing``) must be a known one.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from types import MappingProxyType
from typing import Any

import jsonschema
import referencing
import yaml
from jsonschema.protocols import Validator

KINDS = (
    "probes",
    "chain",
    "fixture",
    "bundle",
    "manifest",
    "port",
    "events",
    "clocks",
    "ledger",
    "record",
    "contract",
    "presence",
    "presence-result",
    "host",
)
# What the time of a probe's events means:
#   event        stamped in place, at the event, on a clock nothing adjusts
#   mapped       stamped in place on an adjustable clock, converted, with an error
#   sampled      the event lies between two samples (t_lo, t_hi]; t is t_hi
#   upper-bound  a read after the event: the event is no later than t
#   order        the sequence only; t is the read time and claims nothing
TIMING_CLASSES = ("event", "mapped", "sampled", "upper-bound", "order")
LINE_KINDS = MappingProxyType({"events": ("header", "event"), "ledger": ("header", "row")})
PREFIX = "hopbound/"
VERSION = "v0"


class HopboundFileError(Exception):
    """A file that cannot be read or does not validate; the message names the file."""


@dataclass(frozen=True)
class Document:
    """A validated file: its kind and content (for JSON Lines: header and lines)."""

    path: Path
    kind: str
    data: dict[str, Any]
    lines: tuple[dict[str, Any], ...] = ()


def _schema_text(kind: str) -> str:
    return resources.files("hopbound.schemas").joinpath(f"{kind}.json").read_text(encoding="utf-8")


def _registry() -> referencing.Registry[Any]:
    resources_ = [
        (
            f"urn:hopbound:{kind}:{VERSION}",
            referencing.Resource.from_contents(json.loads(_schema_text(kind))),
        )
        for kind in KINDS
    ]
    return referencing.Registry().with_resources(resources_)


def _validator(kind: str, part: str | None = None) -> Validator:
    ref = f"urn:hopbound:{kind}:{VERSION}" + (f"#/$defs/{part}" if part else "")
    validator: Validator = jsonschema.Draft202012Validator({"$ref": ref}, registry=_registry())
    return validator


def kind_of(value: object, path: Path) -> str:
    """Return the kind named by a ``schema`` value; refuse an unknown kind or version."""
    if not isinstance(value, str) or not value.startswith(PREFIX):
        raise HopboundFileError(f"{path}: unknown schema value {value!r}")
    kind, _, version = value[len(PREFIX) :].partition("/")
    if kind not in KINDS:
        raise HopboundFileError(f"{path}: unknown schema kind in {value!r}")
    if version != VERSION:
        raise HopboundFileError(
            f"{path}: unsupported schema version in {value!r} (supported: {VERSION})"
        )
    return kind


def check(data: Any, kind: str, path: Path, part: str | None = None, where: str = "") -> None:
    """Validate ``data`` against a kind or one of its ``$defs`` parts; raise on the first error."""
    errors = sorted(
        _validator(kind, part).iter_errors(data),
        key=lambda e: ("/".join(str(p) for p in e.absolute_path), e.message),
    )
    if errors:
        error = errors[0]
        pointer = "/".join(str(p) for p in error.absolute_path) or "(top)"
        raise HopboundFileError(f"{path}{where}: {pointer}: {error.message}")


def timing_problem(probe: Mapping[str, Any]) -> str | None:
    """Why a probe's declared timing class cannot be used, or None (declaring none is allowed)."""
    timing = probe.get("args", {}).get("timing")
    if timing is None or timing in TIMING_CLASSES:
        return None
    return f"timing {timing!r} is not one of {', '.join(TIMING_CLASSES)}"


def check_probes(probes: Mapping[str, Any], where: str) -> None:
    """Refuse a probe that declares an unknown timing class."""
    for probe in probes["probes"]:
        problem = timing_problem(probe)
        if problem is not None:
            raise HopboundFileError(f"{where}: probe {probe['id']}: {problem}")


def hop_id(hop: Mapping[str, Any]) -> str:
    """A hop's id, or ``from-to`` when it has none."""
    return str(hop.get("id", f"{hop['from']}-{hop['to']}"))


def check_chain(chain: Mapping[str, Any], where: str) -> None:
    """Refuse a chain whose items cannot be timed hop by hop: a hop declared twice or with an end
    that is no boundary, two hops with one id, a cycle, a join. Branching out is allowed. (The
    schema refuses a chain without hops.)"""
    boundaries = {b["id"] for b in chain["boundaries"]}
    before: dict[str, list[str]] = {}
    named: dict[str, str] = {}
    for hop in chain["hops"]:
        a, b = hop["from"], hop["to"]
        for end in (a, b):
            if end not in boundaries:
                raise HopboundFileError(f"{where}: hop {a} -> {b}: '{end}' is not a boundary")
        if a in before.setdefault(b, []):
            raise HopboundFileError(f"{where}: hop {a} -> {b} is declared twice")
        before[b].append(a)
        name = hop_id(hop)
        if name in named:
            raise HopboundFileError(
                f"{where}: hops {named[name]} and {a} -> {b} have the same id '{name}'"
            )
        named[name] = f"{a} -> {b}"
    cycle = _cycle(before)
    if cycle:
        raise HopboundFileError(f"{where}: the hops form a cycle: {' -> '.join(cycle)}")
    for boundary, sources in before.items():
        if len(sources) > 1:
            raise HopboundFileError(
                f"{where}: boundary {boundary} has {len(sources)} incoming hops (from "
                f"{', '.join(sources)}); joins are not supported in chain v0"
            )


def _cycle(before: Mapping[str, list[str]]) -> list[str]:
    """One cycle in hop order, closed, or nothing. ``before``: boundary -> where its hops start."""
    left = set(before)
    while True:  # drop every boundary that is not behind a cycle
        done = {b for b in left if not left.intersection(before[b])}
        if not done:
            break
        left -= done
    if not left:
        return []
    walk = [min(left)]
    while walk[-1] not in walk[:-1]:  # backwards; every boundary left has a predecessor left
        walk.append(min(left.intersection(before[walk[-1]])))
    return walk[walk.index(walk[-1]) :][::-1]


def parse_yaml(text: str, path: Path) -> object:
    """Parse YAML with the safe loader only."""
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise HopboundFileError(f"{path}: not valid YAML: {exc}") from exc


def parse_json(text: str, path: Path, where: str = "") -> object:
    """Parse one JSON value."""
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise HopboundFileError(f"{path}{where}: not valid JSON: {exc}") from exc


def _mapping(value: object, path: Path, where: str = "") -> dict[str, Any]:
    if not isinstance(value, dict):
        raise HopboundFileError(f"{path}{where}: expected a mapping")
    return value


def iter_json_lines(path: Path) -> Iterator[tuple[int, str]]:
    """Yield (line number, text) for each non-empty line."""
    with path.open(encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            if line.strip():
                yield number, line


def load(path: Path, expect: str | None = None) -> Document:
    """Read and validate any Hopbound file; ``expect`` refuses a file of another kind."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise HopboundFileError(f"{path}: cannot read: {exc.strerror}") from exc
    if path.suffix == ".jsonl":
        return _load_lines(path, expect)
    data = _mapping(
        parse_yaml(text, path) if path.suffix in (".yaml", ".yml") else parse_json(text, path), path
    )
    kind = kind_of(data.get("schema"), path)
    if expect is not None and kind != expect:
        raise HopboundFileError(
            f"{path}: expected hopbound/{expect}/{VERSION}, found {data.get('schema')!r}"
        )
    if kind in LINE_KINDS:
        raise HopboundFileError(f"{path}: {kind} files are JSON Lines (.jsonl)")
    check(data, kind, path)
    chain = data if kind == "chain" else data.get("chain") if kind == "bundle" else None
    if chain is not None:
        check_chain(chain, f"{path}: chain" if kind == "bundle" else str(path))
    probes = data if kind == "probes" else data["probes"] if kind == "bundle" else None
    if probes is not None:
        check_probes(probes, f"{path}: probes" if kind == "bundle" else str(path))
    return Document(path, kind, data)


def _load_lines(path: Path, expect: str | None) -> Document:
    lines = iter_json_lines(path)
    first = next(lines, None)
    if first is None:
        raise HopboundFileError(f"{path}: empty file (no header line)")
    header = _mapping(parse_json(first[1], path, ":1"), path, ":1")
    kind = kind_of(header.get("schema"), path)
    if kind not in LINE_KINDS:
        raise HopboundFileError(f"{path}: {kind} is not a JSON Lines kind")
    if expect is not None and kind != expect:
        raise HopboundFileError(
            f"{path}: expected hopbound/{expect}/{VERSION}, found {header.get('schema')!r}"
        )
    header_part, line_part = LINE_KINDS[kind]
    check(header, kind, path, header_part, ":1")
    body: list[dict[str, Any]] = []
    for number, text in lines:
        where = f":{number}"
        item = _mapping(parse_json(text, path, where), path, where)
        check(item, kind, path, line_part, where)
        body.append(item)
    return Document(path, kind, header, tuple(body))


def dump_json(data: Mapping[str, Any]) -> str:
    """Canonical JSON: sorted keys, no spaces, UTF-8, one trailing newline (byte-reproducible)."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
