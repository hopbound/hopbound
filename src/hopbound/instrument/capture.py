# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""``capture``: the calibration bracket around one window, and the bundle it leaves.

Order: before the window (floor and environment, clock pairing, probes armed), the window,
right after it clock pairing, while the target is still up, then the ``after`` hook, the
environment and the counts. ``capture`` starts nothing by itself; fixture
actions that belong inside the window (stimulus, load) come in through ``Options``. Raw files
are copied whole after the window; decoding keeps only events inside it. The bundle's files are
made read-only.

Probes finalised at ``stop`` (``finalized_by: stop``): their file is complete only after the
target stops, so the caller runs the fixture's ``stop`` in the ``after`` hook, before the copy.
Its clock is asserted when that file is read: a file refused then makes the verdict ``fail``.
Any other probe may arm on the recorded fallback (``armed_at_read``): it is then recorded as
armed, and the fallback and its reason are calibration reasons (verdict at best ``degraded``).

A target that stopped running is not measured. When ``Options.running`` can tell, it is asked
right before the window (not running: refused) and right after it, before ``after`` (not running:
verdict ``fail``). An answer that is neither yes nor no counts as not running, with what is wrong
as the reason. When asking or pairing after the window fails, ``after`` still runs before the error
is raised.

The window is marked on the profile's reference clock: ``host-mono`` (CLOCK_MONOTONIC) or
``host-raw`` (CLOCK_MONOTONIC_RAW, which time discipline does not adjust).

Clock pairs: a non-reference clock is paired through a probe of source ``pairs`` in a domain on
that clock. The pairs obtained before and after the window are written into ``raw/`` (one JSON
object per line: phase, t_ref_send, t_other, t_ref_recv), so every decode refits them exactly. A
pairing that fails (``PairingFailed``) leaves its clock unaligned, with the reason.

Seams for tests: the floor reader, environment reader, pair source, arm check and reference
clock reader are parameters.
"""

from __future__ import annotations

import contextlib
import datetime
import os
import shutil
import statistics
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any

from hopbound.instrument.adapters import ADAPTERS, ARM_CHECKS, ARM_REASONS, ARMED_AT_READ
from hopbound.instrument.clocks import Pair, calibrate
from hopbound.instrument.decode import (
    PAIRS_SOURCE,
    decode,
    domain_clocks,
    read_pairs,
    resolution,
    sha256_file,
)
from hopbound.instrument.files import HopboundFileError, check, dump_json, timing_problem

FLOOR_READS = 10_000
THERMAL_LIMIT_MILLI_C = 10_000  # 10 degC, declared threshold, not tuned
READ_ONLY = 0o444
NS_PER_S = 1_000_000_000
DEFAULT_TAGS = ("virtual",)
STOPPED = "the target was not running at the end of the window"
REFERENCE_CLOCKS = MappingProxyType(
    {"host-mono": time.CLOCK_MONOTONIC, "host-raw": time.CLOCK_MONOTONIC_RAW}
)

EnvReader = Callable[[], dict[str, Any]]
FloorReader = Callable[[str], dict[str, Any]]
PairSource = Callable[[Mapping[str, Any], Path | None, str], list[Pair]]
ArmCheck = Callable[[Mapping[str, Any], Path | None], str]
Hook = Callable[[], list[dict[str, Any]]]


class CaptureRefused(HopboundFileError):
    """The window was not opened (or the inputs are refused)."""


class PairingFailed(Exception):
    """Clock pairing that gave no pairs; the message is the reason the clock stays unaligned."""


def _clock_id(clock: str) -> int:
    clock_id = REFERENCE_CLOCKS.get(clock)
    if clock_id is None:
        raise CaptureRefused(f"no floor reader for reference clock '{clock}'")
    return clock_id


def reference_reader(clock: str) -> Callable[[], int]:
    """Reads a profile's reference clock, integer ns."""
    clock_id = _clock_id(clock)
    return lambda: time.clock_gettime_ns(clock_id)


