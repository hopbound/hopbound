# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Target Interface Protocol verbs for the reference stub (standard library only).

Each verb prints one JSON object with ``status`` (``ok`` or ``error``) and writes files only into
``$HOPBOUND_RUN_DIR``. Every stub process and every load runs in its own systemd user scope named
``hb-stub-*``, so this profile acts on the target from outside: ``stop`` and ``reset`` remove every
such unit.

The stage is started with 2.2 ms of work per item, one item every 10 ms: about 0.24 CPU.

Two causes can be planted, each with a control that acts without removing it from the record:

``stage cpu-quota [cut|slight]``: a CPU quota on the stage's scope. ``cut`` gives 1 ms per 3.5 ms:
less than half an item's work, so every item is stopped at least once whatever its phase, while
the quota stays above the average demand, so no queue builds. The kernel accepts no budget below
1 ms and checks a running task at its 1 ms tick; less work than twice that would be cut only by
chance. ``slight`` gives 3.15 ms per 3.5 ms, more than one item needs: no effect is expected.
``stage-cpu-restore`` lifts the quota.

``sink co-located-cpu``: four busy workers pinned to one CPU, and the sink pinned to the same one,
so the sink has to wait for the CPU. One worker is too weak a cause: the sink sleeps most of the
time and, on waking, usually gets the CPU at once. Nothing about the sink's scheduling class is
changed. ``isolate-sink`` moves the sink to the other CPUs; the workers keep running.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any

PROFILE = Path(__file__).resolve().parents[1]
TARGET = Path(__file__).resolve().parents[3] / "targets" / "stub"
PROCESSES = ("source", "stage", "sink")
UNIT_PREFIX = "hb-stub-"
STATE_FILE = "stub-state.json"
QUOTA = "CPUQuotaPerSecUSec"
QUOTA_LEVELS = MappingProxyType({"cut": ("28.6%", "3500us"), "slight": ("90%", "3500us")})
STAGE_WORK_US = 2200
NEIGHBOUR = "neighbour"  # the busy workers that share the sink's CPU
NEIGHBOUR_WORKERS = 4
NEIGHBOUR_READY_US = 100_000  # CPU time it has used before `inject` returns
FLOWING_ITEMS = 20  # items at the sink before `start` returns: the interpreters have started
CGROUP_ROOT = Path("/sys/fs/cgroup")
THROTTLE_COUNTERS = ("nr_periods", "nr_throttled", "throttled_usec")
CALL_TIMEOUT_S = 15
NOT_LOADED = 5  # systemctl exit status: the unit is not loaded (already gone)
SETTLE_TIMEOUT_S = 10.0
POLL_S = 0.05
LOAD_ARGS = (
    ("cpu", "low", ("--cpu", "1", "--cpu-load", "30")),
    ("cpu", "high", ("--cpu", "0", "--cpu-load", "90")),
    ("mem", "low", ("--vm", "1", "--vm-bytes", "64M")),
    ("mem", "high", ("--vm", "2", "--vm-bytes", "256M")),
)
LOAD_SAFETY_TIMEOUT = "900s"
LOAD_ARGC = 2
VERBS = (
    "describe",
    "start",
    "stop",
    "status",
    "reset",
    "load",
    "stimulate",
    "inject",
    "revert",
    "apply",
    "collect",
)


class VerbError(Exception):
    """A verb that cannot complete; reported as ``{"status": "error"}``."""


def run_dir() -> Path:
    """The run directory the core passes; refuse to act without one."""
    value = os.environ.get("HOPBOUND_RUN_DIR")
    if not value:
        raise VerbError("HOPBOUND_RUN_DIR is not set")
    path = Path(value)
    path.mkdir(parents=True, exist_ok=True)
    return path


