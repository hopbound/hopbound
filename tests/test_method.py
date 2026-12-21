# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Method layer: port declaration, manifest defaults and refusals, identity hashes, run, record."""

from __future__ import annotations

import hashlib
import itertools
import json
import os
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.cli import main
from hopbound.instrument.capture import Seams
from hopbound.instrument.files import HopboundFileError, load
from hopbound.method.plan import PlanError, load_plan, load_port, profile_sha256
from hopbound.method.run import RunOptions, run
from instrument_support import FLOOR, env

STUB = Path(__file__).parent.parent / "profiles" / "stub"
SHEBANG = "#!/usr/bin/env python3\n"
OK = 'print(\'{"status": "ok"}\')\n'
START = (
    "import json, os\n"
    "run = os.environ['HOPBOUND_RUN_DIR']\n"
    "for name, t in (('in.jsonl', 1_000_100), ('out.jsonl', 1_000_400)):\n"
    "    with open(os.path.join(run, name), 'w') as f:\n"
    "        f.write(json.dumps({'edge': 1, 't': t, 'clock': 'host-mono'}) + '\\n')\n"
    "print(json.dumps({'status': 'ok'}))\n"
)
LOAD = (
    "import json, os, sys\n"
    "run = os.environ['HOPBOUND_RUN_DIR']\n"
    "with open(os.path.join(run, 'loads.txt'), 'a') as f:\n"
    "    f.write(' '.join(sys.argv[1:]) + '\\n')\n"
    "print(json.dumps({'status': 'ok'}))\n"
)
DESCRIBE = (
    "import json\n"
    "print(json.dumps({'status': 'ok', 'target': {'name': 'fake', 'version': '0'},"
    " 'integration_level': 'cooperative'}))\n"
)
PROBES = """\
schema: hopbound/probes/v0
target: { name: fake, version: "0" }
reference_clock: host-mono
domains:
  - { id: timer, kind: edge-timer, clock: host-mono, binding: replay }
probes:
  - { id: p-in, domain: timer, source: edges, args: { file: in.jsonl } }
  - { id: p-out, domain: timer, source: edges, args: { file: out.jsonl } }
"""
CHAIN = """\
schema: hopbound/chain/v0
path: { id: fake }
boundaries:
  - { id: b-in, probe: p-in, observed: true }
  - { id: b-out, probe: p-out, observed: true }
hops:
  - { from: b-in, to: b-out, branch: main, visibility: boundary }
correlation: { strategy: in-band, field: edge }
"""
CONTRACTS: dict[str, Any] = {
    "schema": "hopbound/contract/v0",
    "contracts": [
        {
            "id": "fake-budget",
            "spans": ["b-in", "b-out"],
            "definition": "reaction_time",
            "status": "assumed",
            "source": "test",
            "objective": {"statistic": "max", "threshold": {"value": 1000, "unit": "ns"}},
            "conditions": [
                {"id": "idle", "aggressors": []},
                {"id": "busy", "aggressors": [{"id": "cpu", "level": "high"}]},
            ],
        }
    ],
}
PORT: dict[str, Any] = {
    "schema": "hopbound/port/v0",
    "platform": {"name": "fake"},
    "deployment": {"models": ["D0"]},
    "coverage": [{"layer": "process", "observed": "both boundaries"}],
    "clocks": [{"clock": "host-mono", "mapping": "identity", "error": "0 ns"}],
    "differences": [],
}


def fake_profile(root: Path) -> Path:
    profile = root / "profile"
    (profile / "scripts").mkdir(parents=True)
    scripts = {
        "describe": DESCRIBE,
        "start": START,
        "stop": OK,
        "reset": OK,
        "load": LOAD,
        "status": OK,
    }
    for verb, body in scripts.items():
        path = profile / "scripts" / verb
        path.write_text(SHEBANG + body, encoding="utf-8")
        path.chmod(0o755)
    actions = "".join(f"  {verb}: {{ script: scripts/{verb} }}\n" for verb in scripts)
    (profile / "fixture.yaml").write_text(
        "schema: hopbound/fixture/v0\nactions:\n" + actions, encoding="utf-8"
    )
    (profile / "probes.yaml").write_text(PROBES, encoding="utf-8")
    (profile / "chain.yaml").write_text(CHAIN, encoding="utf-8")
    (profile / "port.yaml").write_text(yaml.safe_dump(PORT), encoding="utf-8")
    (profile / "contracts.yaml").write_text(yaml.safe_dump(CONTRACTS), encoding="utf-8")
    return profile