def read_floor(clock: str) -> dict[str, Any]:
    """The software floor of the reference clock: resolution, smallest step, median read cost."""
    clock_id = _clock_id(clock)
    reads = [time.clock_gettime_ns(clock_id) for _ in range(FLOOR_READS)]
    steps = [b - a for a, b in zip(reads, reads[1:], strict=False)]
    nonzero = [s for s in steps if s > 0]
    return {
        "clock": clock,
        "getres_ns": round(time.clock_getres(clock_id) * NS_PER_S),
        "reads": FLOOR_READS,
        "min_step_ns": min(nonzero) if nonzero else 0,
        "median_read_ns": statistics.median_low(steps),
    }


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _int(text: str | None) -> int | None:
    try:
        return int(text) if text is not None else None
    except ValueError:
        return None


def read_environment() -> dict[str, Any]:
    """Host conditions: governor, current frequency (recorded only), SMT, kernel, boot id,
    thermal zones (milli-degC), load average (recorded only)."""
    cpus = sorted(Path("/sys/devices/system/cpu").glob("cpu[0-9]*"), key=lambda p: int(p.name[3:]))
    zones = sorted(
        Path("/sys/class/thermal").glob("thermal_zone[0-9]*"), key=lambda p: int(p.name[12:])
    )
    return {
        "governor": {c.name: _read(c / "cpufreq/scaling_governor") for c in cpus},
        "cur_freq_khz": {c.name: _int(_read(c / "cpufreq/scaling_cur_freq")) for c in cpus},
        "smt": _read(Path("/sys/devices/system/cpu/smt/control")),
        "kernel": os.uname().release,
        "boot_id": _read(Path("/proc/sys/kernel/random/boot_id")),
        "thermal_milli_c": {z.name: _int(_read(z / "temp")) for z in zones},
        "loadavg": list(os.getloadavg()),
    }


def probe_path(probe: Mapping[str, Any], run_dir: Path | None) -> Path | None:
    """The probe's native file: ``args.file``, relative paths against the run directory."""
    name = probe.get("args", {}).get("file")
    if name is None:
        return None
    path = Path(name)
    if path.is_absolute():
        return path
    if run_dir is None:
        raise CaptureRefused(
            f"probe {probe['id']}: relative file '{name}' and no run directory "
            "(--run-dir or HOPBOUND_RUN_DIR)"
        )
    return run_dir / path


def arm_check(probe: Mapping[str, Any], path: Path | None) -> str:
    """Probe armed: the source of a probe is active (per adapter)."""
    checker = ARM_CHECKS.get(probe["source"])
    if checker is None or path is None or timing_problem(probe) is not None:
        return "not_armed"
    return checker(path, probe)


def finalized_by_stop(probes: Mapping[str, Any]) -> bool:
    """True when a probe's file is complete only after the target's ``stop``."""
    return any(p.get("finalized_by") == "stop" for p in probes["probes"])


def _arm_reason(probe: Mapping[str, Any], path: Path | None) -> str:
    problem = timing_problem(probe)
    if problem is not None:
        return f" ({problem})"
    explain = ARM_REASONS.get(probe["source"])
    return f" ({explain(path, probe)})" if explain is not None and path is not None else ""


def pair_source(probe: Mapping[str, Any], path: Path | None, phase: str) -> list[Pair]:
    """Clock pairing: the pairs of one phase, from a replayed pairs file."""
    if path is None or not path.is_file():
        return []
    return read_pairs(path)[phase]


@dataclass
class Observation:
    """What a capture observed, before assembly into a bundle."""

    window: tuple[int, int]
    floor: dict[str, Any]
    env_pre: dict[str, Any]
    env_post: dict[str, Any]
    armed: dict[str, str]
    files: dict[str, Path]
    pairs: dict[str, dict[str, list[Pair]]] = field(default_factory=dict)
    fixture_actions: list[dict[str, Any]] = field(default_factory=list)
    tags: Sequence[str] = DEFAULT_TAGS
    created: str | None = None
    stopped: str | None = None  # why the target does not count as running after the window
    unpaired: dict[str, str] = field(default_factory=dict)  # pairs probe -> why pairing failed


VERDICT_FIELDS = ("boot_id", "kernel", "governor", "smt")
THERMAL = "thermal_milli_c"


def _thermal_moved(pre: Mapping[str, Any], post: Mapping[str, Any]) -> list[str]:
    before, after = pre.get(THERMAL) or {}, post.get(THERMAL) or {}
    moved = []
    for zone in sorted(set(before) & set(after)):
        a, b = before[zone], after[zone]
        if isinstance(a, int) and isinstance(b, int) and abs(b - a) > THERMAL_LIMIT_MILLI_C:
            moved.append(zone)
    return moved


