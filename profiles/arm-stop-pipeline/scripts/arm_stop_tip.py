# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Target Interface Protocol verbs for the arm-stop-pipeline target (standard library only).

The target is a ROS 2 chain in its own container image (built from the target repository's
``docker/Dockerfile`` as ``arm-stop-pipeline:jazzy``). This profile acts on it from outside, as the
user, through ``docker``; the image, the target repository and the target's colcon install
(``$ARM_STOP_WS/install``, built by the target, never by this profile) are used as they are, the
last two mounted read-only.

Deployment: one container per node, so that each node has its own control group and can be given
its own CPU budget and CPUs. ``hb-asp-trace`` holds the tracing session, set up as the target's
launch file does (the same events and context fields), and owns the IPC, network and PID namespaces
that ``hb-asp-camera``, ``hb-asp-detector`` and ``hb-asp-decision`` join. The shared PID namespace
matters: trace events name their process by its id in the container, and two nodes with the same id
would be taken for one. Each node is its container's main process.

Placement, the same in every arm of every run: the decision node has one CPU to itself, the last
one this session may use. The camera and the detector may run on every CPU but that one and its
hardware sibling threads.

``stop`` interrupts the camera first and its consumers after it, so no item is cut short, then ends
the tracing session, removes every container and converts the trace with ``ctf2jsonl`` in a fresh
one. A trace that lost events is an error. Each verb prints one JSON object with ``status`` and
writes only into ``$HOPBOUND_RUN_DIR``. Periods: ``start [camera_ms] [decision_ms]``, else
``ARM_STOP_CAMERA_MS`` and ``ARM_STOP_DECISION_MS``, else 100 and 5, which the contract assumes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

PREFIX = "hb-asp-"
TRACE = f"{PREFIX}trace"
IMAGE = "arm-stop-pipeline:jazzy"
SESSION = "arm-stop-chain"
PROBE_FILE = "ros2.jsonl"
TRACE_DIR = "ctf"
READY_FILE = "trace-ready"
SESSION_FILE = "lttng-list.txt"
CONTAINERS_FILE = "containers.json"
HOME_DIR = "lttng-home"  # the nodes find the session daemon by its socket under HOME
CONVERTER = Path(__file__).resolve().parents[3] / "src" / "hopbound" / "instrument" / "ctf2jsonl.py"
DEFAULT_MS = (100, 5)
CALL_TIMEOUT_S = 60
CONVERT_TIMEOUT_S = 540
START_WAIT_S = 30.0
SETTLE_S = 2.0  # discovery between the nodes, before `start` returns
DRAIN_S = 0.5  # after the camera ends, for its last items to pass the chain
POLL_S = 0.1
VERBS = ("describe", "start", "stop", "status", "reset", "collect")
ABSENT = ("load", "stimulate", "inject", "revert", "apply")


@dataclass(frozen=True)
class Node:
    """One node of the chain: its container, its executable and its ROS name."""

    part: str
    executable: str
    ros_name: str

    @property
    def container(self) -> str:
        """The name of the node's container."""
        return PREFIX + self.part


# in chain order, which is also the order they are stopped in
CAMERA = Node("camera", "camera_node", "camera")
DETECTOR = Node("detector", "detector_node", "detector")
DECISION = Node("decision", "decision_node", "stop_decision")
CHAIN = (CAMERA, DETECTOR, DECISION)
DEPLOYED = (TRACE, *(n.container for n in CHAIN))
WORKSPACE_ENV = "ARM_STOP_WS"
WORKSPACE_DEFAULT = (".cache", "arm-stop-pipeline", "ws")  # under HOME, the target's default
# inside the containers: the run directory; the target repository and its install, read-only at the
# paths the target's own container uses (the install's setup scripts were built for /ws/install);
# the converter
RUN_MOUNT = "/hb-run"
TARGET_MOUNT = "/ws/src/arm-stop-pipeline"
INSTALL_MOUNT = "/ws/install"
CONVERTER_MOUNT = "/hb"
SETUP = f"set -e; source /opt/ros/jazzy/setup.bash; source {INSTALL_MOUNT}/setup.bash; "
TRACE_SCRIPT = (
    f"{SETUP}lttng-sessiond --daemonize; "
    f"ros2 trace start {SESSION} --path {RUN_MOUNT}/{TRACE_DIR} --ust 'ros2:*' "
    f"--context vpid vtid procname > {RUN_MOUNT}/trace.log 2>&1; "
    "trap 'true' INT TERM; "
    f"echo ready > {RUN_MOUNT}/{READY_FILE}; "
    "sleep infinity & wait $! || true; "
    f"lttng list {SESSION} > {RUN_MOUNT}/{SESSION_FILE}; "
    f"ros2 trace stop {SESSION} >> {RUN_MOUNT}/trace.log 2>&1"
)
# $1 the executable, $2 the ROS name, $3 the period in ms (absent for a node that has none)
NODE_SCRIPT = (
    f"{SETUP}exec {INSTALL_MOUNT}/arm_stop_chain/lib/arm_stop_chain/$1 "
    '--ros-args -r "__node:=$2" ${3:+-p "period_ms:=$3"}'
)