def manifest(root: Path, profile: Path, **changes: Any) -> Path:
    data: dict[str, Any] = {
        "schema": "hopbound/manifest/v0",
        "target": {"profile": str(profile)},
        "chain": str(profile / "chain.yaml"),
        "port": str(profile / "port.yaml"),
        "provenance": ["virtual", "self-test"],
        "capture_s": 0.001,
        "loads": [{"id": "cpu", "levels": ["idle", "high"]}],
        "arms": [{"id": "R0", "load": {"cpu": "idle"}}, {"id": "R1", "load": {"cpu": "high"}}],
        "repetitions": 2,
        "decision": {
            "noise_rule": "range",
            "pass": [{"contract": "fake-budget", "branch": "main"}],
        },
    }
    data.update(changes)
    path = root / "manifest.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    return path


def fake_options() -> RunOptions:
    clock = itertools.cycle([1_000_000, 1_001_000, 1_002_000])  # start, mid-window read, end
    envs = itertools.cycle([env(), env()])
    seams = Seams(
        floor=lambda _c: dict(FLOOR),
        environment=lambda: next(envs),
        clock=lambda: next(clock),
        sleep=lambda _s: None,
    )
    return RunOptions(seams=seams, environment=env, created="2026-01-01T00:00:00Z")


# port declaration: each field removed in turn is refused, naming it


@pytest.mark.parametrize("field", ["platform", "deployment", "coverage", "clocks", "differences"])
def test_port_missing_field_refused_by_name(tmp_path: Path, field: str) -> None:
    port = {k: v for k, v in PORT.items() if k != field}
    path = tmp_path / "port.yaml"
    path.write_text(yaml.safe_dump(port), encoding="utf-8")
    with pytest.raises(PlanError, match=f"port declaration has no '{field}'; run refused"):
        load_port(path)


def test_port_missing_deployment_models_refused(tmp_path: Path) -> None:
    path = tmp_path / "port.yaml"
    path.write_text(yaml.safe_dump({**PORT, "deployment": {"placement": "x"}}), encoding="utf-8")
    with pytest.raises(PlanError, match="no 'deployment.models'"):
        load_port(path)


@pytest.mark.parametrize("field", ["platform", "deployment", "coverage", "clocks", "differences"])
def test_run_refused_before_any_action_when_port_field_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], field: str
) -> None:
    profile = fake_profile(tmp_path)
    (profile / "port.yaml").write_text(
        yaml.safe_dump({k: v for k, v in PORT.items() if k != field}), encoding="utf-8"
    )
    code = main(["run", str(manifest(tmp_path, profile)), "--out", str(tmp_path / "out")])
    assert code == 1
    assert f"port declaration has no '{field}'; run refused" in capsys.readouterr().err
    assert sorted(p.name for p in (tmp_path / "out").iterdir()) == []


# manifest


def test_run_refuses_empty_or_absent_pass(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    empty = manifest(tmp_path, profile, decision={"noise_rule": "range", "pass": []})
    with pytest.raises(PlanError, match="decision.pass is empty or absent"):
        load_plan(empty)
    absent = manifest(tmp_path, profile, decision={"noise_rule": "range"})
    with pytest.raises(PlanError, match="decision.pass is empty or absent"):
        load_plan(absent)


def test_run_refuses_provenance_without_virtual(tmp_path: Path) -> None:
    with pytest.raises(PlanError, match="provenance must contain 'virtual'"):
        load_plan(manifest(tmp_path, fake_profile(tmp_path), provenance=["self-test"]))


def test_run_refuses_undeclared_load_and_unknown_control_base(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    with pytest.raises(PlanError, match="uses undeclared load mem"):
        load_plan(manifest(tmp_path, profile, arms=[{"id": "R0", "load": {"mem": "high"}}]))
    with pytest.raises(PlanError, match="control of unknown arm R9"):
        load_plan(manifest(tmp_path, profile, arms=[{"id": "OFF", "of": "R9", "aggressor": "off"}]))


def test_defaults_for_every_field_but_chain_and_pass(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    path = tmp_path / "minimal.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "schema": "hopbound/manifest/v0",
                "chain": str(profile / "chain.yaml"),
                "decision": {"pass": [{"contract": "fake-budget"}]},
            }
        ),
        encoding="utf-8",
    )
    plan = load_plan(path)
    assert plan.effective == {
        "schema": "hopbound/manifest/v0",
        "target": {"profile": str(profile)},
        "chain": str(profile / "chain.yaml"),
        "port": str(profile / "port.yaml"),
        "mode": "scored",
        "provenance": ["virtual"],
        "input": {},
        "capture_s": 10.0,
        "loads": [],
        "arms": [{"id": "R0"}],
        "repetitions": 1,
        "controls": [],
        "decision": {"noise_rule": "range", "pass": [{"contract": "fake-budget"}]},
    }
    assert plan.profile == profile


def test_stub_manifest_loads() -> None:
    plan = load_plan(STUB / "manifest.yaml")
    assert plan.effective["arms"] == [
        {"id": "R0", "condition": "idle", "load": {"cpu": "idle"}},
        {"id": "R1", "condition": "cpu-high", "load": {"cpu": "high"}},
    ]