def environment_moves(
    pre: Mapping[str, Any], post: Mapping[str, Any]
) -> tuple[list[str], list[str]]:
    """Fields that moved: those that set the verdict (``changed``) and the rest
    (``informative``)."""
    moved = sorted(k for k in set(pre) | set(post) if pre.get(k) != post.get(k))
    setting = {k for k in VERDICT_FIELDS if k in moved}
    if _thermal_moved(pre, post):
        setting.add(THERMAL)
    return [k for k in moved if k in setting], [k for k in moved if k not in setting]


def verdict(
    env_pre: Mapping[str, Any],
    env_post: Mapping[str, Any],
    mappings: Sequence[Mapping[str, Any]],
    probes: Mapping[str, Mapping[str, Any]],
    failures: Sequence[str] = (),
) -> tuple[str, list[str]]:
    """The calibration verdict and its reasons (rules fixed by the spec, in this order).
    ``failures``: what else, seen by the caller, makes the verdict ``fail``."""
    fail = [f"{k} changed" for k in ("boot_id", "kernel") if env_pre.get(k) != env_post.get(k)]
    fail += failures
    if fail:
        return "fail", fail
    reasons = [f"{k} changed" for k in ("governor", "smt") if env_pre.get(k) != env_post.get(k)]
    reasons += [
        f"thermal {zone} moved more than 10 degC" for zone in _thermal_moved(env_pre, env_post)
    ]
    reasons += [f"clock {m['clock']}: {m['reason']}; unaligned" for m in mappings if not m["agree"]]
    for probe_id in sorted(probes):
        entry = probes[probe_id]
        if entry["silent"] and entry["armed"] != "declared_unobserved":
            reasons.append(f"probe {probe_id} silent")
        for count in ("lost", "out_of_span", "no_pairs"):
            if entry[count]:
                reasons.append(f"probe {probe_id} {count} {entry[count]}")
    return ("degraded", reasons) if reasons else ("ok", [])


def _pairs_text(phases: Mapping[str, list[Pair]]) -> str:
    return "".join(
        dump_json(
            {
                "phase": phase,
                "t_ref_send": p.t_ref_send,
                "t_other": p.t_other,
                "t_ref_recv": p.t_ref_recv,
            }
        )
        for phase in ("pre", "post")
        for p in phases.get(phase, [])
    )


