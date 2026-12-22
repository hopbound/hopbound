# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""The vCockpit integration profile without a cockpit: its files, and its verbs against a fake
launcher, a fake guest and a fake process table. No test starts, stops or reaches a real one."""

from __future__ import annotations

import json
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import pytest
import yaml
from vcockpit_support import PROFILE

import collect_state
import guest
import vcockpit_tip as tip
from hopbound.cli import main
from hopbound.fixture.runner import Fixture
from hopbound.instrument.files import check, load
from hopbound.method.presence import check_names, script_of
from hostclock import raw_ns, real_ns

FILES = sorted(PROFILE.glob("*.yaml"))
KEY = "/keys/of-the-guest"  # only a path: no test has a key
HEAD = tip.PINNED + "0" * 33
STATE_LINE = b"t_mono_ns=5000000 t_real_ns=1 commanded=absent vehicle=absent faults=absent late=0\n"


# The files


@pytest.mark.parametrize("path", FILES, ids=lambda p: p.name)
def test_every_file_validates(path: Path) -> None:
    assert main(["validate", str(path)]) == 0


def declared(name: str) -> dict[str, Any]:
    data: dict[str, Any] = yaml.safe_load((PROFILE / name).read_text(encoding="utf-8"))
    return data


def test_every_verb_has_its_script_and_no_other() -> None:
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    assert set(fixture.verbs) == set(tip.VERBS)
    for verb in tip.VERBS:
        script = PROFILE / "scripts" / verb
        assert os.access(script, os.X_OK)
        assert f'main("{verb}"' in script.read_text(encoding="utf-8")
    absent = {d["capability"] for d in declared("port.yaml")["declared_absent"]}
    assert set(tip.ABSENT) <= absent


def test_what_cannot_be_undone_is_declared() -> None:
    causes = {(i["point"], i["kind"]): i for i in declared("fixture.yaml")["injections"]}
    assert set(causes) == {("vecu", "stop"), *(("gauge", k) for k in tip.ONCE)}
    for kind in tip.ONCE:
        cause = causes["gauge", kind]
        assert (cause["revertible"], cause["once_per_run"]) == (False, True)


def test_the_presence_checks_fit_the_fixture() -> None:
    checks = load(PROFILE / "presence.yaml", expect="presence").data["checks"]
    assert [c["id"] for c in checks] == ["A1", "A2", "A3", "A6c", "A7a", "A7b"]
    fixture = Fixture.load(PROFILE)
    assert fixture is not None
    scripts = [script_of(c, fixture, c["id"]) for c in checks]
    assert [s.repeat for s in scripts] == [3, 1, 1, 1, 1, 1]
    assert checks[1]["steps"] == checks[2]["steps"]  # judged on one run
    for one in checks:
        check_names(one, declared("probes.yaml"), declared("chain.yaml"), one["id"])
    lit = next(p for p in declared("probes.yaml")["probes"] if p["id"] == "p-display")["args"]
    regions = json.loads((PROFILE / "display-regions.json").read_text(encoding="utf-8"))["regions"]
    assert lit["lit_region"] in regions


def test_the_chain_is_declared_uncorrelated() -> None:
    assert declared("chain.yaml")["correlation"]["decoder"] == "none-yet"


@pytest.mark.parametrize("name", ["settle", "a2-a3"])
def test_scenarios_name_what_the_probes_decode(name: str) -> None:
    path, count, takes_s = tip.scenario(name)
    lines = [x.split() for x in path.read_text().splitlines() if not x.startswith("#")]
    assert count == len(lines)
    assert takes_s == pytest.approx(sum(float(x[0]) for x in lines))
    probe = next(p for p in declared("probes.yaml")["probes"] if p["id"] == "p-state")
    assert {x[1] for x in lines} <= set(probe["args"]["words"]["vehicle"]["fields"])


# The verbs


def said(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, out, err)


@dataclass
class Host:
    """A host with a launcher, a guest and a process table, all pretended."""

    root: Path
    run_dir: Path
    calls: list[str] = field(default_factory=list)
    envs: list[Mapping[str, str]] = field(default_factory=list)
    guest: list[str] = field(default_factory=list)
    killed: list[tuple[int, int]] = field(default_factory=list)
    guest_exit: dict[str, int] = field(default_factory=dict)
    launcher_exit: dict[str, int] = field(default_factory=dict)
    refuse: bool = False
    stubborn: bool = False
    containers: str = ""
    size: str = "2560x1080"
    changes: str = ""
    mute: str = ""
    now: float = 0.0
    up: bool = False
    vecu: bool = True

    def process(self, pid: int, line: str, started: int = 77) -> None:
        there = self.root / "proc" / str(pid)
        there.mkdir(parents=True)
        fields = " ".join(["S", *["0"] * 18, str(started), "0"])
        (there / "stat").write_text(f"{pid} (a) b) {fields}\n")
        (there / "cmdline").write_bytes(line.replace(" ", "\0").encode())

    def end(self, pid: int) -> None:
        for path in (self.root / "proc" / str(pid)).iterdir():
            path.unlink()
        (self.root / "proc" / str(pid)).rmdir()

    def launch(self, verb: str) -> subprocess.CompletedProcess[str]:
        code = self.launcher_exit.get(verb, 0)
        if verb == "start" and not self.refuse:
            run = self.run_dir / "vcockpit" / "run-1"
            run.mkdir(parents=True)
            (self.run_dir / "vcockpit" / "current").symlink_to(run)
            (run / "launcher.log").write_text(f"output {self.size}; more\n")
            for name in ("qemu-qnx", "qemu-vecu"):
                (run / f"{name}.log").write_text("boot\n")
            self.up = True
        if verb == "stop" and not code:
            self.up = False
        if verb in ("vecu-stop", "vecu-start"):
            self.vecu = verb == "vecu-start"
        if verb == "vecu-start":
            with (self.run_dir / "can.log").open("a") as log:
                log.write("(9.000000) vcan0 100#0000 drops=0\n")
        if verb == "status":
            vecu = "qemu-vecu pid 3: running" if self.vecu else "qemu-vecu: stopped by vecu-stop"
            out = f"  qemu-qnx pid 1: running\n  qemu-debian pid 2: running\n  {vecu}\n"
            return said(0 if self.up else 1, out if self.up else "no run recorded")
        if verb == "--help":
            return said(0, "  QEMU_BIN   the emulator  [/q/qemu]\n  PROXY_BIN  proxy [/p/proxy]\n")
        return said(code, "launcher says", "")

    def call(
        self, argv: Sequence[str], env: Mapping[str, str], timeout: float
    ) -> subprocess.CompletedProcess[str]:
        assert timeout > 0
        name = Path(argv[0]).name
        self.calls.append(" ".join([name, *argv[1:]]))
        self.envs.append(env)
        if name == "vcockpit.sh":
            return self.launch(argv[1])
        if name == "docker":
            return said(0, self.containers)
        if name == "git":
            assert "--no-optional-locks" in argv
            return said(0, HEAD if "rev-parse" in argv else self.changes)
        assert name == "vecu-step"
        lines = (
            Path(argv[2]).read_text().splitlines()
            if argv[1] == "--scenario"
            else [f"0 {argv[2]} 0"]
        )
        steps = [x.split() for x in lines if not x.startswith("#")]
        now = real_ns()
        return said(
            0,
            "".join(
                f"vecu-step: seq={i} set {s}={v} t_real_ns={now + i}\n"
                for i, (_, s, v) in enumerate(steps)
            ),
        )

    def spawn(self, argv: Sequence[str], env: Mapping[str, str], log: Path) -> int:
        del env
        name = log.name.removeprefix("collector-").removesuffix(".log")
        pid = 100 + len(self.calls) + len(list((self.root / "proc").iterdir()))
        self.process(pid, " ".join(argv))
        log.write_text(f"{name}: a reason\n")
        output = {"can": "can.log", "display": "display.jsonl"}.get(name, f"{name}.stamped.jsonl")
        if name != self.mute:
            (self.run_dir / output).write_text("header\n")
        return pid

    def ask(self, argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        assert timeout > 0
        options = ["ssh", "-p", "2223", "-i", KEY, "-o", "IdentitiesOnly=yes", "root@127.0.0.1"]
        assert list(argv[:-1]) == options
        commands = json.loads(guest.COMMANDS_FILE.read_text())
        (name,) = [n for n, c in commands.items() if c == argv[-1]]
        self.guest.append(name)
        usual = 1 if name in ("sampler_stop", "gauge_stop") else 0
        out = STATE_LINE if name == "sampler_fetch" else b""
        return subprocess.CompletedProcess(argv, self.guest_exit.get(name, usual), out, b"why")

    def kill(self, pid: int, number: int) -> None:
        self.killed.append((pid, number))
        if not self.stubborn:
            self.end(pid)

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def host(tmp_path: Path) -> Host:
    root, run_dir = tmp_path / "root", tmp_path / "run"
    net = root / "sys" / "class" / "net" / "vcan0"
    for path in (root / "proc", run_dir, net):
        path.mkdir(parents=True)
    (net / "flags").write_text("0x1041\n")
    return Host(root, run_dir)


def context(host: Host) -> tip.Context:
    env = {"VCOCKPIT_OSS": "/oss", "HOME": str(host.run_dir), "XDG_SESSION_TYPE": "x11"}
    env[guest.KEY_VARIABLE] = KEY
    return tip.Context(
        host.run_dir,
        env,
        call=host.call,
        spawn=host.spawn,
        ask=host.ask,
        sleep=host.sleep,
        clock=lambda: host.now,
        root=host.root,
        kill=host.kill,
    )


Verb = Callable[..., dict[str, Any]]


@pytest.fixture
def verb(host: Host, capsys: pytest.CaptureFixture[str]) -> Verb:
    """Run a verb as the core does; its JSON, checked against the exit status."""

    def run(name: str, *args: str) -> dict[str, Any]:
        code = tip.main(name, args, context(host))
        result: dict[str, Any] = json.loads(capsys.readouterr().out)
        assert (code == 0) == (result["status"] == "ok")
        return result

    return run


def test_a_whole_run(host: Host, verb: Verb) -> None:
    assert verb("start")["state"] == {"running": True}
    env = next(e for c, e in zip(host.calls, host.envs, strict=True) if c == "vcockpit.sh start")
    assert env["VCOCKPIT_RUN_DIR"] == str(host.run_dir / "vcockpit")
    assert (env["VCOCKPIT_VECU"], env["VCOCKPIT_GAUGE"]) == ("1", "default")
    assert (env["WESTON_WIDTH"], env["WESTON_HEIGHT"]) == ("2560", "1080")
    assert host.guest == ["sampler_start", "sampler_fetch"]
    assert (host.run_dir / "state-early.log").read_bytes() == STATE_LINE

    assert verb("start")["note"] == "already running"
    assert host.calls.count("vcockpit.sh start") == 1
    status = verb("status")
    assert {k: status[k] for k in ("qnx", "debian", "vecu")} == dict.fromkeys(tip.PARTS, "up")
    assert (status["running"], status["collectors_ended"]) == (True, [])

    pids = [
        c["pid"] for c in json.loads((host.run_dir / tip.RECORD).read_text())["collectors"].values()
    ]
    assert len(pids) == 4
    assert verb("stop")["state"] == {"running": False}
    assert host.killed == [(pid, signal.SIGTERM) for pid in pids]
    assert host.guest[2:] == ["sampler_stop", "sampler_fetch"]
    assert (host.run_dir / "native" / "qemu-qnx.log").read_text() == "boot\n"
    collected = verb("collect")
    assert [f["path"] for f in collected["files"]] == list(tip.PROBE_FILES)
    assert len(collected["native"]) == 2
    assert verb("stop")["note"] == "nothing started here"
    assert host.calls.count("vcockpit.sh stop") == 1
    assert verb("status")["running"] is False


def test_start_refuses_before_it_starts_anything(host: Host, verb: Verb) -> None:
    flags = host.root / "sys" / "class" / "net" / "vcan0" / "flags"
    flags.write_text("0x1040\n")
    assert "vcan0 is absent or down" in verb("start")["error"]
    flags.unlink()
    assert "vcan0 is absent or down" in verb("start")["error"]
    flags.write_text("0x1041\n")
    assert "usage" in verb("start", "fancy")["error"]
    assert host.calls == []
    assert not (host.run_dir / tip.RECORD).exists()


def test_a_refusal_of_the_launcher_leaves_nothing_to_stop(host: Host, verb: Verb) -> None:
    """A cockpit someone else runs is not ours to stop."""
    host.refuse, host.launcher_exit["start"] = True, 1
    assert "launcher: exit 1" in verb("start")["error"]
    assert verb("stop")["note"] == "nothing started here"
    assert host.calls == ["vcockpit.sh start"]


@pytest.mark.parametrize(
    ("fault", "why"),
    [
        ({"launcher_exit": {"start": 1}}, "launcher: exit 1"),
        ({"size": "2880x1080"}, "did not report 'output 2560x1080;'"),
        ({"mute": "display"}, "collector display did not start: display: a reason"),
        ({"guest_exit": {"sampler_start": 255}}, "guest: sampler_start: exit 255, not 0: why"),
    ],
)
def test_a_start_that_fails_half_way_can_be_stopped(
    host: Host, verb: Verb, fault: dict[str, Any], why: str
) -> None:
    for name, value in fault.items():
        setattr(host, name, value)
    assert why in verb("start")["error"]
    host.launcher_exit = {}
    assert verb("stop")["state"] == {"running": False}
    assert not host.up
    assert tip.left_over(context(host)) == []


def test_a_file_an_earlier_run_left_is_not_taken_for_a_collector_s(host: Host, verb: Verb) -> None:
    for name in tip.PROBE_FILES:
        (host.run_dir / name).write_text("a header of the run before\n")
    host.mute = "display"
    assert "collector display did not start" in verb("start")["error"]


def test_stop_goes_on_after_a_failure_and_reports_it(host: Host, verb: Verb) -> None:
    verb("start")
    pids = [int(p.name) for p in (host.root / "proc").iterdir()]
    host.end(min(pids))  # one collector died during the run
    host.guest_exit["sampler_stop"] = 0
    error = verb("stop")["error"]
    assert "guest: sampler_stop: exit 0, not 1" in error
    assert "collector can had ended before stop" in error
    assert not host.up
    assert len(host.killed) == 3
    assert verb("stop")["status"] == "ok"


def test_a_cockpit_that_does_not_stop_is_tried_again(host: Host, verb: Verb) -> None:
    verb("start")
    host.launcher_exit["stop"] = 1
    assert "launcher stop: exit 1" in verb("stop")["error"]
    host.launcher_exit["stop"] = 0
    assert verb("stop") == {"status": "ok", "state": {"running": False}}
    assert host.guest.count("sampler_stop") == 1


def test_survivors_are_reported_never_killed_by_name(host: Host, verb: Verb) -> None:
    verb("start")
    host.stubborn = True
    host.process(9000, "qemu-system-x86_64 -name qemu-qnx -m 4096")
    host.containers = "dash-test\nsomeone-elses\n"
    error = verb("stop")["error"]
    assert "collector can did not end within 2 s" in error
    assert "qemu-qnx (pid 9000)" in error
    assert "container dash-test" in error
    assert "someone-elses" not in error
    assert 9000 not in [pid for pid, _ in host.killed]
    assert "not a clean state" in verb("reset")["error"]


def test_a_pid_given_to_another_process_is_not_signalled(host: Host, verb: Verb) -> None:
    verb("start")
    pid = min(int(p.name) for p in (host.root / "proc").iterdir())
    host.end(pid)
    host.process(pid, "an editor", started=78)
    assert "collector can had ended before stop" in verb("stop")["error"]
    assert pid not in [p for p, _ in host.killed]


def test_stimulate_settles_then_reports_every_step(host: Host, verb: Verb) -> None:
    assert verb("stimulate")["error"] == "the cockpit is not running"
    verb("start")
    before = raw_ns()
    result = verb("stimulate", "a2-a3")
    after = raw_ns()
    assert [c.rpartition("/")[2] for c in host.calls if "vecu-step" in c] == [
        "settle.txt",
        "a2-a3.txt",
    ]
    assert (len(result["settle"]), len(result["steps"]), result["sent"]) == (5, 11, 16)
    assert result["steps"][0].items() >= {"signal": "turn_left", "value": 1}.items()
    assert [s["value"] for s in result["steps"][-3:]] == [4000, 9000, 12000]
    times = [s["t_ns"] for s in result["steps"]]
    assert times == sorted(times)
    assert before <= times[0] <= times[-1] <= after
    alone = verb("stimulate", "settle")
    assert (alone["settle"], alone["sent"]) == ([], 5)
    for bad in ("../x", "none"):
        assert "no scenario" in verb("stimulate", bad)["error"]


def test_realtime_is_placed_between_the_readings() -> None:
    before, after = (1000, 500), (2000, 1500)
    assert tip.on_raw(700, before, after) == 1200
    assert tip.on_raw(400, before, after) == 1000
    assert tip.on_raw(9999, before, after) == 2000
    assert tip.on_raw(400, before, (2000, 400)) == 1000  # realtime was set back


def test_the_ecu_stops_and_returns(host: Host, verb: Verb) -> None:
    verb("start")
    assert verb("inject", "vecu", "stop")["status"] == "ok"
    status = verb("status")
    assert (status["vecu"], status["running"]) == ("down", True)
    assert verb("revert", "vecu", "stop")["status"] == "ok"
    assert verb("status")["vecu"] == "up"
    assert "cannot be undone" in verb("revert", "gauge", "stop")["error"]


def test_the_ecus_silence_adds_up(host: Host, verb: Verb) -> None:
    verb("start")
    assert verb("status")["parts"] == {}
    log = host.run_dir / "can.log"
    lines = [
        "# anchor raw=1 real=1000000000 raw2=2 adj=0",
        "(1.000000) vcan0 100#0000 drops=0",
        "(1.100000) vcan0 100#0000 drops=0",
        "(1.200000) vcan0 300#0101010000 drops=0",
        "(2.100000) vcan0 100#0000 drops=0",
        "# anchor raw=1 real=2200000000 raw2=2 adj=0",
    ]
    log.write_text("\n".join(lines) + "\n")
    assert verb("status")["parts"] == {"vecu": {"quiet_ms": 1000}}
    log.write_text("\n".join([*lines, "# anchor raw=1 real=4100000000 raw2=2 adj=0"]) + "\n")
    assert verb("status")["parts"] == {"vecu": {"quiet_ms": 3000}}


def test_a_run_takes_one_gauge_fault(host: Host, verb: Verb) -> None:
    verb("start")
    assert "needs a run started with fault" in verb("inject", "gauge", "wrong-telltale")["error"]
    assert verb("inject", "gauge", "stop")["status"] == "ok"
    assert host.guest[-1] == "gauge_stop"
    assert "a run takes one fault" in verb("inject", "gauge", "stop")["error"]
    assert "usage" in verb("inject", "vecu", "explode")["error"]


def test_the_wrong_telltale_needs_its_gauge(host: Host, verb: Verb) -> None:
    verb("start", "fault-injection")
    env = next(e for c, e in zip(host.calls, host.envs, strict=True) if c == "vcockpit.sh start")
    assert env["VCOCKPIT_GAUGE"] == "fault-injection"
    assert "used another gauge" in verb("start")["error"]
    assert verb("inject", "gauge", "wrong-telltale")["status"] == "ok"
    assert host.guest[-1] == "gauge_wrong_telltale"


def test_describe_names_the_pinned_target(host: Host, verb: Verb) -> None:
    result = verb("describe")
    check(result, "fixture", PROFILE / "fixture.yaml", part="describe")
    assert result["target"] == {"name": "vcockpit", "version": HEAD}
    assert result["environment"]["binaries"] == {
        "qemu-system-x86_64": "/q/qemu",
        "automotive-dbus-proxy": "/p/proxy",
    }
    host.changes = " M README.md"
    assert "with local changes" in verb("describe")["error"]
    ctx = replace(context(host), env={})
    assert tip.main("describe", [], ctx) == 1


# The guest


def test_the_state_sampler_must_have_written(tmp_path: Path) -> None:
    def silent(argv: Sequence[str], _: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 0, b"", b"")

    with pytest.raises(guest.GuestError, match="wrote nothing"):
        collect_state.begin({guest.KEY_VARIABLE: KEY}, tmp_path, silent, lambda _: None)


ANSWERS = (
    "import sys\nn = 0\nfor _ in sys.stdin:\n    n += 1000000\n"
    "    print(f't_mono_ns={n} t_real_ns=1 commanded=absent', flush=True)\n"
)


def test_clock_exchanges_over_one_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(guest, "ssh", lambda _env, _name: ["python3", "-c", ANSWERS])
    pairs = guest.pairs({})
    assert [p["t_other"] for p in pairs] == [n * 1_000_000 for n in range(2, 7)]  # not the first
    assert all(p["t_ref_send"] < p["t_ref_recv"] for p in pairs)


@pytest.mark.parametrize(
    ("body", "why"),
    [("print('nonsense')", "not a sample"), ("import sys; sys.stdin.readline()", "session ended")],
)
def test_a_session_that_does_not_answer(
    monkeypatch: pytest.MonkeyPatch, body: str, why: str
) -> None:
    monkeypatch.setattr(guest, "ssh", lambda _env, _name: ["python3", "-c", body])
    with pytest.raises(guest.GuestError, match=why):
        guest.pairs({})


def test_only_a_known_clock_is_paired(verb: Verb) -> None:
    assert verb("pair", "other")["error"] == "usage: pair qnx-mono"


# The guest's key is used by its path and appears nowhere


def test_the_keys_path_comes_from_the_session(
    host: Host, capsys: pytest.CaptureFixture[str]
) -> None:
    assert guest.KEY_VARIABLE in declared("fixture.yaml")["environment"]
    for unset in ({}, {guest.KEY_VARIABLE: ""}):
        ctx = context(host)
        env = {k: v for k, v in ctx.env.items() if k != guest.KEY_VARIABLE} | unset
        assert tip.main("start", [], replace(ctx, env=env)) == 1
        assert (
            "VCOCKPIT_QNX_KEY (the path of the guest's key) is not set" in capsys.readouterr().out
        )
    assert host.calls == []
    assert not (host.run_dir / tip.RECORD).exists()


def test_no_message_names_the_keys_path(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    def refused(argv: Sequence[str], _: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(argv, 255, b"", f"no such identity: {KEY}: x".encode())

    def silent(argv: Sequence[str], timeout: float) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.TimeoutExpired(argv, timeout)

    assert tip.main("start", [], context(host)) == 0
    capsys.readouterr()
    for ask, why in ((refused, "no such identity: <key>: x"), (silent, "no answer within 20 s")):
        assert tip.main("inject", ["gauge", "stop"], replace(context(host), ask=ask)) == 1
        out, err = capsys.readouterr()
        assert why in out
        assert KEY not in out + err
        record = json.loads((host.run_dir / tip.RECORD).read_text())
        (host.run_dir / tip.RECORD).write_text(json.dumps({**record, "injected": []}))


KEY_HEADER = "BEGIN OPENSSH" + " PRIVATE KEY"


def files_with_a_key(root: Path) -> list[Path]:
    """Files under a directory that hold a private key's header line."""
    wanted = KEY_HEADER.encode()
    return [p for p in sorted(root.rglob("*")) if p.is_file() and wanted in p.read_bytes()]


def test_no_key_in_what_a_run_leaves(host: Host, verb: Verb) -> None:
    verb("start")
    verb("stop")
    asked = os.environ.get("HOPBOUND_KEY_SCAN", "")
    for root in (host.run_dir, PROFILE, *(Path(p) for p in asked.split(os.pathsep) if p)):
        assert files_with_a_key(root) == []
    planted = host.run_dir / "leak.log"
    planted.write_text(f"-----{KEY_HEADER}-----\n")
    assert files_with_a_key(host.run_dir) == [planted]
