# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Schemas: each kind accepts its example; wrong version, unknown and missing fields refused."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from hypothesis import given, settings
from hypothesis import strategies as st

from hopbound.cli import main
from hopbound.instrument.files import KINDS, HopboundFileError, load

SHA = "0" * 64
CLOCK: dict[str, Any] = {
    "pair": ["host-mono", "gt"],
    "method": "paired-event",
    "t_other0": 1_000,
    "t_ref0": 1_012,
    "slope": "999997/1000000",
    "drift_ppm": -3.0,
    "error_ns": 40.5,
    "resolution_ns": {"ref": 1, "other": 1},
    "window": {"start_ns": 1, "end_ns": 2},
    "n": 5,
}
PROBES: dict[str, Any] = {
    "schema": "hopbound/probes/v0",
    "target": {"name": "stub", "version": "0"},
    "reference_clock": "host-mono",
    "domains": [{"id": "host", "kind": "host", "clock": "host-mono", "binding": "exec"}],
    "probes": [
        {"id": "p-source", "domain": "host", "source": "jsonl", "args": {"file": "s.jsonl"}}
    ],
}
CHAIN: dict[str, Any] = {
    "schema": "hopbound/chain/v0",
    "path": {"id": "stub"},
    "boundaries": [
        {"id": "b-emit", "probe": "p-source", "observed": True},
        {"id": "b-sink", "probe": "p-sink", "observed": False, "reason": "not written"},
    ],
    "hops": [{"id": "all", "from": "b-emit", "to": "b-sink", "visibility": "boundary"}],
    "correlation": {"strategy": "in-band", "field": "id"},
}
MANIFEST: dict[str, Any] = {"schema": "hopbound/manifest/v0", "chain": "chain.yaml"}
PORT: dict[str, Any] = {
    "schema": "hopbound/port/v0",
    "platform": {"name": "laptop"},
    "deployment": {"models": ["D0"]},
    "coverage": [{"layer": "process", "observed": "boundaries"}],
    "clocks": [{"clock": "host-mono", "mapping": "identity", "error": "0 ns"}],
    "differences": [],
}
VERDICT: dict[str, Any] = {"verdict": "ok", "reasons": []}

