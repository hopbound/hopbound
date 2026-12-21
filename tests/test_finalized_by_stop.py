# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Probes finalised at ``stop``: ``run`` and ``capture`` stop the target before the copy; arming
asserts the clock from live CTF metadata or takes the recorded fallback; profiles without such a
probe behave as before."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.cli import main
from hopbound.instrument.adapters import ARMED_AT_READ
from hopbound.fixture.runner import Fixture
from hopbound.instrument.capture import (
    CaptureRefused,
    Options,
    Target,
    arm_check,
    capture,
    finalized_by_stop,
)
from hopbound.instrument.decode import render
from hopbound.instrument.files import load
from hopbound.method.plan import load_plan
from hopbound.method.run import run
from instrument_support import fake_seams, ticking_clock
from test_method import SHEBANG, fake_options, fake_profile, manifest
from test_ros2_chain import BOUNDARIES, STAGES, init_lines, item, tsdl

LOG = (
    "import json, os, sys\n"
    "run = os.environ['HOPBOUND_RUN_DIR']\n"
    "with open(os.path.join(run, '..', 'calls.txt'), 'a') as f:\n"
    "    f.write(os.path.basename(sys.argv[0]) + '\\n')\n"
)
START = LOG + (
    "meta = os.path.join(run, 'ctf', 's', 'ust')\n"
    "os.makedirs(meta, exist_ok=True)\n"
    "with open(os.path.join(meta, 'metadata'), 'w') as f:\n"
    "    f.write(open('metadata.tsdl').read())\n"
    "print(json.dumps({'status': 'ok'}))\n"
)
STOP = LOG + (
    "with open(os.path.join(run, 'ros2.jsonl'), 'w') as f:\n"
    "    f.write(open('trace.jsonl').read())\n"
    "print(json.dumps({'status': 'ok'}))\n"
)
PROBES = {
    "schema": "hopbound/probes/v0",
    "target": {"name": "fake-ros2", "version": "0"},
    "reference_clock": "host-mono",
    "domains": [{"id": "host", "kind": "container", "clock": "host-mono", "binding": "ctf"}],
    "probes": [
        {
            "id": "p-ros2",
            "domain": "host",
            "source": "ros2-chain",
            "finalized_by": "stop",
            "args": {"file": "ros2.jsonl", "trace": "ctf/s", "stages": STAGES},
        }
    ],
}
CHAIN = {
    "schema": "hopbound/chain/v0",
    "path": {"id": "fake-ros2"},
    "boundaries": [{"id": b, "probe": "p-ros2", "observed": True} for b in BOUNDARIES],
    "hops": [
        {"from": a, "to": b, "branch": "main", "visibility": "boundary"}
        for a, b in zip(BOUNDARIES, BOUNDARIES[1:], strict=False)
    ],
    "correlation": {
        "strategy": "in-band",
        "field": "rmw_publish_timestamp",
        "pairing": "publish->take by timestamp; unlinked takes lost; sampled stage takes latest",
    },
}


def ros2_profile(root: Path, clock_name: str = "monotonic") -> Path:
    """The fake profile of test_method, turned into a ros2-chain target finalised at stop."""
    profile = fake_profile(root)
    for verb, body in (("start", START), ("stop", STOP), ("reset", LOG + OK_TAIL)):
        path = profile / "scripts" / verb
        path.write_text(SHEBANG + body, encoding="utf-8")
    (profile / "probes.yaml").write_text(yaml.safe_dump(PROBES), encoding="utf-8")
    (profile / "chain.yaml").write_text(yaml.safe_dump(CHAIN), encoding="utf-8")
    contracts = load(profile / "contracts.yaml", expect="contract").data
    contracts["contracts"][0]["spans"] = [BOUNDARIES[0], BOUNDARIES[-1]]
    (profile / "contracts.yaml").write_text(yaml.safe_dump(contracts), encoding="utf-8")
    (profile / "metadata.tsdl").write_text(tsdl(name=clock_name), encoding="utf-8")
    trace = [{"converter": "ctf2jsonl", "clock": {"name": "monotonic", "frequency": 10**9}}]
    trace += [*init_lines(), *item(0, base=1_000_100)]
    (profile / "trace.jsonl").write_text(
        "".join(json.dumps(x) + "\n" for x in trace), encoding="utf-8"
    )
    return profile


OK_TAIL = "print(json.dumps({'status': 'ok'}))\n"


def test_finalized_by_stop_is_read_from_probes() -> None:
    assert finalized_by_stop(PROBES)
    assert not finalized_by_stop({"probes": [{"id": "p", "source": "jsonl"}]})


def test_run_stops_before_the_copy_and_only_once(tmp_path: Path) -> None:
    profile = ros2_profile(tmp_path)
    out = tmp_path / "out"
    out.mkdir()
    plan = load_plan(manifest(tmp_path, profile, loads=[], arms=[{"id": "R0"}], repetitions=1))
    record = run(plan, out, fake_options())
    calls = (out / "R0-r1" / "calls.txt").read_text(encoding="utf-8").split()
    assert calls == ["reset", "start", "stop"]  # stop inside the capture, not repeated
    bundle = load(out / "R0-r1" / "bundle" / "bundle.json", expect="bundle").data
    assert [r["probe"] for r in bundle["raw"]] == ["p-ros2"]  # the file stop wrote was copied
    assert bundle["fixture_actions"] == [{"verb": "stop", "args": [], "status": "ok"}]
    assert bundle["counts"]["p-ros2"]["events"] == len(BOUNDARIES)
    assert bundle["calibration"]["verdict"] == "ok"
    rows = [json.loads(x) for x in render(out / "R0-r1" / "bundle").ledger.splitlines()[1:]]
    assert [r["item"] for r in rows] == ["9000"]
    assert rows[0]["status"] == "complete"
    assert len(rows[0]["hops"]) == len(BOUNDARIES) - 1
    assert record["captures"][0]["calibration"]["verdict"] == "ok"


