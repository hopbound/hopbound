# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Target Interface Protocol verbs for vCockpit (standard library only).

vCockpit runs a QNX instrument cluster and a Linux guest side by side on one host, with an emulated
chassis ECU on a virtual CAN bus. This profile uses it as it is: its launcher
(``runbooks/vcockpit.sh``) starts, stops and reports the cockpit and the ECU, ``vecu-step`` sends
the stimulus, and its sampler shows the guest's shared state. The checkout is ``$VCOCKPIT_OSS``
at the commit ``PINNED``, clean; nothing is written there. The launcher's run directory lies inside
Hopbound's (``VCOCKPIT_RUN_DIR``).

``start [fault-injection]`` needs the CAN interface ``vcan0`` to be up (the host's owner sets it up
once per boot; it is never created here), starts the cockpit with a window of ``SIZE``, then the
collectors, each a process of its own recorded by pid and start time. ``stop`` ends the collectors
first, while the guest still answers, then the cockpit, and fails when anything it started is left.
On the host a process is only ever signalled by a recorded pid. In the guest ``slay`` signals by
name, so a program of that name which somebody else started there gets the signal too.

Causes: ``vecu stop`` stops the ECU, ``revert`` starts it again and waits for its frames. ``gauge
stop`` pauses the gauge and ``gauge wrong-telltale`` makes the fault-injection build draw the brake
telltale wrong; the cockpit's monitor latches its first fault, so neither can be undone and a run
takes one.

``stimulate [scenario]`` first brings every signal to a known state (``settle``), then sends the
scenario, default ``a2-a3``, and waits until the last step had time to show. Each verb prints one
JSON object with ``status`` and writes only into ``$HOPBOUND_RUN_DIR``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import Any

import collect_state
import guest
from hostclock import raw_ns, real_ns

SCRIPTS = Path(__file__).resolve().parent
SCENARIOS = SCRIPTS.parent / "scenarios"
PINNED = "02f9d9f"
SIZE = (2560, 1080)  # of the cockpit window: WESTON_WIDTH, WESTON_HEIGHT
INTERFACE = "vcan0"
CAN_FILE, DISPLAY_FILE, FRAMES_DIR = "can.log", "display.jsonl", "frames"
QNX_LOG, VECU_LOG = "qemu-qnx", "qemu-vecu"
PROBE_FILES = (
    CAN_FILE,
    collect_state.FILE,
    f"{QNX_LOG}.stamped.jsonl",
    f"{VECU_LOG}.stamped.jsonl",
    DISPLAY_FILE,
)
RECORD = "cockpit.json"
COCKPIT_DIR, NATIVE_DIR = "vcockpit", "native"
GAUGES = ("default", "fault-injection")
PARTS = MappingProxyType({"qnx": "qemu-qnx", "debian": "qemu-debian", "vecu": "qemu-vecu"})
CONTAINERS = ("dash-test", "vcockpit-databroker", "vcockpit-can-provider")
DEFAULT_SCENARIO, SETTLE = "a2-a3", "settle"
ONCE = MappingProxyType({"stop": "gauge_stop", "wrong-telltale": "gauge_wrong_telltale"})
CALL_S, START_S, STOP_S = 60.0, 540.0, 180.0
STEP_EXTRA_S = 30.0
COLLECTOR_END_S = 2.0
COLLECTOR_START_S = 5.0
FRAMES_BACK_S = 30.0
HOLD_S = 1.5  # after the last step, as between two steps
POLL_S = 0.05
QUIET_MS = 300  # frames come every 100 ms; a longer pause is counted as quiet
NS_PER_MS, NS_PER_S = 1_000_000, 1_000_000_000
IFF_UP = 1
VERBS = (
    "describe",
    "start",
    "stop",
    "status",
    "reset",
    "stimulate",
    "inject",
    "revert",
    "pair",
    "collect",
)
ABSENT = ("load", "apply")

