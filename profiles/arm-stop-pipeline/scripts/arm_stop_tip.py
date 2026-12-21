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

Two causes can be planted, each with a control that acts while the cause stays in place:

``detector cpu-quota [cut|slight]``: a CPU quota on the detector's container. The detector works
2 ms per item, one item every 100 ms. ``cut`` allows 1 ms in every 17 ms: less than one item needs,
so items are stopped part-way, yet three times the average demand, so no queue builds. The period
does not divide the camera's: were it a divisor, every item of a run would meet the quota's refill
at the same phase, and the delay would differ from one start to the next. ``slight`` allows 1 ms
in every 3 ms: items are stopped too, but each stop is shorter than the contract's margin. Docker
rounds the budget up (1.02 ms). ``detector-cpu-restore`` lifts the quota.

``decision rt-neighbour``: a worker with the real-time policy SCHED_FIFO, at the lowest priority,
on the decision node's CPU, busy 15 ms in every 37 ms; it ends by itself after two minutes. The node
must wait for each burst to end. Ordinary busy workers are too weak a cause: the node sleeps most of
the time and gets the CPU as soon as it wakes. 37 ms divides neither node's period, and 41 % is
below the share the kernel lets real-time tasks take. Only the worker's scheduling is set, never the
target's. ``isolate-decision`` moves the node to a CPU of another core; the worker keeps running.

The load ``cpu`` is a container of busy shell loops, one (``low``) or one per CPU (``high``).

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
STATE_FILE = "arm-stop-state.json"
DEPLOYMENT_FILE = "arm-stop-deployment.json"  # what was started, or why stop refused its trace
PART_FILE = f"{PROBE_FILE}.part"  # a conversion that is not complete
WORKER = f"{PREFIX}worker"  # the real-time neighbour
WORKER_BURST = ("15", "37", "120")  # busy ms, period ms, life s
LOAD = f"{PREFIX}load-"
LOAD_LIFE_S = 900
QUOTA_US = MappingProxyType({"cut": (1000, 17000), "slight": (1000, 3000)})  # budget, period
LIFTED = "none"  # the quota level of a detector without one
THROTTLE_COUNTERS = ("nr_periods", "nr_throttled", "throttled_usec")
VERBS = (
    "describe",
    "start",
    "stop",
    "status",
    "reset",
    "load",
    "inject",
    "revert",
    "apply",
    "collect",
)
ABSENT = ("stimulate",)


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
SCRIPTS_MOUNT = "/hb-scripts"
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
LOAD_SCRIPT = 'for _ in $(seq "$1"); do while :; do :; done & done; wait'  # $1 busy loops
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


FAILURES = (VerbError, OSError, ValueError, KeyError, subprocess.TimeoutExpired)


def said(exc: BaseException) -> str:
    """A failure in words."""
    return str(exc) if isinstance(exc, VerbError) else f"{type(exc).__name__}: {exc}"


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
    policy: Callable[[int], int] = os.sched_getscheduler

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

    @property
    def isolated(self) -> int:
        """A CPU on another core than the decision node's own."""
        return max(self.others)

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
            "isolated_cpu": placed.isolated,
            "quotas_us": {level: list(limit) for level, limit in QUOTA_US.items()},
            "worker_burst": dict(
                zip(("busy_ms", "period_ms", "life_s"), WORKER_BURST, strict=True)
            ),
            "containers": identities(ctx) if running(ctx) else {},
            "declared_absent_verbs": list(ABSENT),
        },
    }


def read_json(ctx: Context, name: str) -> dict[str, Any]:
    """What the verbs keep in a file of the run directory; empty when there is none."""
    path = ctx.run_dir / name
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    return data if isinstance(data, dict) else {}


