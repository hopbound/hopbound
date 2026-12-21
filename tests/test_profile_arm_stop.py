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
from dataclasses import dataclass, field, replace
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
    assert {n.ros_name for n in TIP.CHAIN} == {s["node"] for s in stages}
    assert chain["correlation"]["pairing"].startswith("publish->take")


def test_manifests_differ_only_by_their_run_comment() -> None:
    a = load(PROFILE / "manifest-a.yaml", expect="manifest").data
    b = load(PROFILE / "manifest-b.yaml", expect="manifest").data
    assert a == b
    assert a["capture_s"] == 60
    assert a["provenance"] == ["virtual"]


# verbs through a fake docker and a fake /proc and /sys


SIBLINGS = "sys/devices/system/cpu/cpu5/topology/thread_siblings_list"


@dataclass
class FakeDocker:
    """Containers by name, each with a state and a main process whose kernel files it writes."""

    root: Path
    run_dir: Path
    calls: list[list[str]] = field(default_factory=list)
    up: dict[str, bool] = field(default_factory=dict)
    exit_codes: dict[str, int] = field(default_factory=dict)
    discarded: str = "0"
    converts: bool = True
    session_starts: bool = True
    dies: str = ""  # a container that ends as soon as it is started

    def ran(self, *words: str) -> list[list[str]]:
        """The recorded commands that begin with these words."""
        return [c for c in self.calls if c[: len(words)] == list(words)]

    def named(self, part: str) -> list[str]:
        """The command that started one container."""
        (found,) = [c for c in self.ran("docker", "run", "-d") if f"hb-asp-{part}" in c]
        return found

    def pid(self, name: str) -> int:
        """A made-up process id, one per container."""
        return 1000 + sorted(self.up).index(name)

    def _start(self, argv: list[str]) -> str:
        name = argv[argv.index("--name") + 1]
        self.up[name] = name != self.dies
        if name == "hb-asp-trace" and self.session_starts:
            (self.run_dir / "trace-ready").write_text("ready\n", encoding="utf-8")
            (self.run_dir / "ctf" / "arm-stop-chain").mkdir(parents=True)
        for each in self.up:
            directory = self.root / "proc" / str(self.pid(each))
            directory.mkdir(parents=True, exist_ok=True)
            comm = each.removeprefix("hb-asp-") + "_node"
            (directory / "comm").write_text(comm + "\n", encoding="utf-8")
            (directory / "cgroup").write_text(f"0::/fake/{each}\n", encoding="utf-8")
        return "abc"

    def _end(self, name: str) -> str:
        self.up[name] = False
        if name == "hb-asp-trace":
            text = f"  Discarded events: {self.discarded}\n"
            (self.run_dir / "lttng-list.txt").write_text(text, encoding="utf-8")
        return name

    def _inspect(self, argv: list[str]) -> str:
        if argv[-2] == "{{.State.Pid}}":
            return str(self.pid(argv[-1]))
        return f"id-of-{argv[-1]}"

    def _run(self, argv: list[str]) -> str:
        if self.converts:
            (self.run_dir / "ros2.jsonl").write_text("{}\n", encoding="utf-8")
        return ""

    def _remove(self, argv: list[str]) -> str:
        for name in argv[3:]:
            del self.up[name]
        return ""

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        answers: list[tuple[list[str], Any]] = [
            (["docker", "ps", "--all"], lambda a: "\n".join(sorted(self.up))),
            (["docker", "ps"], lambda a: "\n".join(n for n, up in self.up.items() if up)),
            (["docker", "inspect"], self._inspect),
            (["docker", "run", "-d"], self._start),
            (["docker", "run"], self._run),
            (["docker", "kill"], lambda a: self._end(a[-1])),
            (["docker", "wait"], lambda a: str(self.exit_codes.get(a[-1], 0))),
            (["docker", "rm"], self._remove),
            (["docker", "logs"], lambda a: f"said by {a[-1]}"),
            (["docker", "image"], lambda a: "sha256:feed"),
            (["git"], lambda a: "0123abc"),
        ]
        answer = next(f for words, f in answers if argv[: len(words)] == words)
        return subprocess.CompletedProcess(argv, 0, answer(argv) + "\n", "")