def call(*argv: str, ok_codes: tuple[int, ...] = (0,)) -> str:
    """Run a command (argument list, no shell, bounded); return stdout or raise VerbError."""
    try:
        done = subprocess.run(  # noqa: S603 -- DEV-001
            argv, capture_output=True, text=True, timeout=CALL_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerbError(f"{argv[0]}: {exc}") from exc
    if done.returncode not in ok_codes:
        raise VerbError(f"{' '.join(argv)}: exit {done.returncode}: {done.stderr.strip()}")
    return done.stdout


def units(pattern: str = UNIT_PREFIX + "*") -> list[str]:
    """Every loaded hb-stub-* unit (any state)."""
    out = call("systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", pattern)
    return sorted(line.split()[0] for line in out.splitlines() if line.strip())


def unit_for(process: str) -> str | None:
    """The running scope of one stub process, if any."""
    found = units(f"{UNIT_PREFIX}{process}-*")
    return found[0] if found else None


def quota(unit: str) -> str:
    """Read the scope's CPU quota back from systemd."""
    return call("systemctl", "--user", "show", "-p", QUOTA, "--value", unit).strip()


def set_quota(unit: str, level: str) -> dict[str, Any]:
    """Set (or, with an empty level, clear) the scope's CPU quota and period; return what systemd
    reads back and the limit the kernel has in force (absent when there is none)."""
    value, period = QUOTA_LEVELS[level] if level else ("", "")
    settings = (f"CPUQuota={value}", f"CPUQuotaPeriodSec={period}")
    call("systemctl", "--user", "set-property", "--runtime", unit, *settings)
    limit = cgroup(unit) / "cpu.max"
    in_force = limit.read_text(encoding="utf-8").strip() if limit.exists() else None
    return {f"stage.{QUOTA}": quota(unit), "stage.cpu.max": in_force}


def cgroup(unit: str) -> Path:
    """The scope's control group directory."""
    path = call("systemctl", "--user", "show", "-p", "ControlGroup", "--value", unit).strip()
    return CGROUP_ROOT / path.lstrip("/")


def throttling(unit: str) -> dict[str, int]:
    """The scope's throttle counters; zero while the kernel keeps none (no quota was ever set)."""
    text = (cgroup(unit) / "cpu.stat").read_text(encoding="utf-8")
    counters = dict(line.split() for line in text.splitlines())
    return {name: int(counters.get(name, 0)) for name in THROTTLE_COUNTERS}


def processes(unit: str) -> list[str]:
    """The scope's process ids."""
    return (cgroup(unit) / "cgroup.procs").read_text(encoding="utf-8").split()


def pin(unit: str, cpus: str) -> str:
    """Restrict every process of a scope to a CPU list; return the list read back."""
    for pid in processes(unit):
        call("taskset", "--all-tasks", "--cpu-list", "--pid", cpus, pid)
    allowed = {",".join(map(str, sorted(os.sched_getaffinity(int(p))))) for p in processes(unit)}
    return " / ".join(sorted(allowed))


def cpu_list(cpus: set[int]) -> str:
    """A CPU set as ``taskset`` takes it."""
    return ",".join(map(str, sorted(cpus)))


def shared_cpu() -> int:
    """The CPU the busy workers and the sink share: the last one this session may use."""
    return max(os.sched_getaffinity(0))


def waited_us(unit: str) -> int:
    """Time the scope's processes were ready to run but waited for a CPU (schedstat, field 2)."""
    stats = [Path(f"/proc/{pid}/schedstat").read_text(encoding="utf-8") for pid in processes(unit)]
    return sum(int(line.split()[1]) for line in stats) // 1000


def used_us(unit: str) -> int:
    """CPU time a scope has used."""
    text = (cgroup(unit) / "cpu.stat").read_text(encoding="utf-8")
    return int(dict(line.split() for line in text.splitlines())["usage_usec"])


def parts() -> dict[str, dict[str, int]]:
    """The target's own counters: the stage's throttling, the sink's waiting, and the busy
    process's CPU time while it is planted."""
    stage, sink, neighbour = unit_for("stage"), unit_for("sink"), unit_for(NEIGHBOUR)
    return {
        **({"stage": throttling(stage)} if stage else {}),
        **({"sink": {"wait_us": waited_us(sink)}} if sink else {}),
        **({NEIGHBOUR: {"cpu_usage_us": used_us(neighbour)}} if neighbour else {}),
    }


def load_state(unit: str) -> dict[str, Any]:
    """One running load: its kind and level (from the unit's name) and the CPU time it has used."""
    kind, level = unit.removeprefix(f"{UNIT_PREFIX}load-").split("-")[:2]
    used = call("systemctl", "--user", "show", "-p", "CPUUsageNSec", "--value", unit).strip()
    return {
        "unit": unit,
        "kind": kind,
        "level": level,
        "cpu_usage_ns": int(used) if used.isdigit() else 0,
    }


def read_state() -> dict[str, Any]:
    """The stub's state file in the run directory (empty when absent)."""
    path = run_dir() / STATE_FILE
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def write_state(state: dict[str, Any]) -> None:
    """Write the state file."""
    (run_dir() / STATE_FILE).write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")


def wait_for(predicate: Callable[[], bool], what: str) -> None:
    """Poll until ``predicate`` holds, at most SETTLE_TIMEOUT_S."""
    deadline = time.monotonic() + SETTLE_TIMEOUT_S
    while not predicate():
        if time.monotonic() > deadline:
            raise VerbError(f"timed out waiting for {what}")
        time.sleep(POLL_S)


def scoped(unit: str, argv: list[str]) -> list[str]:
    """Wrap a command so it starts in its own transient user scope."""
    return ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--unit", unit, "--", *argv]


def running() -> bool:
    """True when all three stub processes have a scope."""
    return all(unit_for(p) is not None for p in PROCESSES)


def verb_describe(args: list[str]) -> dict[str, Any]:
    """Target identity, integration level, verbs and environment."""
    return {
        "status": "ok",
        "target": {"name": "hopbound-stub", "version": "0.0.1"},
        "integration_level": "cooperative",
        "verbs": list(VERBS),
        "environment": {
            "python": platform.python_version(),
            "kernel": platform.release(),
            "systemd": call("systemctl", "--version").splitlines()[0],
            "stress_ng": call("stress-ng", "--version").strip(),
            "loads": {f"{k}:{lvl}": " ".join(a) for k, lvl, a in LOAD_ARGS},
            "stage_work_us": STAGE_WORK_US,
            "quotas": {k: f"{q} per {p}" for k, (q, p) in QUOTA_LEVELS.items()},
            "shared_cpu": shared_cpu(),
            "neighbour_workers": NEIGHBOUR_WORKERS,
            "online_cpus": os.cpu_count(),
        },
    }


def items_at_sink(directory: Path, skip: int) -> int:
    """Items the sink has recorded in this run directory, beyond the first ``skip`` lines."""
    path = directory / "sink.jsonl"
    return len(path.read_bytes().splitlines()) - skip if path.exists() else 0


def verb_start(args: list[str]) -> dict[str, Any]:
    """Start source | stage | sink, each in its own scope, joined by pipes (idempotent); return
    once items flow through, so no window or cause meets the processes still starting."""
    if running():
        return {"status": "ok", "already_running": True, "units": units()}
    if (
        units(f"{UNIT_PREFIX}source-*")
        or units(f"{UNIT_PREFIX}stage-*")
        or units(f"{UNIT_PREFIX}sink-*")
    ):
        raise VerbError("a partial stub is running; run reset first")
    directory = run_dir()
    earlier = items_at_sink(directory, 0)
    run_id = f"{time.time_ns()}"
    env = {**os.environ, "HOPBOUND_RUN_DIR": str(directory)}
    names = {p: f"{UNIT_PREFIX}{p}-{run_id}.scope" for p in PROCESSES}
    read1, write1 = os.pipe()
    read2, write2 = os.pipe()
    streams = {
        "source": (subprocess.DEVNULL, write1),
        "stage": (read1, write2),
        "sink": (read2, subprocess.DEVNULL),
    }
    options = {"stage": ["--work-us", str(STAGE_WORK_US)]}
    for process in PROCESSES:
        stdin, stdout = streams[process]
        program = [sys.executable, str(TARGET / f"{process}.py"), *options.get(process, [])]
        with (directory / f"stub-{process}.err").open("ab") as err:
            subprocess.Popen(  # noqa: S603 -- DEV-001
                scoped(names[process], program),  # noqa: S607 -- DEV-002
                stdin=stdin,
                stdout=stdout,
                stderr=err,
                env=env,
                start_new_session=True,
            )
    for fd in (read1, write1, read2, write2):
        os.close(fd)
    wait_for(running, "the three stub scopes")
    wait_for(lambda: items_at_sink(directory, earlier) >= FLOWING_ITEMS, "items at the sink")
    write_state({"run_id": run_id, "units": names, "stage_quota": ""})
    return {"status": "ok", "already_running": False, "units": sorted(names.values())}


def stop_all() -> list[str]:
    """Stop every hb-stub-* unit and wait until none is loaded."""
    found = units()
    order = [f"{UNIT_PREFIX}{p}-" for p in PROCESSES]  # upstream first, so downstream drains
    for unit in sorted(
        found, key=lambda u: next((i for i, o in enumerate(order) if u.startswith(o)), 9)
    ):
        # stopping upstream ends downstream (end of input): a later unit may already be gone
        call("systemctl", "--user", "stop", unit, ok_codes=(0, NOT_LOADED))
    if found:
        call("systemctl", "--user", "reset-failed", f"{UNIT_PREFIX}*")
    wait_for(lambda: not units(), "every hb-stub-* unit to go")
    return found


def verb_stop(args: list[str]) -> dict[str, Any]:
    """Stop the stub and every load (idempotent); leaves no hb-stub-* unit."""
    return {"status": "ok", "stopped": stop_all()}


def verb_reset(args: list[str]) -> dict[str, Any]:
    """Return to a clean state from any state (e.g. after a killed capture)."""
    stopped = stop_all()
    (run_dir() / STATE_FILE).unlink(missing_ok=True)
    return {"status": "ok", "stopped": stopped}


def verb_status(args: list[str]) -> dict[str, Any]:
    """Whether the stub runs, its units, target state read back from systemd (with each load's
    CPU use), and the target's own counters."""
    stage = unit_for("stage")
    return {
        "status": "ok",
        "running": running(),
        "units": units(),
        "state": {
            "stage." + QUOTA: quota(stage) if stage else None,
            "loads": [load_state(u) for u in units(f"{UNIT_PREFIX}load-*")],
        },
        "parts": parts(),
    }


def verb_load(args: list[str]) -> dict[str, Any]:
    """``load <cpu|mem> <idle|low|high>``: stress-ng at a declared level in its own scope."""
    if len(args) != LOAD_ARGC:
        raise VerbError("usage: load <cpu|mem> <idle|low|high>")
    kind, level = args
    levels = {(k, lvl): a for k, lvl, a in LOAD_ARGS}
    if level != "idle" and (kind, level) not in levels:
        raise VerbError(f"unknown load {kind}:{level}")
    for unit in units(f"{UNIT_PREFIX}load-{kind}-*"):
        call("systemctl", "--user", "stop", unit, ok_codes=(0, NOT_LOADED))
    if level == "idle":
        return {"status": "ok", "load": f"{kind}:idle"}
    unit = f"{UNIT_PREFIX}load-{kind}-{level}-{time.time_ns()}.scope"
    argv = ["stress-ng", *levels[(kind, level)], "--timeout", LOAD_SAFETY_TIMEOUT, "--quiet"]
    with (run_dir() / f"stub-load-{kind}.log").open("ab") as log:
        subprocess.Popen(  # noqa: S603 -- DEV-001
            scoped(unit, argv),  # noqa: S607 -- DEV-002
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    wait_for(lambda: bool(units(unit)), f"load scope {unit}")
    return {"status": "ok", "load": f"{kind}:{level}", "unit": unit}


def verb_stimulate(args: list[str]) -> dict[str, Any]:
    """No-op: the stub emits on its own clock."""
    return {"status": "ok", "stimulus": "none (the stub emits on its own clock)"}


def scope_of(process: str) -> str:
    """The running scope of a stub process, or an error."""
    unit = unit_for(process)
    if unit is None:
        raise VerbError("the stub is not running")
    return unit


def plant_neighbour() -> dict[str, Any]:
    """Pin the sink to one CPU and start the busy workers there; return once they are busy."""
    if unit_for(NEIGHBOUR):
        raise VerbError("sink co-located-cpu is already injected")
    cpu = cpu_list({shared_cpu()})
    sink_cpus = pin(scope_of("sink"), cpu)
    unit = f"{UNIT_PREFIX}{NEIGHBOUR}-{time.time_ns()}.scope"
    busy = [
        "stress-ng",
        "--cpu",
        str(NEIGHBOUR_WORKERS),
        "--timeout",
        LOAD_SAFETY_TIMEOUT,
        "--quiet",
    ]
    with (run_dir() / "stub-neighbour.log").open("ab") as log:
        subprocess.Popen(  # noqa: S603 -- DEV-001
            scoped(unit, ["taskset", "--cpu-list", cpu, *busy]),  # noqa: S607 -- DEV-002
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
    wait_for(lambda: bool(units(unit)) and used_us(unit) > NEIGHBOUR_READY_US, f"{unit} to be busy")
    return {"sink.cpus": sink_cpus, "neighbour": unit}


def remove_neighbour() -> dict[str, Any]:
    """Stop the busy workers and give the sink back every CPU."""
    unit = unit_for(NEIGHBOUR)
    if unit:
        call("systemctl", "--user", "stop", unit, ok_codes=(0, NOT_LOADED))
    return {"sink.cpus": pin(scope_of("sink"), cpu_list(os.sched_getaffinity(0)))}


def verb_inject(args: list[str]) -> dict[str, Any]:
    """``inject stage cpu-quota [cut|slight]`` or ``inject sink co-located-cpu``."""
    if args == ["sink", "co-located-cpu"]:
        return {"status": "ok", "observed": plant_neighbour()}
    level = args[2] if args[2:] else "cut"
    if args not in (["stage", "cpu-quota"], ["stage", "cpu-quota", level]) or (
        level not in QUOTA_LEVELS
    ):
        raise VerbError("usage: inject stage cpu-quota [cut|slight] | inject sink co-located-cpu")
    state = read_state()
    observed = set_quota(scope_of("stage"), level)
    write_state({**state, "stage_quota": level})
    return {"status": "ok", "observed": observed}


def verb_apply(args: list[str]) -> dict[str, Any]:
    """``apply stage-cpu-restore``: lift the stage's quota. ``apply isolate-sink``: keep the sink
    off the CPU the busy workers use."""
    if args == ["isolate-sink"]:
        others = os.sched_getaffinity(0) - {shared_cpu()}
        return {"status": "ok", "observed": {"sink.cpus": pin(scope_of("sink"), cpu_list(others))}}
    if args != ["stage-cpu-restore"]:
        raise VerbError("usage: apply stage-cpu-restore | apply isolate-sink")
    state = read_state()
    observed = set_quota(scope_of("stage"), "")
    write_state({**state, "before_control": state.get("stage_quota", "")})
    return {"status": "ok", "observed": observed}


def verb_revert(args: list[str]) -> dict[str, Any]:
    """Undo a cause (``stage cpu-quota``, ``sink co-located-cpu``) or a control
    (``stage-cpu-restore``, ``isolate-sink``)."""
    state = read_state()
    if args == ["stage", "cpu-quota"]:
        observed = set_quota(scope_of("stage"), "")
        write_state({**state, "stage_quota": ""})
    elif args == ["stage-cpu-restore"]:
        observed = set_quota(scope_of("stage"), str(state.get("before_control", "")))
        write_state({key: value for key, value in state.items() if key != "before_control"})
    elif args == ["sink", "co-located-cpu"]:
        observed = remove_neighbour()
    elif args == ["isolate-sink"]:
        cpus = {shared_cpu()} if unit_for(NEIGHBOUR) else os.sched_getaffinity(0)
        observed = {"sink.cpus": pin(scope_of("sink"), cpu_list(set(cpus)))}
    else:
        raise VerbError(
            "usage: revert stage cpu-quota | revert sink co-located-cpu | "
            "revert stage-cpu-restore | revert isolate-sink"
        )
    return {"status": "ok", "observed": observed}


def verb_collect(args: list[str]) -> dict[str, Any]:
    """List the stub's JSON Lines files in the run directory with their sha256."""
    directory = run_dir()
    files = []
    for process in PROCESSES:
        path = directory / f"{process}.jsonl"
        if path.exists():
            files.append(
                {"path": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
            )
    return {"status": "ok", "files": files}


HANDLERS: Mapping[str, Callable[[list[str]], dict[str, Any]]] = MappingProxyType(
    {
        "describe": verb_describe,
        "start": verb_start,
        "stop": verb_stop,
        "status": verb_status,
        "reset": verb_reset,
        "load": verb_load,
        "stimulate": verb_stimulate,
        "inject": verb_inject,
        "revert": verb_revert,
        "apply": verb_apply,
        "collect": verb_collect,
    }
)


def main(verb: str, args: list[str]) -> int:
    """Run one verb; print its JSON result; exit 0 on ok, 1 on error."""
    try:
        result = HANDLERS[verb](args)
    except VerbError as exc:
        result = {"status": "error", "error": str(exc)}
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] == "ok" else 1