def write_json(ctx: Context, name: str, data: Mapping[str, Any]) -> None:
    """Keep it for the next verb."""
    text = json.dumps(dict(data), sort_keys=True) + "\n"
    (ctx.run_dir / name).write_text(text, encoding="utf-8")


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
    for name in (PROBE_FILE, PART_FILE, READY_FILE, SESSION_FILE, STATE_FILE):
        (ctx.run_dir / name).unlink(missing_ok=True)
    write_json(ctx, DEPLOYMENT_FILE, {"started": list(DEPLOYED)})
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
    """Convert the run's trace to the probe file in a fresh container. The file gets its name only
    once it is complete."""
    run_dir = ctx.run_dir.resolve()
    trace = run_dir / TRACE_DIR / SESSION
    if not trace.is_dir():
        return {"status": "ok", "converted": False, "note": "no trace in this run directory"}
    probe = run_dir / PROBE_FILE
    if probe.is_file():
        return {"status": "ok", "converted": False, "note": "already converted"}
    part = run_dir / PART_FILE
    part.unlink(missing_ok=True)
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
        f"{RUN_MOUNT}/{PART_FILE}",
        timeout=CONVERT_TIMEOUT_S,
    )
    (run_dir / "ctf2jsonl.log").write_text(done.stdout + done.stderr, encoding="utf-8")
    if done.returncode != 0 or not part.is_file():
        raise VerbError(f"converter exit {done.returncode}: {done.stderr[-400:]}")
    part.replace(probe)
    return {"status": "ok", "converted": True}


def logs(ctx: Context, container: str) -> str:
    """What a container printed."""
    done = ctx.docker("logs", container)
    return done.stdout + done.stderr


def interrupt(ctx: Context, container: str) -> int:
    """SIGINT to a container's main process; its exit code once it has ended."""
    ctx.must("kill", "--signal", "INT", container)
    return int(ctx.must("wait", container))


def remove(ctx: Context, names: Sequence[str]) -> None:
    """Remove containers, keeping what each printed; removed even if that cannot be read."""
    try:
        for name in names:
            (ctx.run_dir / f"{name}.log").write_text(logs(ctx, name), encoding="utf-8")
    finally:
        if names:
            ctx.must("rm", "-f", *names)


def remove_all(ctx: Context) -> list[str]:
    """Remove every container of this profile."""
    found = containers(ctx, stopped=True)
    remove(ctx, found)
    shutil.rmtree(ctx.run_dir / HOME_DIR, ignore_errors=True)
    return found


def lost_events(ctx: Context) -> int | None:
    """Events the tracing session discarded, by its own count; None when it left no listing."""
    path = ctx.run_dir / SESSION_FILE
    text = path.read_text(encoding="utf-8") if path.is_file() else ""
    counts = re.findall(r"Discarded events: (\d+)", text)
    return sum(map(int, counts)) if counts else None


def dead(ctx: Context, started: Sequence[str]) -> dict[str, str]:
    """The containers of the deployment that no longer run, each with how it ended. Those that
    exist belong to it whichever run directory started them."""
    up, present = containers(ctx), containers(ctx, stopped=True)
    code = ("inspect", "--format", "{{.State.ExitCode}}")
    return {
        name: f"exit code {ctx.must(*code, name)}" if name in present else "gone"
        for name in DEPLOYED
        if name not in up and (name in started or name in present)
    }


def wind_down(ctx: Context) -> None:
    """End every load and cause, the nodes in chain order, then the session. Refuse a trace that
    was refused before, and one whose deployment did not live until now."""
    record = read_json(ctx, DEPLOYMENT_FILE)
    if "refused" in record:
        raise VerbError(record["refused"])
    ended_early = dead(ctx, record.get("started", ()))
    if ended_early:
        raise VerbError(f"the deployment ended before stop: {ended_early}")
    remove(ctx, [n for n in containers(ctx) if n not in DEPLOYED])
    up = containers(ctx)
    ended = {}
    for node in CHAIN:
        if node.container in up:
            ended[node.container] = interrupt(ctx, node.container)
            ctx.sleep(DRAIN_S if node == CAMERA else 0)
    if TRACE in up:
        ended[TRACE] = interrupt(ctx, TRACE)
    failed = {name: code for name, code in ended.items() if code != 0}
    if failed:
        raise VerbError(f"ended with an error: {failed}")
    session = TRACE in up or (ctx.run_dir / TRACE_DIR / SESSION).is_dir()
    if session and lost_events(ctx) != 0:
        raise VerbError(f"the trace is not whole: discarded events {lost_events(ctx)}")


