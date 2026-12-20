# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The arm-stop-pipeline integration profile, offline: every file validates, the declared verbs
are executable, and each verb issues the expected docker commands (through a fake)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hopbound.cli import main
from hopbound.fixture.runner import Fixture
from hopbound.instrument.adapters import parse_stages
from hopbound.instrument.files import load

PROFILE = Path(__file__).resolve().parent.parent / "profiles" / "arm-stop-pipeline"
FILES = sorted(PROFILE.glob("*.yaml"))


def _tip() -> Any:
    spec = importlib.util.spec_from_file_location(
        "arm_stop_tip", PROFILE / "scripts" / "arm_stop_tip.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


TIP = _tip()


def test_profile_has_every_file() -> None:
    assert [f.name for f in FILES] == [
        "chain.yaml",
        "fixture.yaml",
        "manifest-a.yaml",
        "manifest-b.yaml",
        "port.yaml",
        "probes.yaml",
    ]


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_validate_accepts_each_file(path: Path) -> None:
    assert main(["validate", str(path)]) == 0


def test_offered_verbs_are_executable_and_the_rest_absent() -> None:
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    assert set(fixture.verbs) == set(TIP.VERBS)
    assert not set(fixture.verbs) & set(TIP.ABSENT)
    for verb in fixture.verbs:
        assert os.access(fixture.script(verb), os.X_OK)


def test_probe_stages_give_exactly_the_chain_boundaries() -> None:
    probes = load(PROFILE / "probes.yaml", expect="probes").data
    chain = load(PROFILE / "chain.yaml", expect="chain").data
    (probe,) = probes["probes"]
    assert probe["finalized_by"] == "stop"
    stages, problem = parse_stages(probe["args"]["stages"])
    assert problem is None
    suffixes = {
        "timer-source": ("start", "pub"),
        "subscription-transform": ("start", "pub"),
        "sampled-timer": ("cached", "tick", "pub"),
    }
    expected = [f"{s['node']}-{x}" for s in stages for x in suffixes[s["kind"]]]
    assert [b["id"] for b in chain["boundaries"]] == expected
    assert set(TIP.NODES) == {s["node"] for s in stages}
    assert chain["correlation"]["pairing"].startswith("publish->take")


def test_manifests_differ_only_by_their_run_comment() -> None:
    a = load(PROFILE / "manifest-a.yaml", expect="manifest").data
    b = load(PROFILE / "manifest-b.yaml", expect="manifest").data
    assert a == b
    assert a["capture_s"] == 60
    assert a["provenance"] == ["virtual"]


# verbs through a fake docker


@dataclass
class FakeDocker:
    """Answers ``docker inspect`` from a running flag; records every command."""

    up: bool = False
    stays_up: int = 0  # inspections that still answer "running" after a kill
    calls: list[list[str]] = field(default_factory=list)
    write_probe: Path | None = None

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        out, code = "", 0
        if argv[:2] == ["docker", "inspect"]:
            if (
                self.up
                and self.stays_up > 0
                and any(c[:2] == ["docker", "kill"] for c in self.calls)
            ):
                self.stays_up -= 1
            elif any(c[:2] == ["docker", "kill"] for c in self.calls):
                self.up = False
            out, code = ("true\n", 0) if self.up else ("", 1)
        elif argv[:3] == ["docker", "run", "-d"]:
            self.up = True
            out = "abc\n"
        elif argv[:2] == ["docker", "run"] and self.write_probe is not None:
            self.write_probe.write_text("{}\n", encoding="utf-8")
        elif argv[:2] == ["docker", "image"]:
            out = "sha256:feed\n"
        elif argv[0] == "git":
            out = "0123abc\n"
        return subprocess.CompletedProcess(argv, code, out, "")


def ctx(tmp_path: Path, docker: FakeDocker, env: dict[str, str] | None = None) -> Any:
    target = tmp_path / "target"
    (target / "docker").mkdir(parents=True, exist_ok=True)
    (target / "docker" / "Dockerfile").write_text(
        "# c\nFROM ros:jazzy-ros-base@sha256:" + "a" * 64 + "\nRUN true\n", encoding="utf-8"
    )
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    return TIP.Context(run_dir, target, env or {}, docker, lambda _s: None)


def test_periods_from_arguments_then_environment_then_defaults() -> None:
    assert TIP.periods([], {}) == (100, 100)
    assert TIP.periods([], {"ARM_STOP_DECISION_MS": "20"}) == (100, 20)
    assert TIP.periods(["50"], {"ARM_STOP_CAMERA_MS": "70", "ARM_STOP_DECISION_MS": "20"}) == (
        50,
        20,
    )
    with pytest.raises(ValueError, match="positive"):
        TIP.periods(["0"], {})
    with pytest.raises(ValueError):
        TIP.periods(["x"], {})


def test_start_runs_the_image_detached_with_mounts_and_periods(tmp_path: Path) -> None:
    docker = FakeDocker()
    c = ctx(tmp_path, docker, {"ARM_STOP_DECISION_MS": "20", "ARM_STOP_WS": str(tmp_path / "ws")})
    (c.run_dir / "ctf" / "old").mkdir(parents=True)
    (c.run_dir / "ros2.jsonl").write_text("stale", encoding="utf-8")
    result = TIP.verb_start(c, [])
    assert result == {
        "status": "ok",
        "state": {"running": True},
        "camera_ms": 100,
        "decision_ms": 20,
    }
    (run,) = [a for a in docker.calls if a[:3] == ["docker", "run", "-d"]]
    assert run[-3:] == ["launch", "100", "20"]
    assert f"{c.target.resolve()}:/ws/src/arm-stop-pipeline:ro" in run
    assert f"{(tmp_path / 'ws' / 'install').resolve()}:/ws/install:ro" in run
    (script,) = [a for a in run if "ros2 launch" in a]
    assert "source /ws/install/setup.bash;" in script
    assert f"{c.run_dir.resolve()}:/hb-run" in run
    assert f"{os.getuid()}:{os.getgid()}" in run
    assert "arm-stop-pipeline:jazzy" in run
    assert not (c.run_dir / "ros2.jsonl").exists()  # an earlier start's output is gone
    assert list((c.run_dir / "ctf").iterdir()) == []
    again = TIP.verb_start(c, [])
    assert again["note"] == "already running"
    assert sum(a[:3] == ["docker", "run", "-d"] for a in docker.calls) == 1


def test_install_is_arm_stop_ws_else_the_target_default_under_home(tmp_path: Path) -> None:
    assert TIP.install_dir({"ARM_STOP_WS": "/w", "HOME": "/h"}) == Path("/w/install")
    assert TIP.install_dir({"ARM_STOP_WS": "", "HOME": "/h"}) == Path(
        "/h/.cache/arm-stop-pipeline/ws/install"
    )
    assert TIP.install_dir({}) == Path.home() / ".cache" / "arm-stop-pipeline" / "ws" / "install"


def test_start_without_the_target_repository_is_an_error(tmp_path: Path) -> None:
    docker = FakeDocker()
    c = TIP.Context(tmp_path, None, {}, docker, lambda _s: None)
    assert TIP.verb_start(c, [])["status"] == "error"


def test_stop_interrupts_waits_converts_once(tmp_path: Path) -> None:
    docker = FakeDocker(up=True, stays_up=2)
    c = ctx(tmp_path, docker)
    (c.run_dir / "ctf" / "arm-stop-chain").mkdir(parents=True)
    docker.write_probe = c.run_dir / "ros2.jsonl"
    result = TIP.verb_stop(c, [])
    assert result == {"status": "ok", "converted": True, "state": {"running": False}}
    assert ["docker", "kill", "--signal", "INT", "hopbound-arm-stop-pipeline"] in docker.calls
    (conv,) = [a for a in docker.calls if a[:2] == ["docker", "run"]]
    assert conv[-3:] == ["/hb/ctf2jsonl.py", "/hb-run/ctf/arm-stop-chain", "/hb-run/ros2.jsonl"]
    assert f"{TIP.CONVERTER.parent}:/hb:ro" in conv
    second = TIP.verb_stop(c, [])
    assert second["converted"] is False
    assert sum(a[:2] == ["docker", "kill"] for a in docker.calls) == 1


def test_stop_without_a_trace_is_ok_and_converts_nothing(tmp_path: Path) -> None:
    c = ctx(tmp_path, FakeDocker())
    assert TIP.verb_stop(c, []) == {
        "status": "ok",
        "converted": False,
        "note": "no trace in this run directory",
        "state": {"running": False},
    }


def test_stop_reports_a_converter_failure(tmp_path: Path) -> None:
    c = ctx(tmp_path, FakeDocker())
    (c.run_dir / "ctf" / "arm-stop-chain").mkdir(parents=True)
    assert TIP.verb_stop(c, [])["status"] == "error"  # the fake converter writes no file


def test_status_reset_collect(tmp_path: Path) -> None:
    docker = FakeDocker(up=True)
    c = ctx(tmp_path, docker)
    assert TIP.verb_status(c, []) == {"status": "ok", "running": True, "state": {"running": True}}
    assert TIP.verb_collect(c, []) == {"status": "ok", "files": []}
    (c.run_dir / "ros2.jsonl").write_bytes(b"x")
    assert TIP.verb_collect(c, [])["files"] == [
        {"path": "ros2.jsonl", "sha256": hashlib.sha256(b"x").hexdigest()}
    ]
    TIP.verb_reset(c, [])
    assert ["docker", "rm", "-f", "hopbound-arm-stop-pipeline"] in docker.calls


def test_describe_names_target_image_middleware_and_periods(tmp_path: Path) -> None:
    c = ctx(tmp_path, FakeDocker(), {"ARM_STOP_DECISION_MS": "20", "HOME": "/h"})
    result = TIP.verb_describe(c, [])
    assert result["target"] == {"name": "arm-stop-pipeline", "version": "0123abc"}
    environment = result["environment"]
    assert environment["image_id"] == "sha256:feed"
    assert environment["base_image"] == "ros:jazzy-ros-base@sha256:" + "a" * 64
    assert environment["middleware"]["rmw"] == "rmw_fastrtps_cpp"
    assert environment["middleware"]["executor"] == {
        "camera": "SingleThreadedExecutor",
        "detector": "SingleThreadedExecutor",
        "stop_decision": "SingleThreadedExecutor",
    }
    assert (environment["camera_ms"], environment["decision_ms"]) == (100, 20)
    assert environment["install"] == str(Path("/h/.cache/arm-stop-pipeline/ws/install"))
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    assert set(result["verbs"]) == set(fixture.verbs)


def test_main_prints_one_json_object_and_maps_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c = ctx(tmp_path, FakeDocker())
    assert TIP.main("status", [], c) == 0
    assert json.loads(capsys.readouterr().out)["running"] is False
    assert TIP.main("start", ["-5"], c) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
