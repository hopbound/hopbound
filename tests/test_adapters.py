# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Adapters: recorded-file fixture tests and malformed-line fuzzing (never raises, counts lost)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st
from instrument_support import DATA

from hopbound.instrument.adapters import EdgesAdapter, JsonlAdapter, arm_edges, arm_jsonl
from hopbound.instrument.events import Event

STUB_CHAIN: dict[str, Any] = {
    "boundaries": [
        {"id": "b-emit", "probe": "p-source"},
        {"id": "b-stage-in", "probe": "p-stage"},
        {"id": "b-stage-out", "probe": "p-stage"},
        {"id": "b-sink", "probe": "p-sink"},
    ]
}
GT_CHAIN: dict[str, Any] = {
    "boundaries": [{"id": "b-in", "probe": "p-in"}, {"id": "b-out", "probe": "p-out"}]
}


def test_jsonl_recorded_stub_file() -> None:
    adapter = JsonlAdapter("host-mono")
    events = list(adapter.read(DATA / "jsonl-stub-stage.jsonl", STUB_CHAIN, {"id": "p-stage"}))
    assert events == [
        Event("b-stage-in", 0, 99897124709825, "host-mono", "jsonl-stub-stage.jsonl:1"),
        Event("b-stage-out", 0, 99897125754881, "host-mono", "jsonl-stub-stage.jsonl:2"),
        Event("b-stage-in", 1, 99897134800682, "host-mono", "jsonl-stub-stage.jsonl:3"),
        Event("b-stage-out", 1, 99897135838294, "host-mono", "jsonl-stub-stage.jsonl:4"),
    ]
    assert adapter.lost == 0


def test_jsonl_line_for_a_boundary_of_another_probe_is_lost() -> None:
    adapter = JsonlAdapter("host-mono")
    events = list(adapter.read(DATA / "jsonl-stub-stage.jsonl", STUB_CHAIN, {"id": "p-sink"}))
    assert events == []
    assert adapter.lost == 4


def test_edges_recorded_files_one_boundary_each() -> None:
    inputs = EdgesAdapter("gt")
    outputs = EdgesAdapter("gt")
    got_in = list(inputs.read(DATA / "edges-stub-in.jsonl", GT_CHAIN, {"id": "p-in"}))
    got_out = list(outputs.read(DATA / "edges-stub-out.jsonl", GT_CHAIN, {"id": "p-out"}))
    assert got_in == [
        Event("b-in", 1, 10000, "gt", "edges-stub-in.jsonl:1"),
        Event("b-in", 2, 20000, "gt", "edges-stub-in.jsonl:2"),
        Event("b-in", 3, 30000, "gt", "edges-stub-in.jsonl:3"),
    ]
    assert got_out == [
        Event("b-out", 1, 11700, "gt", "edges-stub-out.jsonl:1"),
        Event("b-out", 2, 21800, "gt", "edges-stub-out.jsonl:2"),
        Event("b-out", 3, 31650, "gt", "edges-stub-out.jsonl:3"),
    ]
    assert inputs.lost == outputs.lost == 0


def test_edges_probe_serving_two_boundaries_yields_nothing(tmp_path: Path) -> None:
    chain = {"boundaries": [{"id": "b-in", "probe": "p"}, {"id": "b-out", "probe": "p"}]}
    adapter = EdgesAdapter("gt")
    assert list(adapter.read(DATA / "edges-stub-in.jsonl", chain, {"id": "p"})) == []
    assert adapter.lost == 3


def test_arm_checks(tmp_path: Path) -> None:
    still = tmp_path / "still.jsonl"
    still.write_text('{"b": "x"}\n', encoding="utf-8")
    assert arm_jsonl(still, bound_s=0.1) == "not_armed"
    assert arm_jsonl(tmp_path / "absent.jsonl", bound_s=0.1) == "not_armed"
    assert arm_edges(DATA / "edges-stub-in.jsonl") == "armed"
    bad = tmp_path / "bad.jsonl"
    bad.write_text('{"edge": 1, "t"\n', encoding="utf-8")
    assert arm_edges(bad) == "not_armed"
    assert arm_edges(tmp_path / "absent.jsonl") == "not_armed"


JSON_VALUES = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=8),
    lambda inner: (
        st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner, max_size=4)
    ),
    max_leaves=8,
)
WRONG_TYPES = (
    st.floats(allow_nan=False)
    | st.booleans()
    | st.none()
    | st.text(max_size=6)
    | st.lists(st.integers(), max_size=2)
    | st.dictionaries(st.text(max_size=3), st.integers(), max_size=2)
)
VALID_JSONL = st.fixed_dictionaries(
    {
        "b": st.sampled_from(["b-stage-in", "b-stage-out"]),
        "id": st.integers(),
        "t": st.integers(),
        "clock": st.just("host-mono"),
    }
)
VALID_EDGES = st.fixed_dictionaries(
    {"edge": st.integers(), "t": st.integers(), "clock": st.just("gt")}
)