def test_run_without_finalized_probe_stops_after_the_ledger_as_before(tmp_path: Path) -> None:
    profile = fake_profile(tmp_path)
    stop = profile / "scripts" / "stop"
    stop.write_text(SHEBANG + LOG + OK_TAIL, encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    plan = load_plan(manifest(tmp_path, profile, repetitions=1, arms=[{"id": "R0"}], loads=[]))
    run(plan, out, fake_options())
    assert (out / "R0-r1" / "calls.txt").read_text(encoding="utf-8").split() == ["stop"]
    bundle = load(out / "R0-r1" / "bundle" / "bundle.json", expect="bundle").data
    assert bundle["fixture_actions"] == []  # nothing ran inside the capture


def test_cli_capture_stops_before_the_copy(tmp_path: Path) -> None:
    profile = ros2_profile(tmp_path)
    run_dir = tmp_path / "rundir" / "target"
    run_dir.mkdir(parents=True)
    assert (
        main(
            [
                "capture",
                str(profile),
                "--for",
                "0.05",
                "--out",
                str(tmp_path / "b"),
                "--run-dir",
                str(run_dir),
            ]
        )
        == 1
    )  # refused: not started, no metadata
    fixture = Fixture.load(profile)
    assert fixture is not None
    assert fixture.run("start", (), run_dir).ok
    code = main(
        [
            "capture",
            str(profile),
            "--for",
            "0.05",
            "--out",
            str(tmp_path / "b2"),
            "--run-dir",
            str(run_dir),
        ]
    )
    assert code == 0
    bundle = load(tmp_path / "b2" / "bundle.json", expect="bundle").data
    assert bundle["fixture_actions"] == [{"verb": "stop", "args": [], "status": "ok"}]
    assert [r["probe"] for r in bundle["raw"]] == ["p-ros2"]


def test_cli_capture_of_a_finalized_profile_needs_a_run_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    profile = ros2_profile(tmp_path)
    assert main(["capture", str(profile), "--for", "0.05", "--out", str(tmp_path / "b")]) == 1
    assert "finalized_by stop" in capsys.readouterr().err


def _target(profile: Path, run_dir: Path) -> Target:
    probes = load(profile / "probes.yaml", expect="probes").data
    chain = load(profile / "chain.yaml", expect="chain").data
    return Target(probes, chain, run_dir)


def test_non_monotonic_metadata_refused_at_arm_time_with_the_reason(tmp_path: Path) -> None:
    profile = ros2_profile(tmp_path, clock_name="realtime")
    run_dir = tmp_path / "run"
    meta = run_dir / "ctf" / "s"
    meta.mkdir(parents=True)
    (meta / "metadata").write_text(tsdl(name="realtime"), encoding="utf-8")
    seams = fake_seams()
    seams.arm = arm_check
    with pytest.raises(CaptureRefused, match=r"p-ros2 \(clock class 'realtime'"):
        capture(_target(profile, run_dir), 1e-6, tmp_path / "b", Options(seams=seams))
    assert not (tmp_path / "b").exists()


def test_fallback_arm_is_recorded_and_degrades_then_the_header_is_checked_at_read(
    tmp_path: Path,
) -> None:
    profile = ros2_profile(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    (run_dir / "ros2.jsonl").write_text(
        (profile / "trace.jsonl").read_text(encoding="utf-8"), encoding="utf-8"
    )
    seams = fake_seams(armed=ARMED_AT_READ, clock=ticking_clock(1_000_000, 1_000_000))
    bundle = capture(_target(profile, run_dir), 1e-6, tmp_path / "b", Options(seams=seams))
    calibration = bundle["calibration"]
    assert calibration["probes"]["p-ros2"]["armed"] == "armed"
    assert calibration["verdict"] == "degraded"
    assert calibration["reasons"] == [
        "probe p-ros2 armed on the fallback: clock not asserted at arm time; asserted at read"
    ]
    assert bundle["counts"]["p-ros2"]["events"] == len(BOUNDARIES)
    # the same fallback with a non-monotonic header: every line lost at read time
    lines = (profile / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    head: dict[str, Any] = json.loads(lines[0])
    head["clock"]["name"] = "realtime"
    run2 = tmp_path / "run2"
    run2.mkdir()
    (run2 / "ros2.jsonl").write_text(
        "\n".join([json.dumps(head), *lines[1:]]) + "\n", encoding="utf-8"
    )
    seams2 = fake_seams(armed=ARMED_AT_READ, clock=ticking_clock(1_000_000, 1_000_000))
    refused = capture(_target(profile, run2), 1e-6, tmp_path / "b2", Options(seams=seams2))
    assert refused["counts"]["p-ros2"] == {
        "events": 0,
        "lost": len(lines),
        "out_of_span": 0,
        "no_pairs": 0,
        "silent": True,
    }
    assert "probe p-ros2 silent" in refused["calibration"]["reasons"]