# kind -> (valid example, one required field, file suffix)
EXAMPLES: dict[str, tuple[dict[str, Any], str, str]] = {
    "probes": (PROBES, "reference_clock", ".yaml"),
    "chain": (CHAIN, "hops", ".yaml"),
    "fixture": (
        {"schema": "hopbound/fixture/v0", "actions": {"start": {"script": "scripts/start"}}},
        "actions",
        ".yaml",
    ),
    "bundle": (
        {
            "schema": "hopbound/bundle/v0",
            "created": "2026-12-13T00:00:00Z",
            "window": {"start_ns": 1, "end_ns": 2, "duration_s": 1.0, "clock": "host-mono"},
            "probes": PROBES,
            "chain": None,
            "clocks": [CLOCK],
            "environment": {},
            "counts": {
                "p-source": {
                    "events": 1,
                    "lost": 0,
                    "out_of_span": 0,
                    "no_pairs": 0,
                    "silent": False,
                }
            },
            "raw": [{"path": "raw/s.jsonl", "format": "jsonl", "sha256": SHA, "probe": "p-source"}],
            "provenance": {"tags": ["virtual"]},
            "calibration": {
                "floor": {
                    "clock": "host-mono",
                    "getres_ns": 1,
                    "reads": 10000,
                    "min_step_ns": 20,
                    "median_read_ns": 25,
                },
                "mappings": [],
                "no_pairs": [],
                "probes": {
                    "p-source": {
                        "armed": "armed",
                        "events": 1,
                        "lost": 0,
                        "out_of_span": 0,
                        "no_pairs": 0,
                        "silent": False,
                    }
                },
                "environment": {"pre": {}, "post": {}, "changed": [], "informative": []},
                "verdict": "ok",
                "reasons": [],
            },
        },
        "calibration",
        ".json",
    ),
    "manifest": (MANIFEST, "chain", ".yaml"),
    "port": (PORT, "differences", ".yaml"),
    "clocks": (
        {"schema": "hopbound/clocks/v0", "reference": "host-mono", "entries": [CLOCK]},
        "entries",
        ".json",
    ),
    "record": (
        {
            "schema": "hopbound/record/v0",
            "created": "2026-12-13T00:00:00Z",
            "identity": {"manifest_sha256": SHA, "chain_sha256": SHA, "profile_sha256": SHA},
            "manifest": MANIFEST,
            "port": PORT,
            "provenance": {"tags": ["virtual"]},
            "environment": {},
            "deployment": {"models": ["D0"]},
            "run": {"class": "functional"},
            "integration": {"level": "cooperative"},
            "conformance": {"level": "Reported"},
            "captures": [
                {
                    "arm": "R0",
                    "repetition": 1,
                    "bundle": "R0-1/bundle",
                    "bundle_sha256": SHA,
                    "ledger": "R0-1/ledger.jsonl",
                    "ledger_sha256": SHA,
                    "calibration": VERDICT,
                }
            ],
            "presence_checks": [
                {"id": "A6c", "status": "declared_absent", "date": "2026-12-13", "declared_by": "x"}
            ],
            "verification": {"outcome": "no verdict", "reason": "not built"},
        },
        "identity",
        ".json",
    ),
    "contract": (
        {
            "schema": "hopbound/contract/v0",
            "contracts": [
                {
                    "id": "c1",
                    "spans": ["b-emit", "b-sink"],
                    "definition": "reaction_time",
                    "status": "assumed",
                    "source": "test",
                }
            ],
        },
        "contracts",
        ".yaml",
    ),
}
EXAMPLES["presence"] = (
    {
        "schema": "hopbound/presence/v0",
        "checks": [
            {
                "id": "A1",
                "capability": "lifecycle",
                "steps": [{"action": "start"}, {"action": "status"}, {"action": "stop"}],
                "expect": [{"kind": "status_reports", "up": ["one"]}],
                "timeout_s": 60,
            }
        ],
    },
    "checks",
    ".yaml",
)
EXAMPLES["presence-result"] = (
    {
        "schema": "hopbound/presence-result/v0",
        "created": "2026-12-22T00:00:00Z",
        "provenance": {"tags": ["virtual"]},
        "identity": {
            "presence_sha256": SHA,
            "probes_sha256": SHA,
            "chain_sha256": SHA,
            "profile_sha256": SHA,
            "profile_state": "clean",
            "instrument": {"version": "0", "state": "clean"},
        },
        "target": {"name": "fake", "version": "0"},
        "host": {"path": "host.json", "sha256": SHA},
        "port": {"path": "port.yaml", "sha256": SHA},
        "checks": [
            {
                "id": "A1",
                "capability": "lifecycle",
                "status": "pass",
                "date": "2026-12-22",
                "reasons": [],
                "captures": [],
                "items": [],
            }
        ],
    },
    "host",
    ".json",
)
EXAMPLES["host"] = (
    {
        "schema": "hopbound/host/v0",
        "created": "2026-12-22T00:00:00Z",
        "kernel": "6.0.0",
        "boot_id": None,
        "config": {"path": "/boot/config", "readable": False, "options": {}},
        "tracefs": {"path": "/sys/kernel/tracing", "readable": False},
        "binaries": [{"name": "x", "found": False, "reason": "not found"}],
        "load": {"loadavg": [0.0, 0.0, 0.0], "virtual_machines": []},
    },
    "binaries",
    ".json",
)
LINE_EXAMPLES: dict[str, tuple[dict[str, Any], dict[str, Any], str]] = {
    "events": (
        {"schema": "hopbound/events/v0"},
        {"boundary": "b-emit", "item": 1, "t": 5, "clock": "host-mono", "src": "s.jsonl:1"},
        "src",
    ),
    "ledger": (
        {
            "schema": "hopbound/ledger/v0",
            "bundle_sha256": SHA,
            "reference_clock": "host-mono",
            "warmup_excluded": 0,
            "calibration": VERDICT,
        },
        {
            "item": 1,
            "branch": "main",
            "hops": [],
            "sum_ns": 0,
            "end_to_end_ns": 0,
            "residual_ns": 0,
        },
        "branch",
    ),
}


def write(path: Path, data: dict[str, Any]) -> Path:
    text = yaml.safe_dump(data) if path.suffix == ".yaml" else json.dumps(data)
    path.write_text(text, encoding="utf-8")
    return path


def write_lines(path: Path, header: dict[str, Any], *lines: dict[str, Any]) -> Path:
    path.write_text("".join(json.dumps(x) + "\n" for x in (header, *lines)), encoding="utf-8")
    return path


def test_every_kind_has_a_schema_and_an_example() -> None:
    assert set(EXAMPLES) | set(LINE_EXAMPLES) == set(KINDS)
    assert len(KINDS) == 14


@pytest.mark.parametrize("kind", sorted(EXAMPLES))
def test_valid_example_is_accepted(kind: str, tmp_path: Path) -> None:
    example, _, suffix = EXAMPLES[kind]
    document = load(write(tmp_path / f"x{suffix}", example))
    assert document.kind == kind


