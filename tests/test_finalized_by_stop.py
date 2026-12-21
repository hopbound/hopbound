# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Probes finalised at ``stop``: ``run`` and ``capture`` stop the target before the copy; arming
needs the trace directory only, and the clock is asserted when the file is read; profiles without
such a probe behave as before."""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any

import pytest
import yaml

from hopbound.cli import main
from hopbound.fixture.runner import Fixture
from hopbound.instrument import adapters
from hopbound.instrument.adapters import arm_ros2_chain_explained
from hopbound.instrument.capture import (
    CaptureRefused,
    Options,
    Target,
    arm_check,
    capture,
    finalized_by_stop,
)
from hopbound.instrument.decode import render, write_outputs
from hopbound.instrument.files import HopboundFileError, load
from hopbound.method.plan import load_plan
from hopbound.method.run import CalibrationFailed, run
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
PROBES: dict[str, Any] = {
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


def test_the_target_is_asked_before_it_is_stopped(tmp_path: Path) -> None:
    """``status`` here says what is true: running until ``stop``, which writes the probe file."""
    profile = ros2_profile(tmp_path)
    status = (
        "import json, os\n"
        "stopped = os.path.exists(os.path.join(os.environ['HOPBOUND_RUN_DIR'], 'ros2.jsonl'))\n"
        "print(json.dumps({'status': 'ok', 'running': not stopped}))\n"
    )
    (profile / "scripts" / "status").write_text(SHEBANG + status, encoding="utf-8")
    plan = load_plan(manifest(tmp_path, profile, loads=[], arms=[{"id": "R0"}], repetitions=1))
    record = run(plan, tmp_path / "out", fake_options())
    assert record["captures"][0]["calibration"] == {"verdict": "ok", "reasons": []}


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


def captured(tmp_path: Path, clock_name: str, probes: dict[str, Any]) -> dict[str, Any]:
    """One capture as on a live target: at arm time the trace directory has no metadata."""
    profile = ros2_profile(tmp_path)
    run_dir = tmp_path / "run"
    (run_dir / "ctf" / "s").mkdir(parents=True)
    lines = (profile / "trace.jsonl").read_text(encoding="utf-8").splitlines()
    head: dict[str, Any] = json.loads(lines[0])
    head["clock"]["name"] = clock_name
    text = "\n".join([json.dumps(head), *lines[1:]]) + "\n"
    (run_dir / "ros2.jsonl").write_text(text, encoding="utf-8")
    seams = fake_seams(clock=ticking_clock(1_000_000, 1_000_000))
    seams.arm = arm_check
    target = Target(probes, load(profile / "chain.yaml", expect="chain").data, run_dir)
    return capture(target, 1e-6, tmp_path / "b", Options(seams=seams))


def test_metadata_empty_until_stop_is_the_normal_case(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_wait(_s: float) -> None:
        raise AssertionError("waited")

    explained = functools.partial(arm_ros2_chain_explained, sleep=no_wait)
    monkeypatch.setattr(adapters, "arm_ros2_chain_explained", explained)
    bundle = captured(tmp_path, "monotonic", PROBES)
    assert bundle["calibration"]["verdict"] == "ok"
    assert bundle["calibration"]["reasons"] == []
    assert bundle["calibration"]["probes"]["p-ros2"]["armed"] == "armed"
    assert bundle["counts"]["p-ros2"]["events"] == len(BOUNDARIES)


REFUSED = (
    "probe p-ros2 refused at read: clock class 'realtime' at 1000000000 Hz; "
    "needs 'monotonic' at 1000000000 Hz"
)


def test_a_wrong_clock_found_at_read_fails_and_gives_no_ledger(tmp_path: Path) -> None:
    calibration = captured(tmp_path, "realtime", PROBES)["calibration"]
    assert calibration["verdict"] == "fail"
    assert calibration["reasons"] == [REFUSED]
    assert calibration["probes"]["p-ros2"]["events"] == 0
    with pytest.raises(HopboundFileError, match="calibration verdict fail: probe p-ros2 refused"):
        write_outputs(tmp_path / "b")
    assert not (tmp_path / "ledger.jsonl").exists()


def test_a_wrong_clock_at_read_makes_the_contract_a_failed_check(tmp_path: Path) -> None:
    profile = ros2_profile(tmp_path)
    trace = profile / "trace.jsonl"
    trace.write_text(
        trace.read_text(encoding="utf-8").replace('"monotonic"', '"realtime"', 1), encoding="utf-8"
    )
    (profile / "metadata.tsdl").write_text("", encoding="utf-8")  # as a live session leaves it
    arms = [{"id": "R0", "condition": "idle"}]
    plan = load_plan(manifest(tmp_path, profile, loads=[], arms=arms, repetitions=1))
    with pytest.raises(CalibrationFailed, match="refused at read"):
        run(plan, tmp_path / "out", fake_options())
    rows = json.loads((tmp_path / "out" / "compliance.json").read_text(encoding="utf-8"))
    assert {r["condition"]: r["verdict"] for r in rows["compliance"]}["idle"] == "failed check"
    assert not (tmp_path / "out" / "record.json").exists()


def test_a_probe_not_finalized_by_stop_keeps_the_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = {k: v for k, v in PROBES["probes"][0].items() if k != "finalized_by"}
    short = functools.partial(arm_ros2_chain_explained, bound_s=0)
    monkeypatch.setattr(adapters, "arm_ros2_chain_explained", short)
    calibration = captured(tmp_path, "realtime", {**PROBES, "probes": [probe]})["calibration"]
    assert calibration["verdict"] == "degraded"
    assert calibration["reasons"][0] == "probe p-ros2 silent"
    assert calibration["reasons"][-1] == (
        "probe p-ros2 armed on the fallback: clock not asserted at arm time; asserted at read"
    )