def ctx(tmp_path: Path, env: dict[str, str] | None = None, **fake: Any) -> tuple[Any, FakeDocker]:
    target = tmp_path / "target"
    (target / "docker").mkdir(parents=True, exist_ok=True)
    (target / "docker" / "Dockerfile").write_text(
        "# c\nFROM ros:jazzy-ros-base@sha256:" + "a" * 64 + "\nRUN true\n", encoding="utf-8"
    )
    run_dir, root = tmp_path / "run", tmp_path / "root"
    run_dir.mkdir(exist_ok=True)
    (root / SIBLINGS).parent.mkdir(parents=True, exist_ok=True)
    (root / SIBLINGS).write_text("4-5\n", encoding="utf-8")
    docker = FakeDocker(root, run_dir, **fake)
    ticks = iter(range(10**6))
    context = TIP.Context(
        run_dir,
        target,
        env or {},
        docker,
        lambda _s: None,
        lambda: float(next(ticks)),
        root,
        lambda: set(range(6)),
    )
    return context, docker


def test_periods_from_arguments_then_environment_then_defaults() -> None:
    assert TIP.periods([], {}) == (100, 5)
    assert TIP.periods([], {"ARM_STOP_DECISION_MS": "20"}) == (100, 20)
    assert TIP.periods(["50"], {"ARM_STOP_CAMERA_MS": "70", "ARM_STOP_DECISION_MS": "20"}) == (
        50,
        20,
    )
    with pytest.raises(ValueError, match="positive"):
        TIP.periods(["0"], {})
    with pytest.raises(ValueError):
        TIP.periods(["x"], {})


def test_cpu_lists_as_the_kernel_writes_them() -> None:
    assert TIP.cpu_set("0-2,8\n") == {0, 1, 2, 8}
    assert TIP.cpu_set("7") == {7}
    assert TIP.cpu_list({8, 0, 2}) == "0,2,8"


def test_the_decision_node_has_the_last_cpu_and_the_others_stay_off_its_core(
    tmp_path: Path,
) -> None:
    c, _ = ctx(tmp_path)
    placed = TIP.placement(c)
    assert [placed.of(n) for n in TIP.CHAIN] == ["0,1,2,3", "0,1,2,3", "5"]
    (c.root / SIBLINGS).write_text("0-5", encoding="utf-8")
    with pytest.raises(TIP.VerbError, match="second CPU core"):
        TIP.placement(c)


