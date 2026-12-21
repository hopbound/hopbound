# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The arm-stop-pipeline integration profile, offline: every file validates, the declared verbs
are executable, and each verb issues the expected docker commands (through a fake)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hopbound.cli import main
from hopbound.fixture.runner import Fixture
from hopbound.instrument.adapters import parse_stages
from hopbound.instrument.comply import load_contracts
from hopbound.instrument.files import load
from hopbound.method.loop import check_plan, expectation
from hopbound.method.plan import load_plan

PROFILE = Path(__file__).resolve().parent.parent / "profiles" / "arm-stop-pipeline"
FILES = sorted(PROFILE.glob("*.yaml"))


def _script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, PROFILE / "scripts" / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(module)
    return module


TIP = _script("arm_stop_tip")
BURST = _script("rt_burst")


def test_profile_has_every_file() -> None:
    assert [f.name for f in FILES] == [
        "chain.yaml",
        "contracts.yaml",
        "fixture.yaml",
        "manifest-a.yaml",
        "manifest-b.yaml",
        "manifest-fail.yaml",
        "manifest-loop.yaml",
        "manifest-no-violation.yaml",
        "manifest-outcomes.yaml",
        "manifest-selftest-neighbour.yaml",
        "manifest-selftest-quota.yaml",
        "manifest-selftest-slight.yaml",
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


def test_the_measuring_manifests_run_outside_the_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    """Their decision periods are not the one the contract assumes, so it must give no verdict."""
    monkeypatch.chdir(PROFILE.parent.parent)
    for name, condition in (("a", "decision-100-ms"), ("b", "decision-20-ms")):
        plan = load_plan(PROFILE / f"manifest-{name}.yaml")
        assert plan.effective["capture_s"] == 60
        assert plan.effective["provenance"] == ["virtual"]
        assert [arm["condition"] for arm in plan.effective["arms"]] == [condition]
        assumed = plan.contracts.by_id["arm-stop-e2e"]["conditions"]
        assert condition not in {c["id"] for c in assumed}


def test_the_threshold_follows_from_the_configuration() -> None:
    contracts = load_contracts(PROFILE / "contracts.yaml")
    (contract,) = contracts.by_id.values()
    camera_ms, decision_ms = TIP.DEFAULT_MS
    assert contract["status"] == "assumed"
    assert f"camera {camera_ms} ms, stop decision {decision_ms} ms" in contract["source"]
    nominal_ms = 0.5 + 2.0 + 1.0 + 0.5 + decision_ms
    slight_ms = TIP.QUOTA_US["slight"][1] / 1000
    threshold = contract["objective"]["threshold"]
    assert threshold["unit"] == "ms"
    assert nominal_ms + slight_ms < threshold["value"]  # the slight quota is within the margin
    # each cause's longest delay alone uses up the margin at every phase of the decision period
    assert nominal_ms - decision_ms + TIP.QUOTA_US["cut"][1] / 1000 > threshold["value"]
    assert nominal_ms - decision_ms + int(TIP.WORKER_BURST[0]) > threshold["value"]


@pytest.mark.parametrize(
    ("name", "cause", "expected"),
    [
        ("loop", "detector cpu-quota", None),
        ("no-violation", "none", None),
        ("selftest-quota", "detector cpu-quota", {"expected_component": "detector"}),
        ("selftest-neighbour", "decision rt-neighbour", {"expected_component": "decision"}),
        ("selftest-slight", "detector cpu-quota slight", {"expected_outcome": "no verdict"}),
    ],
)
def test_the_loop_manifests_are_usable(
    monkeypatch: pytest.MonkeyPatch, name: str, cause: str, expected: dict[str, str] | None
) -> None:
    monkeypatch.chdir(PROFILE.parent.parent)
    plan = load_plan(PROFILE / f"manifest-{name}.yaml")
    check_plan(plan)
    assert {a["id"]: a["cause"] for a in plan.effective["arms"]} == {
        "control": "none",
        "candidate": cause,
    }
    assert (plan.effective["repetitions"], plan.effective["capture_s"]) == (3, 12)
    assert set(plan.effective["provenance"]) == {"virtual", "self-test"}
    if expected is not None:
        declared = plan.effective["selftest"]
        assert declared["count"] == 3
        assert expected.items() <= declared.items()
        expectation(plan, load(PROFILE / "chain.yaml", expect="chain").data)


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
    limits: dict[str, str] = field(default_factory=lambda: {"period": "100000", "quota": "max"})
    ignores_updates: bool = False
    hangs: tuple[str, ...] = ()  # a command, by its first words and last one, that times out
    converter_exit: int = 0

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
            self.group(each).mkdir(parents=True, exist_ok=True)
            stat = "usage_usec 7000\nnr_periods 9\nnr_throttled 4\nthrottled_usec 300\n"
            (self.group(each) / "cpu.stat").write_text(stat, encoding="utf-8")
            (directory / "schedstat").write_text("11 5000000 3\n", encoding="utf-8")
        cpus = argv[argv.index("--cpuset-cpus") + 1] if "--cpuset-cpus" in argv else "0-5"
        (self.group(name) / "cpuset.cpus.effective").write_text(cpus, encoding="utf-8")
        (self.group(name) / "cpu.max").write_text("max 100000", encoding="utf-8")
        return "abc"

    def group(self, name: str) -> Path:
        """The fake control group of a container."""
        return self.root / "sys" / "fs" / "cgroup" / "fake" / name

    def _update(self, argv: list[str]) -> str:
        """As the kernel shows it: docker rounds a budget up to whole 10 ms per second."""
        given = dict(zip(argv[2:-1:2], argv[3:-1:2], strict=True))
        if "--cpuset-cpus" in given and not self.ignores_updates:
            path = self.group(argv[-1]) / "cpuset.cpus.effective"
            path.write_text(given["--cpuset-cpus"] + "\n", encoding="utf-8")
        if "--cpu-quota" in given and not self.ignores_updates:
            self.limits["period"] = given.get("--cpu-period", self.limits["period"])
            asked = given["--cpu-quota"]
            self.limits["quota"] = "max" if asked == "-1" else str(int(asked) + 20)
            text = f"{self.limits['quota']} {self.limits['period']}\n"
            (self.group(argv[-1]) / "cpu.max").write_text(text, encoding="utf-8")
        return ""

    def _end(self, name: str) -> str:
        self.up[name] = False
        if name == "hb-asp-trace":
            text = f"  Discarded events: {self.discarded}\n"
            (self.run_dir / "lttng-list.txt").write_text(text, encoding="utf-8")
        return name

    def _inspect(self, argv: list[str]) -> str:
        if argv[-2] == "{{.State.Pid}}":
            return str(self.pid(argv[-1]))
        if argv[-2] == "{{.State.ExitCode}}":
            return str(self.exit_codes.get(argv[-1], 0))
        return f"id-of-{argv[-1]}"

    def _run(self, argv: list[str]) -> str:
        if self.converts:
            (self.run_dir / Path(argv[-1]).name).write_text("{}\n", encoding="utf-8")
        return ""

    def _remove(self, argv: list[str]) -> str:
        for name in argv[3:]:
            del self.up[name]
        return ""

    def __call__(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
        argv = list(argv)
        self.calls.append(argv)
        if self.hangs and argv[1] == self.hangs[0] and argv[-1] == self.hangs[1]:
            raise subprocess.TimeoutExpired(argv, timeout)
        converting = argv[:2] == ["docker", "run"] and "-d" not in argv
        answers: list[tuple[list[str], Any]] = [
            (["docker", "ps", "--all"], lambda a: "\n".join(sorted(self.up))),
            (["docker", "ps"], lambda a: "\n".join(n for n, up in self.up.items() if up)),
            (["docker", "inspect"], self._inspect),
            (["docker", "run", "-d"], self._start),
            (["docker", "run"], self._run),
            (["docker", "kill"], lambda a: self._end(a[-1])),
            (["docker", "wait"], lambda a: str(self.exit_codes.get(a[-1], 0))),
            (["docker", "rm"], self._remove),
            (["docker", "update"], self._update),
            (["docker", "logs"], lambda a: f"said by {a[-1]}"),
            (["docker", "image"], lambda a: "sha256:feed"),
            (["git"], lambda a: "0123abc"),
        ]
        answer = next(f for words, f in answers if argv[: len(words)] == words)
        code = self.converter_exit if converting else 0
        return subprocess.CompletedProcess(argv, code, answer(argv) + "\n", "")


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
        lambda pid: os.SCHED_FIFO if pid == docker.pid("hb-asp-worker") else os.SCHED_OTHER,
    )
    return context, docker


def started(tmp_path: Path, **fake: Any) -> tuple[Any, FakeDocker]:
    c, docker = ctx(tmp_path, **fake)
    TIP.verb_start(c, [])
    return c, docker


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
    assert conv[-3:] == [
        "/hb/ctf2jsonl.py",
        "/hb-run/ctf/arm-stop-chain",
        "/hb-run/ros2.jsonl.part",
    ]
    assert [f.name for f in c.run_dir.glob("ros2.jsonl*")] == ["ros2.jsonl"]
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
    c, _ = started(tmp_path, converts=False)  # the fake converter exits 0 and writes no file
    with pytest.raises(TIP.VerbError, match="converter exit 0"):
        TIP.verb_stop(c, [])


NAMES = ["hb-asp-camera", "hb-asp-decision", "hb-asp-detector", "hb-asp-trace"]


@pytest.mark.parametrize("name", NAMES)
def test_stop_refuses_a_deployment_that_did_not_live_until_then(tmp_path: Path, name: str) -> None:
    """A node that dies in the window leaves enough items to pass a contract: only stop sees it."""
    c, docker = started(tmp_path / "ended", exit_codes={name: 137})
    docker.up[name] = False
    with pytest.raises(TIP.VerbError, match=f"before stop: .*'{name}': 'exit code 137'"):
        TIP.verb_stop(c, [])
    assert docker.up == {}
    assert docker.ran("docker", "kill") == []  # found before anything was interrupted
    assert TIP.verb_collect(c, [])["files"] == []
    c, docker = started(tmp_path / "gone")
    del docker.up[name]
    with pytest.raises(TIP.VerbError, match=f"before stop: .*'{name}': 'gone'"):
        TIP.verb_stop(c, [])
    assert docker.up == {}


def test_stop_refuses_when_nothing_of_the_deployment_is_left(tmp_path: Path) -> None:
    c, docker = started(tmp_path)
    docker.up.clear()
    with pytest.raises(TIP.VerbError, match="'hb-asp-trace': 'gone'"):
        TIP.verb_stop(c, [])


def test_a_trace_without_a_session_listing_is_refused(tmp_path: Path) -> None:
    """Whoever ended the session: a trace nobody counted the losses of is not whole."""
    c, _ = ctx(tmp_path)
    (c.run_dir / "ctf" / "arm-stop-chain").mkdir(parents=True)
    with pytest.raises(TIP.VerbError, match="not whole: discarded events None"):
        TIP.verb_stop(c, [])


@pytest.mark.parametrize(
    "hangs",
    [
        ("wait", "hb-asp-detector"),
        ("kill", "hb-asp-decision"),
        ("wait", "hb-asp-trace"),
        ("logs", "hb-asp-camera"),
        ("logs", "hb-asp-worker"),
    ],
    ids=" ".join,
)
def test_whatever_fails_while_stopping_every_container_is_removed(
    tmp_path: Path, hangs: tuple[str, str]
) -> None:
    c, docker = started(tmp_path)
    TIP.verb_inject(c, ["decision", "rt-neighbour"])
    docker.hangs = hangs
    with pytest.raises(TIP.VerbError, match=f"TimeoutExpired: .*{hangs[1]}"):
        TIP.verb_stop(c, [])
    assert docker.up == {}


@pytest.mark.parametrize(
    "fault",
    [
        {"discarded": "3"},
        {"exit_codes": {"hb-asp-detector": 139}},
        {"converter_exit": 1},  # it wrote part of the file before it failed
        {"hangs": ("wait", "hb-asp-camera")},
    ],
    ids=lambda fault: next(iter(fault)),
)
def test_a_refused_trace_stays_refused_until_the_next_start(
    tmp_path: Path, fault: dict[str, Any]
) -> None:
    c, docker = started(tmp_path, **fault)
    said = []
    for _ in range(3):
        with pytest.raises(TIP.VerbError) as caught:
            TIP.verb_stop(c, [])
        said.append(str(caught.value))
        assert TIP.verb_collect(c, [])["files"] == []
        docker.discarded, docker.exit_codes, docker.converter_exit, docker.hangs = "0", {}, 0, ()
    assert said[0]
    assert len(set(said)) == 1
    TIP.verb_reset(c, [])
    with pytest.raises(TIP.VerbError):
        TIP.verb_stop(c, [])  # reset removes containers; it does not make the trace good
    shutil.rmtree(c.run_dir / "ctf")
    TIP.verb_start(c, [])
    assert TIP.verb_stop(c, [])["converted"] is True
    assert TIP.verb_stop(c, [])["note"] == "already converted"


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


# causes, controls and loads


def test_the_quota_binds_every_item_builds_no_queue_and_sweeps_every_phase() -> None:
    """The arithmetic the profile states: under the detector's 2 ms per item, over its average
    demand, and (``cut``) with a period that does not divide the camera's 100 ms."""
    for budget, period in TIP.QUOTA_US.values():
        assert 1000 <= budget < 2000
        assert budget / period > 2 * (2000 / 100_000)
    assert 100_000 % TIP.QUOTA_US["cut"][1] != 0


def test_the_quota_is_set_lifted_by_its_control_put_back_and_reverted(tmp_path: Path) -> None:
    c, docker = started(tmp_path)

    def limit() -> str:
        return str(TIP.verb_status(c, [])["state"]["detector.cpu.max"])

    assert limit() == "max 100000"
    for args, budget, period in (
        (["detector", "cpu-quota"], "1000", "17000"),
        (["detector", "cpu-quota", "cut"], "1000", "17000"),
        (["detector", "cpu-quota", "slight"], "1000", "3000"),
    ):
        observed = TIP.verb_inject(c, args)["observed"]
        limits = ["--cpu-period", period, "--cpu-quota", budget]
        assert docker.ran("docker", "update")[-1][2:] == [*limits, "hb-asp-detector"]
        assert observed == {"detector.cpu.max": f"1020 {period}"}
    assert TIP.verb_apply(c, ["detector-cpu-restore"])["observed"]["detector.cpu.max"][:3] == "max"
    TIP.verb_revert(c, ["detector-cpu-restore"])
    assert limit() == "1020 3000"  # the level that was planted, not the default one
    TIP.verb_revert(c, ["detector", "cpu-quota"])
    assert limit() == "max 3000"
    TIP.verb_revert(c, ["detector-cpu-restore"])  # nothing planted any more: nothing put back
    assert limit() == "max 3000"


def test_a_quota_that_is_not_in_force_is_an_error(tmp_path: Path) -> None:
    c, _ = started(tmp_path, ignores_updates=True)
    with pytest.raises(TIP.VerbError, match="quota cut is not in force: cpu.max is 'max 100000'"):
        TIP.verb_inject(c, ["detector", "cpu-quota"])


def test_the_worker_runs_on_the_decision_cpu_and_the_control_moves_the_node(
    tmp_path: Path,
) -> None:
    c, docker = started(tmp_path)
    planted = TIP.verb_inject(c, ["decision", "rt-neighbour"])["observed"]
    assert planted == {"worker.policy": "SCHED_FIFO", "worker.cpus": "5"}
    worker = docker.named("worker")
    assert worker[worker.index("--cpuset-cpus") + 1] == "5"
    assert worker[worker.index("--ulimit") + 1] == "rtprio=1"
    assert worker[-4:] == ["/hb-scripts/rt_burst.py", "15", "37", "120"]
    assert "--cap-add" not in worker
    with pytest.raises(TIP.VerbError, match="already injected"):
        TIP.verb_inject(c, ["decision", "rt-neighbour"])
    moved = TIP.verb_apply(c, ["isolate-decision"])["observed"]
    kernel = docker.group("hb-asp-decision") / "cpuset.cpus.effective"
    assert moved == {"decision.cpus": "3"}  # another core: neither CPU 5 nor its sibling 4
    assert kernel.read_text(encoding="utf-8").strip() == "3"
    assert "hb-asp-worker" in TIP.containers(c)  # the cause stays
    assert TIP.verb_revert(c, ["isolate-decision"])["observed"] == {"decision.cpus": "5"}
    assert kernel.read_text(encoding="utf-8").strip() == "5"  # by the kernel, not the verb's word
    assert not any("hb-asp-worker" in u for u in docker.ran("docker", "update"))
    TIP.verb_revert(c, ["decision", "rt-neighbour"])
    assert "hb-asp-worker" not in docker.up


def test_a_worker_that_ended_early_is_an_error_but_is_removed(tmp_path: Path) -> None:
    """Otherwise a control would be credited with what the cause's own end did."""
    c, docker = started(tmp_path)
    TIP.verb_inject(c, ["decision", "rt-neighbour"])
    docker.up["hb-asp-worker"] = False
    with pytest.raises(TIP.VerbError, match="no longer running"):
        TIP.verb_revert(c, ["decision", "rt-neighbour"])
    assert "hb-asp-worker" not in docker.up


def test_a_worker_that_does_not_come_up_is_an_error(tmp_path: Path) -> None:
    c, _ = started(tmp_path / "a", dies="hb-asp-worker")
    with pytest.raises(TIP.VerbError, match="the worker ended: said by hb-asp-worker"):
        TIP.verb_inject(c, ["decision", "rt-neighbour"])
    c, _ = started(tmp_path / "b")
    with pytest.raises(TIP.VerbError, match="timed out waiting for the worker's real-time policy"):
        TIP.verb_inject(
            replace(c, policy=lambda _pid: os.SCHED_OTHER), ["decision", "rt-neighbour"]
        )


def test_a_load_runs_in_its_own_container_and_shows_its_cpu_use(tmp_path: Path) -> None:
    c, docker = started(tmp_path)
    TIP.verb_load(c, ["cpu", "low"])
    assert docker.named("load-cpu-low")[-1] == "1"
    TIP.verb_load(c, ["cpu", "high"])
    assert docker.named("load-cpu-high")[-1] == str(os.cpu_count())
    status = TIP.verb_status(c, [])
    assert status["running"] is True
    assert status["state"]["loads"] == [
        {"unit": "hb-asp-load-cpu-high", "kind": "cpu", "level": "high", "cpu_usage_ns": 7_000_000}
    ]
    TIP.verb_load(c, ["cpu", "idle"])
    assert TIP.verb_status(c, [])["state"]["loads"] == []
    TIP.verb_load(c, ["cpu", "low"])
    TIP.verb_stop(c, [])
    assert docker.up == {}


def test_status_reports_the_counters_the_fixture_judges_effects_by(tmp_path: Path) -> None:
    c, _ = started(tmp_path)
    TIP.verb_inject(c, ["decision", "rt-neighbour"])
    found = TIP.verb_status(c, [])["parts"]
    assert found == {
        "detector": {"nr_periods": 9, "nr_throttled": 4, "throttled_usec": 300},
        "decision": {"wait_us": 5000},
        "worker": {"cpu_usage_us": 7000},
    }
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    for injection in fixture.spec["injections"]:
        assert injection["effect"]["counter"] in found[injection["effect"]["part"]]


def test_every_hop_has_a_component_and_the_consumer_owns_the_transport_hop() -> None:
    chain = load(PROFILE / "chain.yaml", expect="chain").data
    assert {h["id"]: h["component"] for h in chain["hops"]} == {
        "camera-compute": "camera",
        "frames": "detector",
        "detector-compute": "detector",
        "detections": "decision",
        "sampling-wait": "decision",
        "decision-compute": "decision",
    }


@pytest.mark.parametrize(
    ("verb", "args"),
    [
        ("inject", ["detector", "cpu-quota", "deep"]),
        ("inject", ["camera", "cpu-quota"]),
        ("inject", []),
        ("apply", ["detector"]),
        ("revert", ["decision"]),
        ("load", ["cpu"]),
        ("load", ["cpu", "extreme"]),
        ("load", ["mem", "low"]),
        ("load", ["cpu", "low", "x"]),
    ],
)
def test_unknown_actions_are_refused(tmp_path: Path, verb: str, args: list[str]) -> None:
    c, _ = started(tmp_path)
    with pytest.raises(TIP.VerbError, match=f"usage: {verb}"):
        TIP.HANDLERS[verb](c, args)


@pytest.mark.parametrize("verb", ["inject", "apply", "revert"])
def test_causes_and_controls_need_a_running_target(tmp_path: Path, verb: str) -> None:
    c, _ = ctx(tmp_path)
    with pytest.raises(TIP.VerbError, match="not running"):
        TIP.HANDLERS[verb](c, ["detector", "cpu-quota"])


def test_the_burst_worker_refuses_to_take_a_cpu_for_good() -> None:
    assert BURST.refusal(15, 37, 120, 1) is None
    assert "more than half" in BURST.refusal(19, 37, 120, 1)
    assert "more than half" in BURST.refusal(0, 37, 120, 1)
    assert "life" in BURST.refusal(15, 37, 301, 1)
    assert "2 CPUs" in BURST.refusal(15, 37, 120, 2)
    assert BURST.main(["15", "37"]) == 2
    busy, period, life = map(int, TIP.WORKER_BURST)
    assert BURST.refusal(busy, period, life, 1) is None
    assert busy / period < 0.5
    assert 100 % period and period % 5


def test_a_control_that_does_not_move_the_node_is_an_error(tmp_path: Path) -> None:
    c, docker = started(tmp_path)
    docker.ignores_updates = True
    with pytest.raises(TIP.VerbError, match="on CPUs 5, not on 3"):
        TIP.verb_apply(c, ["isolate-decision"])
    docker.ignores_updates = False
    TIP.verb_apply(c, ["isolate-decision"])
    docker.ignores_updates = True
    with pytest.raises(TIP.VerbError, match="on CPUs 3, not on 5"):
        TIP.verb_revert(c, ["isolate-decision"])


def test_the_burst_worker_is_real_time_sleeps_between_bursts_and_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker's own loop on a fake clock that advances 0.1 ms at every reading."""
    busy_ms, period_ms, life_s = map(int, TIP.WORKER_BURST)
    now, slept = [0], []
    asked: list[tuple[int, int, int, int]] = []

    def clock() -> int:
        now[0] += 100_000
        assert now[0] < 2 * life_s * 10**9, "the worker does not end"
        return now[0]

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += round(seconds * 1e9)

    def set_policy(pid: int, policy: int, param: os.sched_param) -> None:
        asked.append((pid, policy, param.sched_priority, now[0]))

    system = SimpleNamespace(
        SCHED_FIFO=os.SCHED_FIFO,
        sched_param=os.sched_param,
        sched_getaffinity=lambda _pid: {5},
        sched_setscheduler=set_policy,
    )
    monkeypatch.setattr(BURST, "time", SimpleNamespace(monotonic_ns=clock, sleep=sleep))
    monkeypatch.setattr(BURST, "os", system)
    assert BURST.main(list(TIP.WORKER_BURST)) == 0
    assert asked == [(0, os.SCHED_FIFO, 1, 0)]  # once, itself, priority 1, before the first burst
    assert life_s <= now[0] / 1e9 <= life_s + 2 * period_ms / 1000
    assert len(slept) == pytest.approx(life_s * 1000 / period_ms, abs=1)
    assert min(slept) * 1000 == pytest.approx(period_ms - busy_ms, abs=0.5)
    assert 1 - sum(slept) / (now[0] / 1e9) == pytest.approx(busy_ms / period_ms, abs=0.01)