# identity


def test_profile_hash_by_its_definition(tmp_path: Path) -> None:
    profile = tmp_path / "p"
    (profile / "sub").mkdir(parents=True)
    (profile / "b.txt").write_bytes(b"y")
    (profile / "sub" / "a.txt").write_bytes(b"x")
    x = hashlib.sha256(b"x").hexdigest()
    y = hashlib.sha256(b"y").hexdigest()
    lines = f"b.txt\0{y}\nsub/a.txt\0{x}\n"
    assert profile_sha256(profile) == hashlib.sha256(lines.encode()).hexdigest()


def test_profile_with_a_symlink_refused(tmp_path: Path) -> None:
    profile = tmp_path / "p"
    profile.mkdir()
    (profile / "real").write_text("x", encoding="utf-8")
    os.symlink(profile / "real", profile / "link")
    with pytest.raises(PlanError, match="symlink in the profile directory"):
        profile_sha256(profile)


# run and record


def test_run_writes_a_record_with_identity_and_embedded_declarations(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    manifest_path = manifest(tmp_path, profile)
    profile_before = profile_sha256(profile)
    out = tmp_path / "out"
    out.mkdir()
    record = run(load_plan(manifest_path), out, fake_options())
    assert load(out / "record.json", expect="record").data == record
    instrument = record["identity"].pop("instrument")
    assert (instrument["version"], len(instrument["commit"])) == ("0.0.1", 40)
    assert record["identity"] == {
        "profile_state": "not under version control",
        "manifest_sha256": hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
        "chain_sha256": hashlib.sha256((profile / "chain.yaml").read_bytes()).hexdigest(),
        "profile_sha256": profile_before,
    }
    assert profile_sha256(profile) == profile_before  # a run does not change its profile
    assert record["manifest"] == yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert record["port"] == PORT
    assert record["provenance"] == {"tags": ["virtual", "self-test"]}
    assert record["deployment"] == {"models": ["D0"]}
    assert record["integration"] == {"level": "cooperative"}
    assert record["conformance"] == {"level": "Reported"}
    assert record["verification"]["outcome"] == "no verdict"
    assert {(r["condition"], r["verdict"]) for r in record["compliance"]} == {
        ("idle", "incomplete"),
        ("busy", "incomplete"),
        (None, "outside"),  # the arms declare no condition
    }
    assert [(c["arm"], c["repetition"]) for c in record["captures"]] == [
        ("R0", 1),
        ("R0", 2),
        ("R1", 1),
        ("R1", 2),
    ]
    for entry in record["captures"]:
        assert entry["calibration"] == {"verdict": "ok", "reasons": []}
        bundle = out / entry["bundle"] / "bundle.json"
        assert hashlib.sha256(bundle.read_bytes()).hexdigest() == entry["bundle_sha256"]
        ledger = out / entry["ledger"]
        assert hashlib.sha256(ledger.read_bytes()).hexdigest() == entry["ledger_sha256"]
        rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()[1:]]
        assert rows == [
            {
                "item": 1,
                "branch": "main",
                "hops": [
                    {
                        "from": "b-in",
                        "to": "b-out",
                        "delta_ns": 300,
                        "error_ns": 0,
                        "clock": "host-mono",
                    }
                ],
                "status": "complete",
                "sum_ns": 300,
                "end_to_end_ns": 300,
                "end_to_end_error_ns": 0,
                "residual_ns": 0,
                "residual_error_ns": 0,
            }
        ]
    assert {r["domain"] for r in record["raw"]} == {"timer"}
    assert len(record["raw"]) == 8
    for entry in record["raw"]:
        assert hashlib.sha256((out / entry["path"]).read_bytes()).hexdigest() == entry["sha256"]


def test_run_refuses_a_failed_calibration_and_writes_no_record(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    options = fake_options()
    envs = itertools.cycle([env(), env(kernel="other")])
    options.seams.environment = lambda: next(envs)
    out = tmp_path / "out"
    out.mkdir()
    with pytest.raises(HopboundFileError, match="calibration verdict fail: kernel changed"):
        run(load_plan(manifest(tmp_path, profile)), out, options)
    assert not (out / "record.json").exists()


def test_control_arm_issues_no_load_for_the_aggressor_marked_off(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    arms = [{"id": "R1", "load": {"cpu": "high"}}, {"id": "C1", "of": "R1", "aggressor": "off"}]
    out = tmp_path / "out"
    out.mkdir()
    record = run(
        load_plan(manifest(tmp_path, profile, arms=arms, repetitions=1)), out, fake_options()
    )
    assert [c["arm"] for c in record["captures"]] == ["R1", "C1"]
    assert (out / "R1-r1" / "target" / "loads.txt").read_text(encoding="utf-8") == "cpu high\n"
    assert not (out / "C1-r1" / "target" / "loads.txt").exists()  # no load action, not idle