def verb_stop(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """End the deployment and convert its trace; idempotent. Whatever fails, every container is
    removed first. A trace refused once stays refused until the next ``start``."""
    del args
    errors: list[str] = []
    result: dict[str, Any] = {}
    for step in (wind_down, remove_all, convert):
        if step is convert and errors:
            break
        try:
            done = step(ctx)
        except FAILURES as exc:
            errors.append(said(exc))
        else:
            result = done if isinstance(done, dict) else {}
    if errors:
        write_json(ctx, DEPLOYMENT_FILE, {"refused": "; ".join(errors)})
        raise VerbError("; ".join(errors))
    (ctx.run_dir / DEPLOYMENT_FILE).unlink(missing_ok=True)
    return {**result, "state": {"running": False}}


def cpu_stat(ctx: Context, container: str) -> dict[str, int]:
    """The CPU counters of a container's control group."""
    lines = cgroup_file(ctx, container, "cpu.stat").splitlines()
    return {name: int(value) for name, value in (line.split() for line in lines)}


def parts(ctx: Context, up: Sequence[str]) -> dict[str, dict[str, int]]:
    """The kernel's counters: the detector's throttling, the time the decision node was ready but
    waited for a CPU, and the worker's CPU time while it is planted."""
    found: dict[str, dict[str, int]] = {}
    if DETECTOR.container in up:
        stat = cpu_stat(ctx, DETECTOR.container)
        found[DETECTOR.part] = {name: stat.get(name, 0) for name in THROTTLE_COUNTERS}
    if DECISION.container in up:
        waited_ns = proc(ctx, pid_of(ctx, DECISION.container), "schedstat").split()[1]
        found[DECISION.part] = {"wait_us": int(waited_ns) // 1000}
    if WORKER in up:
        found["worker"] = {"cpu_usage_us": cpu_stat(ctx, WORKER)["usage_usec"]}
    return found


def load_state(ctx: Context, container: str) -> dict[str, Any]:
    """One running load: its kind and level (from its name) and the CPU time it has used."""
    kind, level = container.removeprefix(LOAD).split("-")
    used = cpu_stat(ctx, container)["usage_usec"] * 1000
    return {"unit": container, "kind": kind, "level": level, "cpu_usage_ns": used}


def in_force(ctx: Context, up: Sequence[str]) -> dict[str, str]:
    """The limits a cause or a control changes, as the kernel has them."""
    limits = ((DETECTOR, "cpu.max"), (DECISION, "cpuset.cpus.effective"))
    return {
        f"{node.part}.{name}": cgroup_file(ctx, node.container, name)
        for node, name in limits
        if node.container in up
    }


def verb_status(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Whether the deployment runs, the limits in force, each load's CPU use, and the kernel's
    counters."""
    del args
    up = containers(ctx)
    whole = set(DEPLOYED) <= set(up)
    state = {
        "running": whole,
        "containers": up,
        **in_force(ctx, up),
        "loads": [load_state(ctx, name) for name in up if name.startswith(LOAD)],
    }
    return {"status": "ok", "running": whole, "state": state, "parts": parts(ctx, up)}


def need_running(ctx: Context) -> None:
    """Refuse to act on a target that does not run."""
    if not running(ctx):
        raise VerbError("the target is not running")


def set_quota(ctx: Context, level: str) -> dict[str, str]:
    """Give the detector a quota, or none; return the limit the kernel has in force."""
    if level == LIFTED:
        ctx.must("update", "--cpu-quota", "-1", DETECTOR.container)
    else:
        budget, period = map(str, QUOTA_US[level])
        limit = ("--cpu-period", period, "--cpu-quota", budget)
        ctx.must("update", *limit, DETECTOR.container)
    now = cgroup_file(ctx, DETECTOR.container, "cpu.max")
    if (now.split()[0] == "max") != (level == LIFTED):
        raise VerbError(f"quota {level} is not in force: cpu.max is '{now}'")
    return {"detector.cpu.max": now}


def pin_decision(ctx: Context, cpu: int) -> dict[str, str]:
    """Move the decision node to one CPU; return where the kernel lets it run."""
    ctx.must("update", "--cpuset-cpus", str(cpu), DECISION.container)
    now = cgroup_file(ctx, DECISION.container, "cpuset.cpus.effective")
    if cpu_set(now) != {cpu}:
        raise VerbError(f"the decision node is on CPUs {now}, not on {cpu}")
    return {"decision.cpus": now}


def plant_worker(ctx: Context) -> dict[str, str]:
    """Start the real-time worker on the decision node's CPU; return once it has its policy."""
    if WORKER in containers(ctx, stopped=True):
        raise VerbError("decision rt-neighbour is already injected")
    cpu = placement(ctx).decision
    rights = ("-u", _uid_gid(), "--ulimit", "rtprio=1", "--cpuset-cpus", str(cpu))
    mount = ("-v", f"{Path(__file__).resolve().parent}:{SCRIPTS_MOUNT}:ro")
    program = ("python3", f"{SCRIPTS_MOUNT}/rt_burst.py", *WORKER_BURST)
    ctx.must("run", "-d", "--name", WORKER, *rights, *mount, IMAGE, *program)

    def real_time() -> bool:
        if WORKER not in containers(ctx):
            raise VerbError(f"the worker ended: {logs(ctx, WORKER)[-400:]}")
        return ctx.policy(pid_of(ctx, WORKER)) == os.SCHED_FIFO

    ctx.wait_for(real_time, "the worker's real-time policy")
    return {"worker.policy": "SCHED_FIFO", "worker.cpus": str(cpu)}


def remove_worker(ctx: Context) -> dict[str, str]:
    """End the worker. One that ended before this was not a cause for the whole window."""
    alive = WORKER in containers(ctx)
    remove(ctx, [n for n in containers(ctx, stopped=True) if n == WORKER])
    if not alive:
        raise VerbError("the worker was no longer running")
    return {"worker.policy": "gone"}


def verb_load(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """``load cpu <idle|low|high>``: busy loops in their own container."""
    loops = {"idle": 0, "low": 1, "high": os.cpu_count() or 1}
    if list(args[:1]) != ["cpu"] or args[1:2] == [] or args[1] not in loops or args[2:]:
        raise VerbError("usage: load cpu <idle|low|high>")
    level = args[1]
    remove(ctx, [n for n in containers(ctx, stopped=True) if n.startswith(LOAD)])
    if loops[level]:
        script = ("timeout", str(LOAD_LIFE_S), "bash", "-c", LOAD_SCRIPT, "load", str(loops[level]))
        name = f"{LOAD}cpu-{level}"
        ctx.must("run", "-d", "--init", "--name", name, "-u", _uid_gid(), IMAGE, *script)
    return {"status": "ok", "load": f"cpu:{level}"}


def verb_inject(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """``inject detector cpu-quota [cut|slight]`` or ``inject decision rt-neighbour``."""
    need_running(ctx)
    match list(args):
        case ["decision", "rt-neighbour"]:
            return {"status": "ok", "observed": plant_worker(ctx)}
        case ["detector", "cpu-quota", *rest] if not rest or rest in (["cut"], ["slight"]):
            level = rest[0] if rest else "cut"
            observed = set_quota(ctx, level)
            write_json(ctx, STATE_FILE, {"quota": level})
            return {"status": "ok", "observed": observed}
    raise VerbError("usage: inject detector cpu-quota [cut|slight] | inject decision rt-neighbour")


def verb_apply(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """``apply detector-cpu-restore``: lift the quota. ``apply isolate-decision``: move the node to
    a CPU of another core."""
    need_running(ctx)
    match list(args):
        case ["isolate-decision"]:
            return {"status": "ok", "observed": pin_decision(ctx, placement(ctx).isolated)}
        case ["detector-cpu-restore"]:
            return {"status": "ok", "observed": set_quota(ctx, LIFTED)}
    raise VerbError("usage: apply detector-cpu-restore | apply isolate-decision")


def verb_revert(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Undo a cause (``detector cpu-quota``, ``decision rt-neighbour``) or a control
    (``detector-cpu-restore`` puts the planted quota back, ``isolate-decision``)."""
    need_running(ctx)
    match list(args):
        case ["detector", "cpu-quota"]:
            write_json(ctx, STATE_FILE, {})
            observed = set_quota(ctx, LIFTED)
        case ["decision", "rt-neighbour"]:
            observed = remove_worker(ctx)
        case ["detector-cpu-restore"]:
            observed = set_quota(ctx, read_json(ctx, STATE_FILE).get("quota", LIFTED))
        case ["isolate-decision"]:
            observed = pin_decision(ctx, placement(ctx).decision)
        case _:
            raise VerbError(
                "usage: revert detector cpu-quota | revert decision rt-neighbour | "
                "revert detector-cpu-restore | revert isolate-decision"
            )
    return {"status": "ok", "observed": observed}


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
        "load": verb_load,
        "inject": verb_inject,
        "revert": verb_revert,
        "apply": verb_apply,
        "collect": verb_collect,
    }
)


def main(verb: str, args: Sequence[str], ctx: Context | None = None) -> int:
    """Run one verb; print its JSON result; exit 0 only on ``status: ok``."""
    try:
        result = HANDLERS[verb](ctx or Context.from_environment(), args)
    except FAILURES as exc:
        result = {"status": "error", "error": said(exc)}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