Call = Callable[[Sequence[str], Mapping[str, str], float], "subprocess.CompletedProcess[str]"]


def call(
    argv: Sequence[str], env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    """Run a command (no shell) and capture its output."""
    return subprocess.run(  # noqa: S603 -- DEV-001
        list(argv),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def spawn(argv: Sequence[str], env: Mapping[str, str], log: Path) -> int:
    """Start a collector that outlives this verb; its pid."""
    with log.open("wb") as out:
        return subprocess.Popen(  # noqa: S603 -- DEV-001
            list(argv),
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=out,
            stderr=out,
            start_new_session=True,
        ).pid


class VerbError(Exception):
    """A verb that cannot complete; reported as ``{"status": "error"}``."""


FAILURES = (
    VerbError,
    guest.GuestError,
    OSError,
    ValueError,
    KeyError,
    subprocess.TimeoutExpired,
)


def said(exc: BaseException) -> str:
    """A failure in words."""
    known = isinstance(exc, (VerbError, guest.GuestError))
    return str(exc) if known else f"{type(exc).__name__}: {exc}"


@dataclass(frozen=True)
class Context:
    """What a verb runs against, and what a test replaces."""

    run_dir: Path
    env: Mapping[str, str]
    call: Call = call
    spawn: Callable[[Sequence[str], Mapping[str, str], Path], int] = spawn
    ask: guest.Run = guest.run
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    root: Path = Path("/")
    kill: Callable[[int, int], None] = os.kill

    @classmethod
    def from_environment(cls) -> Context:
        """The context the core gives a fixture script."""
        return cls(Path(os.environ["HOPBOUND_RUN_DIR"]), dict(os.environ))

    @property
    def target(self) -> Path:
        """The vCockpit checkout."""
        if not self.env.get("VCOCKPIT_OSS"):
            raise VerbError("VCOCKPIT_OSS (the vCockpit checkout) is not set")
        return Path(self.env["VCOCKPIT_OSS"])

    @property
    def cockpit(self) -> Path:
        """Where the launcher keeps its runs."""
        return self.run_dir / COCKPIT_DIR

    def launcher(
        self, verb: str, timeout: float = CALL_S, gauge: str = GAUGES[0]
    ) -> subprocess.CompletedProcess[str]:
        """``runbooks/vcockpit.sh <verb>``, its runs inside ours."""
        env = {
            **self.env,
            "VCOCKPIT_RUN_DIR": str(self.cockpit),
            "VCOCKPIT_VECU": "1",
            "VCOCKPIT_GAUGE": gauge,
            "WESTON_WIDTH": str(SIZE[0]),
            "WESTON_HEIGHT": str(SIZE[1]),
        }
        return self.call([str(self.target / "runbooks" / "vcockpit.sh"), verb], env, timeout)

    def current(self) -> Path | None:
        """The launcher's latest run directory."""
        link = self.cockpit / "current"
        return link.resolve() if link.exists() else None

    def wait_for(self, holds: Callable[[], bool], limit_s: float) -> bool:
        """Poll until ``holds()``; False when the time is up."""
        deadline = self.clock() + limit_s
        while not holds():
            if self.clock() >= deadline:
                return False
            self.sleep(POLL_S)
        return True


# What was started


def read_record(ctx: Context) -> dict[str, Any]:
    """What ``start`` recorded; empty when nothing is started from this run directory."""
    path = ctx.run_dir / RECORD
    data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    return data if isinstance(data, dict) else {}


def write_record(ctx: Context, data: Mapping[str, Any]) -> None:
    """Keep it for the next verb; replaced whole, never half written."""
    part = ctx.run_dir / f"{RECORD}.part"
    part.write_text(json.dumps(dict(data), sort_keys=True) + "\n", encoding="utf-8")
    part.replace(ctx.run_dir / RECORD)


def started_at(ctx: Context, pid: int) -> str | None:
    """When a process started, in the kernel's ticks; None when it is gone or a zombie. With the pid
    it names one process, whatever pid is given out again later."""
    try:
        text = (ctx.root / "proc" / str(pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    state, *rest = text.rpartition(")")[2].split()
    return None if state == "Z" else rest[18]


def alive(ctx: Context, one: Mapping[str, Any]) -> bool:
    """Whether a recorded collector still runs."""
    return one["started"] is not None and started_at(ctx, one["pid"]) == one["started"]


def gone(ctx: Context, one: Mapping[str, Any]) -> bool:
    """Whether a recorded collector has ended."""
    return not alive(ctx, one)


def command_lines(ctx: Context) -> dict[int, str]:
    """Every process's command line."""
    found = {}
    for path in (ctx.root / "proc").glob("[0-9]*/cmdline"):
        try:
            raw = path.read_bytes()
        except OSError:
            continue
        found[int(path.parent.name)] = raw.replace(b"\0", b" ").decode("utf-8", "replace")
    return found


def left_over(ctx: Context) -> list[str]:
    """What still runs of a cockpit or of our collectors, by name: to report, never to signal."""
    left = []
    for pid, line in sorted(command_lines(ctx).items()):
        named = next((n for n in PARTS.values() if f"-name {n} " in line), None)
        if named is not None:
            left.append(f"{named} (pid {pid})")
        elif f"{SCRIPTS}/collect_" in line and str(ctx.run_dir.resolve()) in line:
            left.append(f"collector (pid {pid})")
    done = ctx.call(["docker", "ps", "--all", "--format", "{{.Names}}"], ctx.env, CALL_S)
    if done.returncode != 0:
        raise VerbError(f"docker ps: exit {done.returncode}: {done.stderr[-300:]}")
    return left + [f"container {n}" for n in done.stdout.split() if n in CONTAINERS]


# Lifecycle


def interface_up(ctx: Context) -> bool:
    """Whether the CAN interface exists and is up."""
    flags = ctx.root / "sys" / "class" / "net" / INTERFACE / "flags"
    return flags.is_file() and bool(int(flags.read_text(encoding="utf-8"), 16) & IFF_UP)


def collectors(ctx: Context, logs: Path) -> dict[str, list[str]]:
    """The collectors' command lines."""
    run_dir = ctx.run_dir.resolve()

    def script(name: str, *args: object) -> list[str]:
        return [sys.executable, str(SCRIPTS / f"collect_{name}.py"), *map(str, args)]

    return {
        "can": script("can", INTERFACE, run_dir / CAN_FILE),
        **{
            name: script("lines", name, logs / f"{name}.log", run_dir / f"{name}.stamped.jsonl")
            for name in (QNX_LOG, VECU_LOG)
        },
        "display": script("display", run_dir),
    }


def start_collectors(ctx: Context, record: dict[str, Any], logs: Path) -> None:
    """Start each one, recorded at once; return when each has written its header."""
    outputs = (CAN_FILE, *(f"{n}.stamped.jsonl" for n in (QNX_LOG, VECU_LOG)), DISPLAY_FILE)
    for name in outputs:
        (ctx.run_dir / name).unlink(missing_ok=True)
    commands = collectors(ctx, logs)
    for name, argv in commands.items():
        pid = ctx.spawn(argv, ctx.env, ctx.run_dir / f"collector-{name}.log")
        record["collectors"][name] = {"pid": pid, "started": started_at(ctx, pid)}
        write_record(ctx, record)
    for name, output in zip(commands, outputs, strict=True):
        path = ctx.run_dir / output

        def wrote(path: Path = path) -> bool:
            return path.is_file() and b"\n" in path.read_bytes()[:4096]

        if not ctx.wait_for(wrote, COLLECTOR_START_S):
            log = (ctx.run_dir / f"collector-{name}.log").read_text(errors="replace")
            raise VerbError(f"collector {name} did not start: {log.strip()[-400:]}")
    collect_state.begin(ctx.env, ctx.run_dir, ctx.ask, ctx.sleep)
    record["sampler"] = True
    write_record(ctx, record)


def end_collectors(ctx: Context, record: Mapping[str, Any]) -> None:
    """End each recorded collector; one that ended before this, or does not end, is an error."""
    problems = []
    for name, one in record.get("collectors", {}).items():
        if alive(ctx, one):
            ctx.kill(one["pid"], signal.SIGTERM)
        else:
            problems.append(f"collector {name} had ended before stop")
    for name, one in record.get("collectors", {}).items():
        if not ctx.wait_for(partial(gone, ctx, one), COLLECTOR_END_S):
            problems.append(f"collector {name} did not end within {COLLECTOR_END_S:g} s")
    if problems:
        raise VerbError("; ".join(problems))


def verb_start(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """The cockpit, then the collectors; idempotent."""
    gauge = args[0] if args else GAUGES[0]
    if gauge not in GAUGES or args[1:]:
        raise VerbError(f"usage: start [{GAUGES[1]}]")
    record = read_record(ctx)
    if record:
        if record.get("gauge") != gauge or not cockpit_state(ctx)["running"]:
            raise VerbError("an earlier start is not whole or used another gauge; run stop first")
        return {"status": "ok", "note": "already running", "state": {"running": True}}
    if not interface_up(ctx):
        raise VerbError(f"{INTERFACE} is absent or down; the host's owner sets it up once per boot")
    if ctx.env.get("XDG_SESSION_TYPE") != "x11":
        raise VerbError("the display collector needs an X11 session (XDG_SESSION_TYPE)")
    guest.key_path(ctx.env)
    before = ctx.current()
    record = {"gauge": gauge, "collectors": {}, "injected": []}
    write_record(ctx, record)
    done = ctx.launcher("start", START_S, gauge)
    logs = ctx.current()
    if logs is None or logs == before:  # refused before it started anything: nothing to stop
        (ctx.run_dir / RECORD).unlink()
        raise VerbError(f"launcher: exit {done.returncode}: {(done.stderr + done.stdout)[-400:]}")
    if done.returncode != 0:
        raise VerbError(f"launcher: exit {done.returncode}: {done.stdout[-400:]}")
    wanted = f"output {SIZE[0]}x{SIZE[1]};"
    if wanted not in (logs / "launcher.log").read_text(encoding="utf-8", errors="replace"):
        raise VerbError(f"the launcher did not report '{wanted}'")
    start_collectors(ctx, record, logs)
    return {
        "status": "ok",
        "state": {"running": True},
        "gauge": gauge,
        "launcher_run": str(logs.relative_to(ctx.run_dir.resolve())),
    }


def verb_stop(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """The sampler, the collectors, the cockpit; idempotent. Whatever fails, the rest is still
    stopped, and every failure is reported."""
    del args
    record = read_record(ctx)
    if not record:
        return {"status": "ok", "note": "nothing started here", "state": {"running": False}}
    errors = []
    logs = ctx.current()

    def done_with(part: str) -> None:
        """Forget a part before it is ended, so that a second stop does not end it again."""
        write_record(ctx, {k: v for k, v in read_record(ctx).items() if k != part})

    def sampler() -> None:
        if record.get("sampler"):
            done_with("sampler")
            collect_state.end(ctx.env, ctx.run_dir, ctx.ask)

    def hosts() -> None:
        try:
            end_collectors(ctx, record)
        finally:
            if not any(alive(ctx, one) for one in record.get("collectors", {}).values()):
                done_with("collectors")

    def cockpit() -> None:
        done = ctx.launcher("stop", STOP_S)
        if done.returncode != 0:
            raise VerbError(f"launcher stop: exit {done.returncode}: {done.stdout[-400:]}")

    def native() -> None:
        (ctx.run_dir / NATIVE_DIR).mkdir(exist_ok=True)
        for name in (QNX_LOG, VECU_LOG):
            if logs is not None and (logs / f"{name}.log").is_file():
                shutil.copy2(logs / f"{name}.log", ctx.run_dir / NATIVE_DIR)

    def nothing_left() -> None:
        left = left_over(ctx)
        if left:
            raise VerbError(f"still running after stop: {', '.join(left)}")

    for step in (sampler, hosts, cockpit, native, nothing_left):
        try:
            step()
        except FAILURES as exc:
            errors.append(said(exc))
            if step is cockpit:
                break  # the record stays: the next stop tries again
    else:
        (ctx.run_dir / RECORD).unlink()
    if errors:
        raise VerbError("; ".join(errors))
    return {"status": "ok", "state": {"running": False}}


def verb_reset(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """``stop``, then refuse while anything of a cockpit is left, whoever started it."""
    result = verb_stop(ctx, args)
    left = left_over(ctx)
    if left:
        raise VerbError(f"not a clean state: {', '.join(left)}")
    return result


def cockpit_state(ctx: Context) -> dict[str, Any]:
    """What the launcher reports: each part, and whether the cockpit runs as started. An ECU that
    ``vecu-stop`` stopped is down while the cockpit runs."""
    down = {**dict.fromkeys(PARTS, "down"), "running": False, "raw": ""}
    if not read_record(ctx):
        return down
    done = ctx.launcher("status")
    parts = {
        part: "up" if re.search(rf"^\s*{name} pid \d+: running$", done.stdout, re.M) else "down"
        for part, name in PARTS.items()
    }
    return {**parts, "running": done.returncode == 0, "raw": done.stdout}


def quiet_ms(ctx: Context) -> int | None:
    """How long, in all, the ECU's frames have paused since the first one, by the CAN log; None
    before it. The log's last anchor is now."""
    path = ctx.run_dir / CAN_FILE
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    times = [_stamp(line) for line in lines if " 100#" in line]
    now = [
        int(m.group(1)) for line in lines if (m := re.match(r"# anchor raw=\d+ real=(\d+)", line))
    ]
    if not times or not now:
        return None
    ends = [*times[1:], max(now[-1], times[-1])]
    gaps = [(b - a) // NS_PER_MS for a, b in zip(times, ends, strict=True)]
    return sum(g for g in gaps if g > QUIET_MS)


def _stamp(line: str) -> int:
    """The realtime stamp of a candump line, in ns."""
    sec, usec = line[1 : line.index(")")].split(".")
    return int(sec) * NS_PER_S + int(usec) * 1000


def verb_status(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Each part up or down, and the counter that shows the ECU's silence."""
    del args
    state = cockpit_state(ctx)
    quiet = quiet_ms(ctx) if state["running"] else None
    parts = {} if quiet is None else {"vecu": {"quiet_ms": quiet}}
    ended = [n for n, one in read_record(ctx).get("collectors", {}).items() if not alive(ctx, one)]
    return {"status": "ok", **state, "parts": parts, "collectors_ended": ended}


# Stimulus and causes


def need_running(ctx: Context) -> dict[str, Any]:
    """Refuse to act on a cockpit that does not run; what was recorded of it."""
    if not cockpit_state(ctx)["running"]:
        raise VerbError("the cockpit is not running")
    return read_record(ctx)


_SENT = re.compile(r"vecu-step: seq=\d+ set (\w+)=([0-9.]+) t_real_ns=(\d+)")


def raw_value(name: str, text: str) -> int:
    """A signal's value as the bus carries it: speed in 0.01 km/h."""
    return int(Decimal(text) * 100) if name == "speed" else int(text)


def on_raw(real: int, before: tuple[int, int], after: tuple[int, int]) -> int:
    """A realtime stamp on the raw clock, in proportion between two readings (raw, real) of both
    clocks, and never outside them."""
    span = after[1] - before[1]
    share = (real - before[1]) * (after[0] - before[0]) // span if span > 0 else 0
    return min(max(before[0] + share, before[0]), after[0])


def send(ctx: Context, *args: str, timeout: float = CALL_S) -> list[dict[str, Any]]:
    """Run ``vecu-step``; the steps it sent, each stamped just before it was sent."""
    before = (raw_ns(), real_ns())
    done = ctx.call([str(ctx.target / "vecu" / "tools" / "vecu-step"), *args], ctx.env, timeout)
    after = (raw_ns(), real_ns())
    if done.returncode != 0:
        raise VerbError(f"vecu-step: exit {done.returncode}: {done.stderr[-400:]}")
    return [
        {
            "signal": m.group(1),
            "value": raw_value(m.group(1), m.group(2)),
            "t_ns": on_raw(int(m.group(3)), before, after),
        }
        for m in _SENT.finditer(done.stdout)
    ]


def set_signal(ctx: Context, name: str, value: int) -> None:
    """Set one signal."""
    send(ctx, "set", name, str(value))


def scenario(name: str) -> tuple[Path, int, float]:
    """A scenario's file, how many steps it has and how long it takes."""
    path = SCENARIOS / f"{name}.txt"
    if re.fullmatch(r"[a-z0-9-]+", name) is None or not path.is_file():
        raise VerbError(f"no scenario '{name}'")
    lines = [x.split() for x in path.read_text(encoding="utf-8").splitlines()]
    delays = [float(x[0]) for x in lines if x and not x[0].startswith("#")]
    return path, len(delays), sum(delays)


def play(ctx: Context, name: str) -> list[dict[str, Any]]:
    """Send a whole scenario."""
    path, count, takes_s = scenario(name)
    steps = send(ctx, "--scenario", str(path), timeout=takes_s + STEP_EXTRA_S)
    if len(steps) != count:
        raise VerbError(f"scenario {name}: {len(steps)} of {count} steps reported as sent")
    return steps


def verb_stimulate(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """Settle, then the scenario; its steps with the time each was sent."""
    name = args[0] if args else DEFAULT_SCENARIO
    if args[1:]:
        raise VerbError("usage: stimulate [scenario]")
    scenario(name)
    need_running(ctx)
    settled = play(ctx, SETTLE) if name != SETTLE else []
    steps = play(ctx, name)
    ctx.sleep(HOLD_S)
    sent = len(settled) + len(steps)
    return {"status": "ok", "scenario": name, "settle": settled, "steps": steps, "sent": sent}


def verb_inject(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """``inject vecu stop``, ``inject gauge stop`` or ``inject gauge wrong-telltale``."""
    record = need_running(ctx)
    match list(args):
        case ["vecu", "stop"]:
            done = ctx.launcher("vecu-stop")
            if done.returncode != 0:
                raise VerbError(f"vecu-stop: exit {done.returncode}: {done.stdout[-400:]}")
            return {"status": "ok"}
        case ["gauge", ("stop" | "wrong-telltale") as kind]:
            if record["injected"]:
                raise VerbError(f"gauge {record['injected'][0]} is injected; a run takes one fault")
            if kind == "wrong-telltale" and record["gauge"] != GAUGES[1]:
                raise VerbError(f"gauge wrong-telltale needs a run started with {GAUGES[1]}")
            write_record(ctx, {**record, "injected": [kind]})
            wanted = guest.ONE_SIGNALLED if kind == "stop" else 0
            guest.ask(ctx.env, ONCE[kind], wanted, ctx.ask)
            return {"status": "ok"}
    raise VerbError("usage: inject vecu stop | inject gauge stop | inject gauge wrong-telltale")


def verb_revert(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """``revert vecu stop``: start the ECU again and wait until its frames are back."""
    if list(args) != ["vecu", "stop"]:
        raise VerbError("usage: revert vecu stop (a gauge fault cannot be undone in a run)")
    need_running(ctx)

    def frames() -> int:
        text = (ctx.run_dir / CAN_FILE).read_text(encoding="utf-8")
        return text.count(" 100#")

    seen = frames()
    done = ctx.launcher("vecu-start")
    if done.returncode != 0:
        raise VerbError(f"vecu-start: exit {done.returncode}: {done.stdout[-400:]}")
    if not ctx.wait_for(lambda: frames() > seen, FRAMES_BACK_S):
        raise VerbError(f"no frame of the ECU within {FRAMES_BACK_S:g} s of vecu-start")
    return {"status": "ok"}


def verb_pair(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """``pair qnx-mono``: exchanges with the guest's monotonic clock."""
    if list(args) != ["qnx-mono"]:
        raise VerbError("usage: pair qnx-mono")
    return {"status": "ok", "pairs": guest.pairs(ctx.env)}


# Identity and files


_DEFAULT = re.compile(r"^\s+(QEMU_BIN|PROXY_BIN)\s.*\[(.+)\]$", re.M)
BINARIES = MappingProxyType(
    {"QEMU_BIN": "qemu-system-x86_64", "PROXY_BIN": "automotive-dbus-proxy"}
)


def verb_describe(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """The target's identity; refused unless it is the pinned commit, clean."""
    del args
    git = ["git", "--no-optional-locks", "-C", str(ctx.target)]
    head = ctx.call([*git, "rev-parse", "HEAD"], ctx.env, CALL_S)
    changes = ctx.call([*git, "status", "--porcelain"], ctx.env, CALL_S)
    if head.returncode != 0 or changes.returncode != 0:
        raise VerbError(f"VCOCKPIT_OSS is not a git checkout: {head.stderr[-300:]}")
    commit = head.stdout.strip()
    if not commit.startswith(PINNED) or changes.stdout.strip():
        state = "with local changes" if changes.stdout.strip() else "clean"
        raise VerbError(f"vCockpit is at {commit[:7]}, {state}; this profile needs {PINNED}, clean")
    usage = ctx.launcher("--help").stdout
    return {
        "status": "ok",
        "target": {"name": "vcockpit", "version": commit},
        "integration_level": "cooperative",
        "verbs": list(VERBS),
        "environment": {
            "target_head": commit,
            "window": f"{SIZE[0]}x{SIZE[1]}",
            "binaries": {BINARIES[m.group(1)]: m.group(2) for m in _DEFAULT.finditer(usage)},
            "declared_absent_verbs": list(ABSENT),
        },
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def verb_collect(ctx: Context, args: Sequence[str]) -> dict[str, Any]:
    """The probes' files and, apart from them, the logs they were made from."""
    del args

    def listed(paths: Sequence[Path]) -> list[dict[str, str]]:
        return [
            {"path": str(p.relative_to(ctx.run_dir)), "sha256": _sha256(p)}
            for p in paths
            if p.is_file()
        ]

    return {
        "status": "ok",
        "files": listed([ctx.run_dir / name for name in PROBE_FILES]),
        "native": listed(sorted((ctx.run_dir / NATIVE_DIR).glob("*.log"))),
    }


HANDLERS: Mapping[str, Callable[[Context, Sequence[str]], dict[str, Any]]] = MappingProxyType(
    {
        "describe": verb_describe,
        "start": verb_start,
        "stop": verb_stop,
        "status": verb_status,
        "reset": verb_reset,
        "stimulate": verb_stimulate,
        "inject": verb_inject,
        "revert": verb_revert,
        "pair": verb_pair,
        "collect": verb_collect,
    }
)


def main(verb: str, args: Sequence[str], ctx: Context | None = None) -> int:
    """Run a verb; print its result as one JSON object."""
    try:
        result = HANDLERS[verb](ctx or Context.from_environment(), args)
    except FAILURES as exc:
        result = {"status": "error", "error": said(exc)}
    print(json.dumps(result))
    return 0 if result["status"] == "ok" else 1