def test_start_runs_one_container_per_node_in_shared_namespaces(tmp_path: Path) -> None:
    env = {"ARM_STOP_DECISION_MS": "20", "ARM_STOP_WS": str(tmp_path / "ws")}
    c, docker = ctx(tmp_path, env)
    (c.run_dir / "ctf" / "old").mkdir(parents=True)
    (c.run_dir / "ros2.jsonl").write_text("stale", encoding="utf-8")
    assert TIP.verb_start(c, []) == {
        "status": "ok",
        "state": {"running": True},
        "camera_ms": 100,
        "decision_ms": 20,
    }
    order = [c[c.index("--name") + 1] for c in docker.ran("docker", "run", "-d")]
    assert order == ["hb-asp-trace", "hb-asp-decision", "hb-asp-detector", "hb-asp-camera"]
    trace = docker.named("trace")
    assert "--init" in trace
    assert trace[trace.index("--ipc") + 1] == "shareable"
    assert "--ust 'ros2:*' --context vpid vtid procname" in trace[-1]
    expected = {
        "camera": ["node", "camera_node", "camera", "100"],
        "detector": ["node", "detector_node", "detector"],
        "decision": ["node", "decision_node", "stop_decision", "20"],
    }
    for part, tail in expected.items():
        run = docker.named(part)
        for kind in ("--ipc", "--network", "--pid"):
            assert run[run.index(kind) + 1] == "container:hb-asp-trace"
        assert run[-len(tail) :] == tail
        assert "--init" not in run  # the node itself is the container's main process
        assert "--cpus" not in run  # docker would refuse a quota later
        assert run[run.index("--cpuset-cpus") + 1] == ("5" if part == "decision" else "0,1,2,3")
    for run in docker.ran("docker", "run", "-d"):
        assert f"{c.target.resolve()}:/ws/src/arm-stop-pipeline:ro" in run
        assert f"{(tmp_path / 'ws' / 'install').resolve()}:/ws/install:ro" in run
        assert f"{c.run_dir.resolve()}:/hb-run" in run
        assert f"{os.getuid()}:{os.getgid()}" in run
        assert "HOME=/hb-run/lttng-home" in run
        assert "arm-stop-pipeline:jazzy" in run
    assert not (c.run_dir / "ros2.jsonl").exists()  # an earlier start's output is gone
    assert not (c.run_dir / "ctf" / "old").exists()
    found = json.loads((c.run_dir / "containers.json").read_text(encoding="utf-8"))
    assert found["hb-asp-detector"] == {
        "id": "id-of-hb-asp-detector",
        "cgroup": "/fake/hb-asp-detector",
    }
    assert TIP.verb_describe(c, [])["environment"]["containers"] == found
    assert TIP.verb_start(c, [])["note"] == "already running"
    assert len(docker.ran("docker", "run", "-d")) == 4


def test_start_refuses_what_an_earlier_run_left_until_reset(tmp_path: Path) -> None:
    c, docker = ctx(tmp_path, up={"hb-asp-camera": True, "hb-asp-trace": False})
    with pytest.raises(TIP.VerbError, match="hb-asp-camera, hb-asp-trace; run reset"):
        TIP.verb_start(c, [])
    assert TIP.verb_reset(c, [])["removed"] == ["hb-asp-camera", "hb-asp-trace"]
    assert docker.up == {}
    assert TIP.verb_start(c, [])["status"] == "ok"


def test_start_fails_when_the_session_or_a_node_does_not_come_up(tmp_path: Path) -> None:
    c, _ = ctx(tmp_path / "a", session_starts=False)
    with pytest.raises(TIP.VerbError, match="timed out waiting for the tracing session"):
        TIP.verb_start(c, [])
    c, _ = ctx(tmp_path / "b", dies="hb-asp-trace")
    with pytest.raises(TIP.VerbError, match="did not start: said by hb-asp-trace"):
        TIP.verb_start(c, [])
    c, _ = ctx(tmp_path / "c", dies="hb-asp-detector")
    with pytest.raises(TIP.VerbError, match="hb-asp-detector ended: said by"):
        TIP.verb_start(c, [])


def test_install_is_arm_stop_ws_else_the_target_default_under_home(tmp_path: Path) -> None:
    assert TIP.install_dir({"ARM_STOP_WS": "/w", "HOME": "/h"}) == Path("/w/install")
    assert TIP.install_dir({"ARM_STOP_WS": "", "HOME": "/h"}) == Path(
        "/h/.cache/arm-stop-pipeline/ws/install"
    )
    assert TIP.install_dir({}) == Path.home() / ".cache" / "arm-stop-pipeline" / "ws" / "install"


def test_start_without_the_target_repository_is_an_error(tmp_path: Path) -> None:
    c, _ = ctx(tmp_path)
    assert TIP.verb_start(replace(c, target=None), [])["status"] == "error"


