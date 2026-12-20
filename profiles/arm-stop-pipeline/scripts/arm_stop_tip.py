# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Target Interface Protocol verbs for the arm-stop-pipeline target (standard library only).

The target is a ROS 2 chain in its own container image (built from the target repository's
``docker/Dockerfile`` as ``arm-stop-pipeline:jazzy``). This profile acts on it from outside, as the
user, through ``docker``: ``start`` runs the image detached with the run directory, the target
repository and the target's colcon install (``$ARM_STOP_WS/install``, built by the target, never by
this profile) mounted, starts ``lttng-sessiond`` and the traced launch; ``stop`` sends SIGINT to
the launch (the trace session is destroyed and flushed), waits for the container to end, then
converts the trace with ``ctf2jsonl`` in a fresh container. Each verb prints one JSON object with
``status`` and writes only into ``$HOPBOUND_RUN_DIR``. Periods: ``start [camera_ms]
[decision_ms]``, else ``ARM_STOP_CAMERA_MS`` and ``ARM_STOP_DECISION_MS``, else 100 and 100.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

CONTAINER = "hopbound-arm-stop-pipeline"
IMAGE = "arm-stop-pipeline:jazzy"
SESSION = "arm-stop-chain"
PROBE_FILE = "ros2.jsonl"
TRACE_DIR = "ctf"
LAUNCH_LOG = "launch.log"
CONVERTER = Path(__file__).resolve().parents[3] / "src" / "hopbound" / "instrument" / "ctf2jsonl.py"
DEFAULT_MS = 100
CALL_TIMEOUT_S = 60
CONVERT_TIMEOUT_S = 540
STOP_WAIT_S = 60.0
START_WAIT_S = 30.0
POLL_S = 0.2
VERBS = ("describe", "start", "stop", "status", "reset", "collect")
ABSENT = ("load", "stimulate", "inject", "revert", "apply")
NODES = MappingProxyType(
    {
        "camera": "camera_node",
        "detector": "detector_node",
        "stop_decision": "decision_node",
    }
)
WORKSPACE_ENV = "ARM_STOP_WS"
WORKSPACE_DEFAULT = (".cache", "arm-stop-pipeline", "ws")  # under HOME, the target's default
# inside the container: the run directory; the target repository and its install, read-only at the
# paths the target's own container uses (the install's setup scripts were built for /ws/install);
# the converter
RUN_MOUNT = "/hb-run"
TARGET_MOUNT = "/ws/src/arm-stop-pipeline"
INSTALL_MOUNT = "/ws/install"
CONVERTER_MOUNT = "/hb"
LAUNCH = (
    'set -e; export HOME=/tmp/hb-home; mkdir -p "$HOME"; '
    "source /opt/ros/jazzy/setup.bash; "
    f"source {INSTALL_MOUNT}/setup.bash; "
    "lttng-sessiond --daemonize; "
    "exec ros2 launch arm_stop_chain chain_trace.launch.py "
    f"session:={SESSION} base_path:={RUN_MOUNT}/{TRACE_DIR} "
    "camera_period_ms:=$1 decision_period_ms:=$2 "
    f"> {RUN_MOUNT}/{LAUNCH_LOG} 2>&1"
)

Call = Callable[[Sequence[str], float], "subprocess.CompletedProcess[str]"]