@pytest.mark.parametrize("kind", sorted(EXAMPLES))
def test_wrong_version_is_refused_with_path_and_value(kind: str, tmp_path: Path) -> None:
    example, _, suffix = EXAMPLES[kind]
    bad = dict(example, schema=f"hopbound/{kind}/v9")
    path = write(tmp_path / f"x{suffix}", bad)
    with pytest.raises(HopboundFileError) as caught:
        load(path)
    assert str(path) in str(caught.value)
    assert f"hopbound/{kind}/v9" in str(caught.value)


@pytest.mark.parametrize("kind", sorted(EXAMPLES))
def test_unknown_field_is_refused(kind: str, tmp_path: Path) -> None:
    example, _, suffix = EXAMPLES[kind]
    path = write(tmp_path / f"x{suffix}", dict(example, surprise=1))
    with pytest.raises(HopboundFileError, match="'surprise' was unexpected"):
        load(path)


@pytest.mark.parametrize("kind", sorted(EXAMPLES))
def test_missing_required_field_is_refused_naming_it(kind: str, tmp_path: Path) -> None:
    example, field, suffix = EXAMPLES[kind]
    bad = {k: v for k, v in example.items() if k != field}
    with pytest.raises(HopboundFileError, match=f"'{field}' is a required property"):
        load(write(tmp_path / f"x{suffix}", bad))


@pytest.mark.parametrize("kind", sorted(LINE_EXAMPLES))
def test_line_kinds_valid_and_refusals(kind: str, tmp_path: Path) -> None:
    header, line, field = LINE_EXAMPLES[kind]
    good = load(write_lines(tmp_path / "ok.jsonl", header, line, line))
    assert (good.kind, len(good.lines)) == (kind, 2)
    with pytest.raises(HopboundFileError, match=f"hopbound/{kind}/v1"):
        load(write_lines(tmp_path / "v.jsonl", dict(header, schema=f"hopbound/{kind}/v1"), line))
    with pytest.raises(HopboundFileError, match=r":3: .*'surprise' was unexpected"):
        load(write_lines(tmp_path / "u.jsonl", header, line, dict(line, surprise=1)))
    missing = {k: v for k, v in line.items() if k != field}
    with pytest.raises(HopboundFileError, match=rf":2: .*'{field}' is a required property"):
        load(write_lines(tmp_path / "m.jsonl", header, missing))


def test_unknown_schema_value_is_refused_with_path_and_value(tmp_path: Path) -> None:
    path = write(tmp_path / "x.yaml", {"schema": "other/thing/v0"})
    with pytest.raises(HopboundFileError) as caught:
        load(path)
    assert str(path) in str(caught.value)
    assert "other/thing/v0" in str(caught.value)
    with pytest.raises(HopboundFileError, match="unknown schema kind"):
        load(write(tmp_path / "y.yaml", {"schema": "hopbound/nothing/v0"}))


def test_expected_kind_is_enforced(tmp_path: Path) -> None:
    with pytest.raises(HopboundFileError, match="expected hopbound/chain/v0"):
        load(write(tmp_path / "x.yaml", PROBES), expect="chain")


def test_unobserved_boundary_needs_a_reason(tmp_path: Path) -> None:
    chain = copy.deepcopy(CHAIN)
    del chain["boundaries"][1]["reason"]
    with pytest.raises(HopboundFileError, match="'reason' is a required property"):
        load(write(tmp_path / "c.yaml", chain))


def test_record_must_carry_virtual(tmp_path: Path) -> None:
    record, _, _ = EXAMPLES["record"]
    with pytest.raises(HopboundFileError, match="provenance/tags"):
        load(write(tmp_path / "r.json", dict(record, provenance={"tags": ["target"]})))
    with pytest.raises(HopboundFileError, match="provenance/tags"):
        load(write(tmp_path / "e.json", dict(record, provenance={"tags": []})))


REACH = {"what": "stimulus", "how": "a tool", "kind": "control"}
INJECTION = {"point": "p", "kind": "k"}


def _fixture(**injection: Any) -> dict[str, Any]:
    return dict(EXAMPLES["fixture"][0], injections=[{**INJECTION, **injection}])