def assemble(
    out: Path, probes: Mapping[str, Any], chain: Mapping[str, Any] | None, obs: Observation
) -> dict[str, Any]:
    """Copy raw files, decode the window, compute calibration and write a read-only bundle."""
    raw_dir = out / "raw"
    raw_dir.mkdir(parents=True)
    by_id = {p["id"]: p for p in probes["probes"]}
    raws: list[dict[str, Any]] = []
    for probe_id in sorted(obs.files):
        source, path = by_id[probe_id]["source"], obs.files[probe_id]
        if source == PAIRS_SOURCE or not path.is_file():
            continue
        target = raw_dir / f"{probe_id}{path.suffix or '.raw'}"
        shutil.copyfile(path, target)
        raws.append(
            {
                "path": f"raw/{target.name}",
                "format": source,
                "sha256": sha256_file(target),
                "probe": probe_id,
            }
        )
    for probe_id in sorted(obs.pairs):
        target = raw_dir / f"{probe_id}.pairs.jsonl"
        target.write_text(_pairs_text(obs.pairs[probe_id]), encoding="utf-8")
        raws.append(
            {
                "path": f"raw/{target.name}",
                "format": PAIRS_SOURCE,
                "sha256": sha256_file(target),
                "probe": probe_id,
            }
        )
    start, end = obs.window
    reference = probes["reference_clock"]
    bundle: dict[str, Any] = {
        "schema": "hopbound/bundle/v0",
        "created": obs.created
        or datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "window": {
            "start_ns": start,
            "end_ns": end,
            "duration_s": (end - start) / NS_PER_S,
            "clock": reference,
        },
        "probes": probes,
        "chain": chain,
        "fixture_actions": obs.fixture_actions,
        "environment": obs.env_pre,
        "raw": raws,
        "provenance": {"tags": list(obs.tags)},
    }
    res_ref = int(obs.floor["getres_ns"])
    clocks = domain_clocks(probes)
    mappings = []
    for probe_id in sorted(obs.pairs):
        phases, clock = obs.pairs[probe_id], clocks[probe_id]
        cal = calibrate(
            phases.get("pre", []),
            phases.get("post", []),
            reference,
            clock,
            res_ref=res_ref,
            res_other=resolution(probes, clock),
        )
        why = obs.unpaired.get(probe_id)
        mappings.append(
            {
                "clock": clock,
                "pre": cal.pre.entry(),
                "post": cal.post.entry(),
                "agree": cal.agree,
                "reason": f"{cal.reason} ({why})" if why is not None else cal.reason,
            }
        )
    no_pairs: list[str] = []
    failures = [obs.stopped] if obs.stopped else []
    if chain is not None:
        decoded = decode(out, bundle, res_ref)
        counts = {
            p: {
                "events": c.events,
                "lost": c.lost,
                "out_of_span": c.out_of_span,
                "no_pairs": c.no_pairs,
                "silent": c.silent,
            }
            for p, c in decoded.counts.items()
        }
        bundle["clocks"] = [decoded.maps[c].entry() for c in sorted(decoded.maps)]
        no_pairs = list(decoded.no_pairs)
        failures += [
            f"probe {p} refused at read: {why}"
            for p, why in sorted(decoded.refused.items())
            if by_id[p].get("finalized_by") == "stop"
        ]
    else:
        counts = {}
        bundle["clocks"] = []
    for probe_id, probe in by_id.items():
        if probe["source"] in ADAPTERS and probe_id not in counts:
            counts[probe_id] = {
                "events": 0,
                "lost": 0,
                "out_of_span": 0,
                "no_pairs": 0,
                "silent": True,
            }
    bundle["counts"] = counts
    armed = {p: "armed" if s == ARMED_AT_READ else s for p, s in obs.armed.items()}
    cal_probes = {p: {**counts[p], "armed": armed.get(p, "not_armed")} for p in sorted(counts)}
    result, reasons = verdict(obs.env_pre, obs.env_post, mappings, cal_probes, failures)
    fallbacks = [
        f"probe {p} armed on the fallback: clock not asserted at arm time; asserted at read"
        for p, s in sorted(obs.armed.items())
        if s == ARMED_AT_READ
    ]
    if fallbacks:
        reasons = [*reasons, *fallbacks]
        result = "degraded" if result == "ok" else result
    changed, informative = environment_moves(obs.env_pre, obs.env_post)
    bundle["calibration"] = {
        "floor": obs.floor,
        "mappings": mappings,
        "no_pairs": no_pairs,
        "probes": cal_probes,
        "environment": {
            "pre": obs.env_pre,
            "post": obs.env_post,
            "changed": changed,
            "informative": informative,
        },
        "verdict": result,
        "reasons": reasons,
    }
    check(bundle, "bundle", out / "bundle.json")
    (out / "bundle.json").write_text(dump_json(bundle), encoding="utf-8")
    for path in [*raw_dir.iterdir(), out / "bundle.json"]:
        path.chmod(READ_ONLY)
    return bundle


@dataclass
class Seams:
    """Injected readers (defaults read the host). ``clock`` None: the profile's reference clock."""

    floor: FloorReader = read_floor
    environment: EnvReader = read_environment
    pairs: PairSource = pair_source
    arm: ArmCheck = arm_check
    clock: Callable[[], int] | None = None
    sleep: Callable[[float], None] = time.sleep


@dataclass(frozen=True)
class Target:
    """What is captured: the profile's probes and chain, and the target's run directory."""

    probes: Mapping[str, Any]
    chain: Mapping[str, Any] | None
    run_dir: Path | None


@dataclass
class Options:
    """Fixture actions inside and right after the window, whether the target runs (None: it does
    not say; a text: its answer is unusable, and why), seams and provenance tags."""

    during: Hook | None = None
    after: Hook | None = None
    running: Callable[[], bool | str | None] = lambda: None
    seams: Seams = field(default_factory=Seams)
    tags: Sequence[str] = DEFAULT_TAGS