@st.composite
def one_field_broken(draw: st.DrawFn, valid: st.SearchStrategy[dict[str, Any]]) -> dict[str, Any]:
    """A valid line with exactly one defect: a field of the wrong type, missing, or extra."""
    value = dict(draw(valid))
    key = draw(st.sampled_from(sorted(value)))
    how = draw(st.sampled_from(["retype", "drop", "extra"]))
    if how == "retype":
        value[key] = draw(WRONG_TYPES.filter(lambda v: type(v) is not type(value[key])))
    elif how == "drop":
        del value[key]
    else:
        value[draw(st.text(min_size=1, max_size=4).filter(lambda k: k not in value))] = 0
    return value


FREE_JSONL = st.fixed_dictionaries(
    {
        "b": st.sampled_from(["b-stage-in", "b-stage-out", "b-sink", ""]) | JSON_VALUES,
        "id": st.integers() | JSON_VALUES,
        "t": st.integers() | JSON_VALUES,
        "clock": st.sampled_from(["host-mono", "gt"]) | JSON_VALUES,
    },
    optional={"extra": JSON_VALUES},
)
FREE_EDGES = st.fixed_dictionaries(
    {
        "edge": st.integers() | JSON_VALUES,
        "t": st.integers() | JSON_VALUES,
        "clock": st.sampled_from(["gt", "host-mono"]) | JSON_VALUES,
    },
    optional={"extra": JSON_VALUES},
)
NEAR_JSONL = VALID_JSONL | one_field_broken(VALID_JSONL) | FREE_JSONL
NEAR_EDGES = VALID_EDGES | one_field_broken(VALID_EDGES) | FREE_EDGES
RAW_LINES = st.one_of(
    st.binary(max_size=40),
    st.text(max_size=40).map(lambda t: t.encode("utf-8", "surrogatepass")),
)


def _write(path: Path, lines: list[bytes]) -> Path:
    path.write_bytes(b"".join(line.replace(b"\n", b" ") + b"\n" for line in lines))
    return path


def _valid_jsonl(value: dict[str, Any]) -> bool:
    return (
        set(value) == {"b", "id", "t", "clock"}
        and value["b"] in ("b-stage-in", "b-stage-out")
        and type(value["id"]) is int
        and type(value["t"]) is int
        and value["clock"] == "host-mono"
    )


def _valid_edges(value: dict[str, Any]) -> bool:
    return (
        set(value) == {"edge", "t", "clock"}
        and type(value["edge"]) is int
        and type(value["t"]) is int
        and value["clock"] == "gt"
    )


@settings(max_examples=300, deadline=None)
@given(st.lists(NEAR_JSONL, max_size=12), st.lists(RAW_LINES, max_size=6))
def test_jsonl_fuzz_counts_every_bad_line(
    tmp_path_factory: Any, objects: list[dict[str, Any]], junk: list[bytes]
) -> None:
    lines = [json.dumps(o).encode() for o in objects] + junk
    path = _write(tmp_path_factory.mktemp("fz") / "f.jsonl", lines)
    adapter = JsonlAdapter("host-mono")
    events = list(adapter.read(path, STUB_CHAIN, {"id": "p-stage"}))
    non_blank = sum(1 for line in lines if line.replace(b"\n", b" ").strip())
    assert len(events) + adapter.lost == non_blank
    assert len(events) == sum(1 for o in objects if _valid_jsonl(o))


@settings(max_examples=300, deadline=None)
@given(st.lists(NEAR_EDGES, max_size=12), st.lists(RAW_LINES, max_size=6))
def test_edges_fuzz_counts_every_bad_line(
    tmp_path_factory: Any, objects: list[dict[str, Any]], junk: list[bytes]
) -> None:
    lines = [json.dumps(o).encode() for o in objects] + junk
    path = _write(tmp_path_factory.mktemp("fz") / "f.jsonl", lines)
    adapter = EdgesAdapter("gt")
    events = list(adapter.read(path, GT_CHAIN, {"id": "p-in"}))
    non_blank = sum(1 for line in lines if line.replace(b"\n", b" ").strip())
    assert len(events) + adapter.lost == non_blank
    assert len(events) == sum(1 for o in objects if _valid_edges(o))