def call(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    """Run a command (no shell) and capture its output."""
    return subprocess.run(  # noqa: S603 -- DEV-001
        list(argv), capture_output=True, text=True, timeout=timeout, check=False
    )


@dataclass(frozen=True)
class Context:
    """What a verb runs against: the run directory, the target repository and a command seam."""

    run_dir: Path
    target: Path | None
    env: Mapping[str, str]
    call: Call = call
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic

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


def periods(args: Sequence[str], env: Mapping[str, str]) -> tuple[int, int]:
    """(camera_ms, decision_ms): from arguments, else the environment, else the defaults."""
    names = ("ARM_STOP_CAMERA_MS", "ARM_STOP_DECISION_MS")
    values = [args[i] if i < len(args) else env.get(names[i], str(DEFAULT_MS)) for i in (0, 1)]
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


def running(ctx: Context) -> bool:
    """True while the profile's container runs."""
    done = ctx.docker("inspect", "--format", "{{.State.Running}}", CONTAINER)
    return done.returncode == 0 and done.stdout.strip() == "true"


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _uid_gid() -> str:
    return f"{os.getuid()}:{os.getgid()}"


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
                "executor": {node: "SingleThreadedExecutor" for node in NODES},
                "processes": dict(NODES),
                "timers": "wall",
                "tracing": "ust",
            },
            "camera_ms": camera_ms,
            "decision_ms": decision_ms,
            "declared_absent_verbs": list(ABSENT),
        },
    }


def verb_start(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Run the image detached with the traced launch; idempotent."""
    camera_ms, decision_ms = periods(args, ctx.env)
    if running(ctx):
        return {"status": "ok", "state": {"running": True}, "note": "already running"}
    if ctx.target is None:
        return {"status": "error", "error": "ARM_STOP_PIPELINE (the target repository) is not set"}
    ctx.docker("rm", "-f", CONTAINER)  # a stopped container of an earlier start, if any
    run_dir = ctx.run_dir.resolve()
    shutil.rmtree(run_dir / TRACE_DIR, ignore_errors=True)  # a trace of an earlier start
    (run_dir / PROBE_FILE).unlink(missing_ok=True)
    (run_dir / TRACE_DIR).mkdir(parents=True)
    done = ctx.docker(
        "run",
        "-d",
        "--rm",
        "--init",
        "--name",
        CONTAINER,
        "--shm-size=1g",
        "--cap-add",
        "SYS_NICE",
        "--ulimit",
        "rtprio=99",
        "--ulimit",
        "memlock=-1",
        "-u",
        _uid_gid(),
        "-e",
        "ROS_AUTOMATIC_DISCOVERY_RANGE=LOCALHOST",
        "-e",
        "ROS_DOMAIN_ID=42",
        "-v",
        f"{ctx.target.resolve()}:{TARGET_MOUNT}:ro",
        "-v",
        f"{install_dir(ctx.env).resolve()}:{INSTALL_MOUNT}:ro",
        "-v",
        f"{run_dir}:{RUN_MOUNT}",
        "-w",
        RUN_MOUNT,
        IMAGE,
        "bash",
        "-c",
        LAUNCH,
        "launch",
        str(camera_ms),
        str(decision_ms),
    )
    if done.returncode != 0:
        return {"status": "error", "error": done.stderr.strip()[-400:]}
    deadline = ctx.clock() + START_WAIT_S
    while not running(ctx):
        if ctx.clock() >= deadline:
            return {"status": "error", "error": "container not running after start"}
        ctx.sleep(POLL_S)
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


def verb_stop(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """SIGINT to the launch, wait for the container to end, then convert; idempotent."""
    del args
    if running(ctx):
        ctx.docker("kill", "--signal", "INT", CONTAINER)
        deadline = ctx.clock() + STOP_WAIT_S
        while running(ctx):
            if ctx.clock() >= deadline:
                ctx.docker("rm", "-f", CONTAINER)
                return {
                    "status": "error",
                    "error": f"container still running {STOP_WAIT_S} s after SIGINT",
                }
            ctx.sleep(POLL_S)
    result = convert(ctx)
    return {**result, "state": {"running": False}}


def verb_status(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Whether the container runs."""
    del args
    up = running(ctx)
    return {"status": "ok", "running": up, "state": {"running": up}}


def verb_reset(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Remove any container named for this profile (running or not)."""
    del args
    ctx.docker("rm", "-f", CONTAINER)
    return {"status": "ok", "state": {"running": running(ctx)}}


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
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        result = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2:]))