Call = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def call(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run a command (no shell) and capture its output."""
    return subprocess.run(  # noqa: S603 -- DEV-001
        list(argv), capture_output=True, text=True, timeout=timeout, check=False
    )


class VerbError(Exception):
    """A verb that cannot complete; reported as ``{"status": "error"}``."""


@dataclass(frozen=True)
class Context:
    """What a verb runs against: the run directory, the target repository, and what a test
    replaces (commands, time, the host's ``/proc`` and ``/sys``, its CPUs)."""

    run_dir: Path
    target: Path | None
    env: Mapping[str, str]
    call: Call = call
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    root: Path = Path("/")
    cpus: Callable[[], set[int]] = lambda: os.sched_getaffinity(0)

    @classmethod
    def from_environment(cls) -> Context:
        """The context the core gives a fixture script."""
        target = os.environ.get("ARM_STOP_PIPELINE")
        return cls(
            Path(os.environ["HOPBOUND_RUN_DIR"]),
            Path(target) if target else None,
            dict(os.environ),
        )

    def docker(
        self, *args: str, timeout: float = CALL_TIMEOUT_S
    ) -> subprocess.CompletedProcess[str]:
        """``docker <args>`` as the user."""
        return self.call(["docker", *args], timeout)  # noqa: S607 -- DEV-002

    def must(self, *args: str, timeout: float = CALL_TIMEOUT_S) -> str:
        """``docker <args>``, whose failure ends the verb; its output."""
        done = self.docker(*args, timeout=timeout)
        if done.returncode != 0:
            raise VerbError(f"docker {args[0]}: exit {done.returncode}: {done.stderr[-400:]}")
        return done.stdout.strip()

    def wait_for(self, holds: Callable[[], bool], what: str) -> None:
        """Poll until ``holds()``, at most START_WAIT_S."""
        deadline = self.clock() + START_WAIT_S
        while not holds():
            if self.clock() >= deadline:
                raise VerbError(f"timed out waiting for {what}")
            self.sleep(POLL_S)


def periods(args: Sequence[str], env: Mapping[str, str]) -> tuple[int, int]:
    """(camera_ms, decision_ms): from arguments, else the environment, else the defaults."""
    names = ("ARM_STOP_CAMERA_MS", "ARM_STOP_DECISION_MS")
    values = [args[i] if i < len(args) else env.get(names[i], str(DEFAULT_MS[i])) for i in (0, 1)]
    parsed = [int(v) for v in values]
    if any(v <= 0 for v in parsed):
        raise ValueError(f"periods must be positive integers (ms), got {values}")
    return parsed[0], parsed[1]


def install_dir(env: Mapping[str, str]) -> Path:
    """The target's colcon install, ``$ARM_STOP_WS/install`` (the target's default workspace)."""
    workspace = env.get(WORKSPACE_ENV)
    if workspace:
        return Path(workspace) / "install"
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    return home.joinpath(*WORKSPACE_DEFAULT, "install")


def containers(ctx: Context, *, stopped: bool = False) -> list[str]:
    """The names of this profile's containers that run (or, with ``stopped``, that exist)."""
    every = ("--all",) if stopped else ()
    listed = ctx.must("ps", *every, "--filter", f"name={PREFIX}", "--format", "{{.Names}}")
    return sorted(name for name in listed.split() if name.startswith(PREFIX))


def running(ctx: Context) -> bool:
    """True while the whole deployment runs."""
    return set(DEPLOYED) <= set(containers(ctx))


def pid_of(ctx: Context, container: str) -> int:
    """The host's id for a container's main process."""
    return int(ctx.must("inspect", "--format", "{{.State.Pid}}", container))


def proc(ctx: Context, pid: int, name: str) -> str:
    """One of the kernel's files on a process."""
    return (ctx.root / "proc" / str(pid) / name).read_text(encoding="utf-8").strip()


def cgroup(ctx: Context, container: str) -> str:
    """A container's control group, as the kernel names it."""
    return proc(ctx, pid_of(ctx, container), "cgroup").split("::", 1)[1]


def cgroup_file(ctx: Context, container: str, name: str) -> str:
    """One file of a container's control group."""
    path = ctx.root / "sys" / "fs" / "cgroup" / cgroup(ctx, container).lstrip("/") / name
    return path.read_text(encoding="utf-8").strip()


def cpu_set(text: str) -> set[int]:
    """The CPUs in a kernel list such as ``0-2,8``."""
    spans = [[int(x) for x in part.split("-")] for part in text.strip().split(",")]
    return {cpu for span in spans for cpu in range(span[0], span[-1] + 1)}


def cpu_list(cpus: set[int]) -> str:
    """A CPU set as ``docker`` takes it."""
    return ",".join(map(str, sorted(cpus)))


@dataclass(frozen=True)
class Placement:
    """Where the nodes run: the decision node's CPU, and the CPUs of everything else."""

    decision: int
    others: frozenset[int]

    def of(self, node: Node) -> str:
        """The CPUs of one node."""
        return cpu_list({self.decision} if node == DECISION else set(self.others))


def placement(ctx: Context) -> Placement:
    """The decision node's CPU is the last one; the others stay off it and off its siblings."""
    allowed = ctx.cpus()
    chosen = max(allowed)
    topology = ctx.root / f"sys/devices/system/cpu/cpu{chosen}/topology/thread_siblings_list"
    others = allowed - cpu_set(topology.read_text(encoding="utf-8")) - {chosen}
    if not others:
        raise VerbError("the deployment needs a second CPU core")
    return Placement(chosen, frozenset(others))


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _uid_gid() -> str:
    return f"{os.getuid()}:{os.getgid()}"


def identities(ctx: Context) -> dict[str, dict[str, str]]:
    """Each container of the deployment: its id and its control group."""
    return {
        name: {
            "id": ctx.must("inspect", "--format", "{{.Id}}", name),
            "cgroup": cgroup(ctx, name),
        }
        for name in DEPLOYED
    }


def verb_describe(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Target identity, image, middleware block and the periods ``start`` would use."""
    head = None
    if ctx.target is not None:
        done = ctx.call(["git", "-C", str(ctx.target), "rev-parse", "HEAD"], CALL_TIMEOUT_S)  # noqa: S607 -- DEV-002
        head = done.stdout.strip() if done.returncode == 0 else None
    image = ctx.docker("image", "inspect", "--format", "{{.Id}}", IMAGE)
    dockerfile = ctx.target / "docker" / "Dockerfile" if ctx.target else None
    base = None
    if dockerfile is not None and dockerfile.is_file():
        base = next(
            (
                line.split(None, 1)[1].strip()
                for line in dockerfile.read_text(encoding="utf-8").splitlines()
                if line.startswith("FROM ")
            ),
            None,
        )
    camera_ms, decision_ms = periods(args, ctx.env)
    placed = placement(ctx)
    return {
        "status": "ok",
        "target": {"name": "arm-stop-pipeline", "version": head or "unknown"},
        "integration_level": "black-box",
        "verbs": list(VERBS),
        "environment": {
            "target_head": head,
            "image": IMAGE,
            "image_id": image.stdout.strip() if image.returncode == 0 else None,
            "base_image": base,
            "install": str(install_dir(ctx.env)),
            "middleware": {
                "distro": "jazzy",
                "rmw": "rmw_fastrtps_cpp",
                "executor": {node.ros_name: "SingleThreadedExecutor" for node in CHAIN},
                "processes": {node.ros_name: node.executable for node in CHAIN},
                "timers": "wall",
                "tracing": "ust",
            },
            "camera_ms": camera_ms,
            "decision_ms": decision_ms,
            "online_cpus": os.cpu_count(),
            "placement": {node.part: placed.of(node) for node in CHAIN},
            "containers": identities(ctx) if running(ctx) else {},
            "declared_absent_verbs": list(ABSENT),
        },
    }


def common_options(ctx: Context, target: Path) -> list[str]:
    """What every container of the deployment is started with: rights, identity, environment and
    mounts, as in the target's own container."""
    run_dir = ctx.run_dir.resolve()
    return [
        *("--cap-add", "SYS_NICE", "--ulimit", "rtprio=99", "--ulimit", "memlock=-1"),
        *("-u", _uid_gid(), "-e", f"HOME={RUN_MOUNT}/{HOME_DIR}"),
        *("-e", "ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST", "-e", "ROS_DOMAIN_ID=42"),
        *("-v", f"{target.resolve()}:{TARGET_MOUNT}:ro"),
        *("-v", f"{install_dir(ctx.env).resolve()}:{INSTALL_MOUNT}:ro"),
        *("-v", f"{run_dir}:{RUN_MOUNT}", "-w", RUN_MOUNT),
    ]


def start_trace(ctx: Context, common: Sequence[str]) -> None:
    """The container that owns the shared namespaces; return once the session records."""
    owns = ("--init", "--ipc", "shareable", "--shm-size=1g")
    run = ("run", "-d", "--name", TRACE, *owns, *common, IMAGE, "bash", "-c", TRACE_SCRIPT)
    ctx.must(*run)

    def ready() -> bool:
        if TRACE not in containers(ctx):
            raise VerbError(f"the tracing session did not start: {logs(ctx, TRACE)[-400:]}")
        return (ctx.run_dir / READY_FILE).exists()

    ctx.wait_for(ready, "the tracing session")


def start_node(ctx: Context, node: Node, common: Sequence[str], period: Sequence[str]) -> None:
    """One node in its own container, on its CPUs, in the trace container's namespaces."""
    joins = [x for kind in ("ipc", "network", "pid") for x in (f"--{kind}", f"container:{TRACE}")]
    placed = ("--cpuset-cpus", placement(ctx).of(node))
    script = ("bash", "-c", NODE_SCRIPT, "node", node.executable, node.ros_name, *period)
    ctx.must("run", "-d", "--name", node.container, *joins, *placed, *common, IMAGE, *script)


def is_the_node(ctx: Context, node: Node) -> bool:
    """True once the container's main process is the node itself, no longer its shell."""
    if node.container not in containers(ctx):
        raise VerbError(f"{node.container} ended: {logs(ctx, node.container)[-400:]}")
    return proc(ctx, pid_of(ctx, node.container), "comm") == node.executable


def verb_start(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Start the tracing session, then the nodes, consumers first; idempotent."""
    camera_ms, decision_ms = periods(args, ctx.env)
    if running(ctx):
        return {"status": "ok", "state": {"running": True}, "note": "already running"}
    if ctx.target is None:
        return {"status": "error", "error": "ARM_STOP_PIPELINE (the target repository) is not set"}
    left = containers(ctx, stopped=True)
    if left:
        raise VerbError(f"left by an earlier run: {', '.join(left)}; run reset first")
    for name in (TRACE_DIR, HOME_DIR):  # of an earlier start in the same run directory
        shutil.rmtree(ctx.run_dir / name, ignore_errors=True)
        (ctx.run_dir / name).mkdir(parents=True)
    for name in (PROBE_FILE, READY_FILE, SESSION_FILE):
        (ctx.run_dir / name).unlink(missing_ok=True)
    common = common_options(ctx, ctx.target)
    start_trace(ctx, common)
    period = {CAMERA: (str(camera_ms),), DECISION: (str(decision_ms),)}
    for node in reversed(CHAIN):
        start_node(ctx, node, common, period.get(node, ()))
    ctx.wait_for(lambda: all(is_the_node(ctx, node) for node in CHAIN), "the nodes to run")
    ctx.sleep(SETTLE_S)
    found = json.dumps(identities(ctx), indent=1, sort_keys=True)
    (ctx.run_dir / CONTAINERS_FILE).write_text(found + "\n", encoding="utf-8")
    return {
        "status": "ok",
        "state": {"running": True},
        "camera_ms": camera_ms,
        "decision_ms": decision_ms,
    }


def convert(ctx: Context) -> dict[str, Any]:
    """Convert the run's trace to the probe file in a fresh container."""
    run_dir = ctx.run_dir.resolve()
    trace = run_dir / TRACE_DIR / SESSION
    if not trace.is_dir():
        return {"status": "ok", "converted": False, "note": "no trace in this run directory"}
    probe = run_dir / PROBE_FILE
    if probe.is_file():
        return {"status": "ok", "converted": False, "note": "already converted"}
    done = ctx.docker(
        "run",
        "--rm",
        "-u",
        _uid_gid(),
        "-v",
        f"{run_dir}:{RUN_MOUNT}",
        "-v",
        f"{CONVERTER.parent}:{CONVERTER_MOUNT}:ro",
        "-w",
        RUN_MOUNT,
        IMAGE,
        "python3",
        f"{CONVERTER_MOUNT}/{CONVERTER.name}",
        f"{RUN_MOUNT}/{TRACE_DIR}/{SESSION}",
        f"{RUN_MOUNT}/{PROBE_FILE}",
        timeout=CONVERT_TIMEOUT_S,
    )
    (run_dir / "ctf2jsonl.log").write_text(done.stdout + done.stderr, encoding="utf-8")
    if done.returncode != 0 or not probe.is_file():
        return {
            "status": "error",
            "error": f"converter exit {done.returncode}: {done.stderr[-400:]}",
        }
    return {"status": "ok", "converted": True}


def logs(ctx: Context, container: str) -> str:
    """What a container printed."""
    done = ctx.docker("logs", container)
    return done.stdout + done.stderr


def interrupt(ctx: Context, container: str) -> int:
    """SIGINT to a container's main process; its exit code once it has ended."""
    ctx.must("kill", "--signal", "INT", container)
    return int(ctx.must("wait", container))


def remove_all(ctx: Context) -> list[str]:
    """Remove every container of this profile, keeping what each printed."""
    found = containers(ctx, stopped=True)
    for name in found:
        (ctx.run_dir / f"{name}.log").write_text(logs(ctx, name), encoding="utf-8")
    if found:
        ctx.must("rm", "-f", *found)
    shutil.rmtree(ctx.run_dir / HOME_DIR, ignore_errors=True)
    return found


def lost_events(ctx: Context) -> int | None:
    """Events the tracing session discarded, by its own count; None when it left no listing."""
    path = ctx.run_dir / SESSION_FILE
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    counts = re.findall(r"Discarded events: (\d+)", text)
    return sum(map(int, counts)) if counts else None


def verb_stop(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """End the nodes, then the session, remove the containers, then convert; idempotent."""
    del args
    up = containers(ctx)
    ended = {}
    for node in CHAIN:
        if node.container in up:
            ended[node.container] = interrupt(ctx, node.container)
            ctx.sleep(DRAIN_S if node == CAMERA else 0)
    if TRACE in up:
        ended[TRACE] = interrupt(ctx, TRACE)
    remove_all(ctx)
    failed = {name: code for name, code in ended.items() if code != 0}
    if failed:
        raise VerbError(f"ended with an error: {failed}")
    if TRACE in ended and lost_events(ctx) != 0:
        raise VerbError(f"the trace is not whole: discarded events {lost_events(ctx)}")
    return {**convert(ctx), "state": {"running": False}}


def verb_status(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Whether the deployment runs, and which of its containers do."""
    del args
    up = running(ctx)
    return {"status": "ok", "running": up, "state": {"running": up, "containers": containers(ctx)}}


def verb_reset(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Remove every container named for this profile (running or not)."""
    del args
    return {"status": "ok", "removed": remove_all(ctx), "state": {"running": running(ctx)}}


def verb_collect(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """The probe file and its checksum."""
    del args
    path = ctx.run_dir / PROBE_FILE
    files = [{"path": PROBE_FILE, "sha256": _sha256(path)}] if path.is_file() else []
    return {"status": "ok", "files": files}


HANDLERS: Mapping[str, Callable[[Context, Sequence[str]], dict[str, Any]]] = MappingProxyType(
    {
        "describe": verb_describe,
        "start": verb_start,
        "stop": verb_stop,
        "status": verb_status,
        "reset": verb_reset,
        "collect": verb_collect,
    }
)


def main(verb: str, args: Sequence[str], ctx: Context | None = None) -> int:
    """Run one verb; print its JSON result; exit 0 only on ``status: ok``."""
    try:
        result = HANDLERS[verb](ctx or Context.from_environment(), args)
    except VerbError as exc:
        result = {"status": "error", "error": str(exc)}
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        result = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