def _down(answer: bool | str | None, words: str) -> str | None:
    """Why the target does not count as running; None when it does, or does not say."""
    if isinstance(answer, str):
        return answer
    return words if answer is False else None


@dataclass
class _Pairing:
    """Pairs every paired clock, phase by phase; a pairing that fails is kept as the reason."""

    source: PairSource
    probes: Sequence[Mapping[str, Any]]
    paths: Mapping[str, Path | None]
    pairs: dict[str, dict[str, list[Pair]]] = field(default_factory=dict)
    failed: dict[str, str] = field(default_factory=dict)

    def phase(self, name: str) -> None:
        """Pair every clock once."""
        for probe in self.probes:
            probe_id = probe["id"]
            try:
                found = self.source(probe, self.paths[probe_id], name)
            except PairingFailed as exc:
                found = []
                self.failed.setdefault(probe_id, f"{name}: {exc}")
            self.pairs.setdefault(probe_id, {})[name] = found


def _end(options: Options, pairing: _Pairing) -> tuple[str | None, list[dict[str, Any]]]:
    """Right after the window: ask whether the target still runs, pair the clocks while it is up,
    then the ``after`` hook, which runs even when one of these fails; that first error is then the
    one raised."""
    try:
        stopped = _down(options.running(), STOPPED)
        pairing.phase("post")
    except BaseException:
        if options.after:
            with contextlib.suppress(Exception):
                options.after()
        raise
    return stopped, options.after() if options.after else []


def capture(
    target: Target, window_s: float, out: Path, options: Options | None = None
) -> dict[str, Any]:
    """Run the bracket and the window; return the bundle written to ``out``."""
    options = options or Options()
    seams, probes, run_dir = options.seams, target.probes, target.run_dir
    if not window_s > 0:
        raise CaptureRefused(f"window must be > 0 s, got {window_s}")
    if out.exists() and any(out.iterdir()):
        raise CaptureRefused(f"{out} exists and is not empty")
    paths = {p["id"]: probe_path(p, run_dir) for p in probes["probes"]}
    reference = probes["reference_clock"]
    clocks = domain_clocks(probes)
    pair_probes = [
        p for p in probes["probes"] if p["source"] == PAIRS_SOURCE and clocks[p["id"]] != reference
    ]
    for probe in pair_probes:
        try:
            resolution(probes, clocks[probe["id"]])
        except HopboundFileError as exc:
            raise CaptureRefused(f"{exc}; window not opened") from exc
    # before the window: floor, environment, clock pairing, probes armed
    floor = seams.floor(reference)
    env_pre = seams.environment()
    pairing = _Pairing(seams.pairs, pair_probes, paths)
    pairing.phase("pre")
    armed: dict[str, str] = {}
    for probe in probes["probes"]:
        if probe["source"] == PAIRS_SOURCE:
            continue
        armed[probe["id"]] = (
            "declared_unobserved"
            if probe.get("unobserved")
            else seams.arm(probe, paths[probe["id"]])
        )
    not_armed = sorted(p for p, state in armed.items() if state == "not_armed")
    if not_armed:
        by_id = {p["id"]: p for p in probes["probes"]}
        named = [p + _arm_reason(by_id[p], paths[p]) for p in not_armed]
        raise CaptureRefused(
            f"probe(s) not armed before the window: {', '.join(named)}; window not opened"
        )
    down = _down(options.running(), "the target is not running")
    if down:
        raise CaptureRefused(f"{down}; window not opened")
    # the window
    clock = seams.clock or reference_reader(reference)
    start = clock()
    actions = options.during() if options.during else []
    remaining = window_s - (clock() - start) / NS_PER_S
    if remaining > 0:
        seams.sleep(remaining)
    end = clock()
    stopped, undone = _end(options, pairing)
    actions += undone
    # after the window: environment (counts come from decoding the copied files)
    env_post = seams.environment()
    out.mkdir(parents=True, exist_ok=True)
    files = {p: path for p, path in paths.items() if path is not None}
    obs = Observation(
        (start, end), floor, env_pre, env_post, armed, files, pairing.pairs, actions, options.tags
    )
    obs.stopped = stopped
    obs.unpaired = pairing.failed
    return assemble(out, probes, target.chain, obs)