def test_stop_ends_producers_first_and_the_session_last_then_converts_once(tmp_path: Path) -> None:
    c, docker = ctx(tmp_path)
    TIP.verb_start(c, [])
    result = TIP.verb_stop(c, [])
    assert result == {"status": "ok", "converted": True, "state": {"running": False}}
    kills = docker.ran("docker", "kill", "--signal", "INT")
    assert [k[-1] for k in kills] == [
        "hb-asp-camera",
        "hb-asp-detector",
        "hb-asp-decision",
        "hb-asp-trace",
    ]
    assert docker.up == {}
    said = (c.run_dir / "hb-asp-camera.log").read_text(encoding="utf-8")
    assert said.startswith("said by hb-asp-camera")
    assert not (c.run_dir / "lttng-home").exists()
    (conv,) = [a for a in docker.ran("docker", "run") if "-d" not in a]
    assert conv[-3:] == ["/hb/ctf2jsonl.py", "/hb-run/ctf/arm-stop-chain", "/hb-run/ros2.jsonl"]
    assert f"{TIP.CONVERTER.parent}:/hb:ro" in conv
    assert TIP.verb_stop(c, [])["converted"] is False
    assert len(docker.ran("docker", "kill")) == 4


@pytest.mark.parametrize("discarded", ["3", "0\n  Discarded events: 1", "unknown"])
def test_stop_refuses_a_trace_that_lost_events(tmp_path: Path, discarded: str) -> None:
    c, docker = ctx(tmp_path, discarded=discarded)
    TIP.verb_start(c, [])
    with pytest.raises(TIP.VerbError, match="trace is not whole"):
        TIP.verb_stop(c, [])
    assert docker.up == {}


def test_stop_reports_a_node_that_ended_badly_and_still_cleans_up(tmp_path: Path) -> None:
    c, docker = ctx(tmp_path, exit_codes={"hb-asp-detector": 139})
    TIP.verb_start(c, [])
    with pytest.raises(TIP.VerbError, match="'hb-asp-detector': 139"):
        TIP.verb_stop(c, [])
    assert docker.up == {}


def test_stop_without_a_trace_is_ok_and_converts_nothing(tmp_path: Path) -> None:
    c, _ = ctx(tmp_path)
    assert TIP.verb_stop(c, []) == {
        "status": "ok",
        "converted": False,
        "note": "no trace in this run directory",
        "state": {"running": False},
    }


def test_stop_reports_a_converter_failure(tmp_path: Path) -> None:
    c, _ = ctx(tmp_path, converts=False)
    TIP.verb_start(c, [])
    assert TIP.verb_stop(c, [])["status"] == "error"  # the fake converter writes no file


def test_status_needs_every_container_and_collect_hashes_the_probe_file(tmp_path: Path) -> None:
    c, docker = ctx(tmp_path)
    TIP.verb_start(c, [])
    assert TIP.verb_status(c, [])["running"] is True
    docker.up["hb-asp-detector"] = False
    status = TIP.verb_status(c, [])
    assert status["running"] is False
    assert status["state"]["containers"] == ["hb-asp-camera", "hb-asp-decision", "hb-asp-trace"]
    assert TIP.verb_collect(c, []) == {"status": "ok", "files": []}
    (c.run_dir / "ros2.jsonl").write_bytes(b"x")
    assert TIP.verb_collect(c, [])["files"] == [
        {"path": "ros2.jsonl", "sha256": hashlib.sha256(b"x").hexdigest()}
    ]


def test_describe_names_target_image_middleware_and_periods(tmp_path: Path) -> None:
    c, _ = ctx(tmp_path, {"ARM_STOP_DECISION_MS": "20", "HOME": "/h"})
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
    assert environment["placement"] == {"camera": "0,1,2,3", "detector": "0,1,2,3", "decision": "5"}
    assert environment["containers"] == {}
    assert environment["install"] == str(Path("/h/.cache/arm-stop-pipeline/ws/install"))
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    assert set(result["verbs"]) == set(fixture.verbs)


def test_main_prints_one_json_object_and_maps_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    c, _ = ctx(tmp_path, up={"hb-asp-load": False})
    assert TIP.main("status", [], c) == 0
    assert json.loads(capsys.readouterr().out)["running"] is False
    assert TIP.main("start", ["-5"], c) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "error"
    assert TIP.main("start", [], c) == 1
    assert "run reset first" in json.loads(capsys.readouterr().out)["error"]