@pytest.mark.parametrize(
    ("kind", "good", "bad"),
    [
        ("fixture", _fixture(revertible=False), _fixture(revertible="no")),
        ("fixture", _fixture(once_per_run=True), _fixture(once_per_run=1)),
        (
            "fixture",
            {"schema": "hopbound/fixture/v0", "actions": {"pair": {"script": "scripts/pair"}}},
            {"schema": "hopbound/fixture/v0", "actions": {"pears": {"script": "scripts/pair"}}},
        ),
        ("port", dict(PORT, reach=[REACH]), dict(PORT, reach=[dict(REACH, kind="maybe")])),
        (
            "port",
            dict(PORT, reach=[dict(REACH, kind="absent", reason="not built")]),
            dict(PORT, reach=[dict(REACH, kind="absent")]),
        ),
        (
            "host",
            EXAMPLES["host"][0],
            dict(EXAMPLES["host"][0], binaries=[{"name": "x", "found": True}]),
        ),
        (
            "presence-result",
            EXAMPLES["presence-result"][0],
            dict(EXAMPLES["presence-result"][0], provenance={"tags": ["probe"]}),
        ),
    ],
)
def test_each_new_field_has_an_accept_and_a_refuse(
    kind: str, good: dict[str, Any], bad: dict[str, Any], tmp_path: Path
) -> None:
    assert load(write(tmp_path / "good.json", good)).kind == kind
    with pytest.raises(HopboundFileError, match=r"bad\.json"):
        load(write(tmp_path / "bad.json", bad))


def _expecting(item: dict[str, Any]) -> dict[str, Any]:
    data = copy.deepcopy(EXAMPLES["presence"][0])
    data["checks"][0]["expect"] = [item]
    return data


AFTER = {"step": "start"}
QUIET = {
    "kind": "no_match",
    "probe": "p",
    "pattern": "x",
    "alive": {"pattern": "y", "every_s": 1},
}
EXPECTS: list[tuple[dict[str, Any], str]] = [
    ({"kind": "status_reports", "up": ["x"]}, "up"),
    ({"kind": "steps_seen", "probe": "p", "boundary": "b"}, "boundary"),
    (
        {"kind": "match_within", "probe": "p", "pattern": "x", "after": AFTER, "within_s": 1},
        "pattern",
    ),
    (
        {
            "kind": "display_shows",
            "probe": "p",
            "region": "r",
            "state": "on",
            "after": {"step": "start", "signal": "s", "value": 1},
            "within_s": 1,
        },
        "region",
    ),
    (QUIET, "pattern"),
    (QUIET, "alive"),
]


@pytest.mark.parametrize(("item", "field"), EXPECTS)
def test_each_expect_kind_is_accepted_and_refused_without_a_field(
    item: dict[str, Any], field: str, tmp_path: Path
) -> None:
    load(write(tmp_path / "good.yaml", _expecting(item)))
    without = {k: v for k, v in item.items() if k != field}
    with pytest.raises(HopboundFileError, match="expect"):
        load(write(tmp_path / "bad.yaml", _expecting(without)))


@pytest.mark.parametrize("timing", ["event", "mapped", "sampled", "upper-bound", "order", None])
def test_a_known_timing_class_is_accepted(timing: str | None, tmp_path: Path) -> None:
    probes = copy.deepcopy(PROBES)
    if timing is not None:
        probes["probes"][0]["args"]["timing"] = timing
    path = write(tmp_path / "p.yaml", probes)
    assert main(["validate", str(path)]) == 0


@pytest.mark.parametrize("timing", ["exact", "", 1, ["event"]])
def test_an_unknown_timing_class_is_refused_naming_the_probe(
    timing: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    probes = copy.deepcopy(PROBES)
    probes["probes"][0]["args"]["timing"] = timing
    assert main(["validate", str(write(tmp_path / "p.yaml", probes))]) == 1
    assert "probe p-source: timing" in capsys.readouterr().err
    bundle = dict(EXAMPLES["bundle"][0], probes=probes)
    with pytest.raises(HopboundFileError, match="probes: probe p-source: timing"):
        load(write(tmp_path / "b.json", bundle))


def test_cli_validate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    good = write(tmp_path / "p.yaml", PROBES)
    assert main(["validate", str(good)]) == 0
    assert "valid hopbound/probes/v0" in capsys.readouterr().out
    bad = write(tmp_path / "b.yaml", dict(PROBES, surprise=1))
    assert main(["validate", str(bad)]) == 1
    assert str(bad) in capsys.readouterr().err
    assert main(["validate", str(tmp_path / "absent.yaml")]) == 1
    assert "cannot read" in capsys.readouterr().err


@settings(max_examples=300, deadline=None)
@given(text=st.text(max_size=400), suffix=st.sampled_from([".yaml", ".json", ".jsonl"]))
def test_loader_never_raises_anything_but_file_error(
    text: str, suffix: str, tmp_path_factory: Any
) -> None:
    path = tmp_path_factory.mktemp("fuzz") / f"f{suffix}"
    path.write_text(text, encoding="utf-8")
    try:
        load(path)
    except HopboundFileError:
        return
