# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Conformance check: the profile's TIP verbs behave as the protocol requires, and one capture
of the target decodes as the instrument requires.

Fixture items: ``describe`` validates; every declared verb exists and returns JSON with a status;
``start``/``status``/``stop`` are idempotent (twice each); ``inject``/``revert`` and
``apply``/``revert`` round-trip, judged on the effect: the counter the injection declares rises
over a probe window under the cause, and does not after ``revert`` or under the control. The
state ``status`` reads back is recorded, not judged: whoever set a value also reads it back. An
injection declared not revertible has no round trip: it is skipped, and a line says so.
Every declared load level runs; ``collect`` checksums match the bundle's ``raw``; after
``stimulate``, every boundary with ``observed: true`` has events.

An item with nothing to exercise (no injection, control or load declared, or ``collect`` not
offered) is recorded ``skip`` with the reason "not offered"; the check passes when no item fails
and the lifecycle and instrument items ran.

Instrument items, on one capture (the target started, ``stimulate`` inside the window, ``stop``
right after it, so the copied files are final): every probe produces events or is declared
unobserved; the checksums verify; decoding twice gives byte-identical output.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.fixture.pairing import with_live_pairs
from hopbound.fixture.runner import (
    ActionResult,
    Fixture,
    FixtureError,
    revertible,
    says_running,
)
from hopbound.instrument import conformance
from hopbound.instrument.capture import Options, Seams, Target, capture
from hopbound.instrument.files import HopboundFileError, check, dump_json, load

CONFORM_WINDOW_S = 3.0
EFFECT_PROBE_S = 2.0


@dataclass(frozen=True)
class ItemResult:
    """The outcome of one conformance item."""

    layer: str
    item: str
    passed: bool
    detail: dict[str, Any]
    skipped: bool = False

    @property
    def result(self) -> str:
        """``pass``, ``fail`` or ``skip``."""
        if self.skipped:
            return "skip"
        return "pass" if self.passed else "fail"

    def as_json(self) -> dict[str, Any]:
        """The item as written to the run directory."""
        return {
            "layer": self.layer,
            "item": self.item,
            "result": self.result,
            "detail": self.detail,
        }


class NotOffered(Exception):
    """The profile offers nothing this item could exercise."""


NOT_OFFERED = "not offered"
REQUIRED_ITEMS = frozenset(
    {
        "start-status-stop-idempotent",
        "probes-produce-events",
        "checksums-verify",
        "decode-twice-identical",
    }
)


def _offered(session: Session, declared: str, verbs: tuple[str, ...]) -> None:
    """Skip the item when there is nothing to exercise: nothing of ``declared`` in the fixture
    (a declaration whose verb is missing is not skipped: it fails when run), or, with no
    ``declared``, none of ``verbs`` offered."""
    spec, fixture = session.fixture.spec, session.fixture
    if declared and not spec.get(declared):
        raise NotOffered(f"{NOT_OFFERED}: no {declared} declared")
    if not declared and not any(fixture.offers(v) for v in verbs):
        raise NotOffered(f"{NOT_OFFERED}: {', '.join(verbs)}")


@dataclass
class Session:
    """Runs actions for the check and keeps every invocation for the 'returns JSON' item."""

    fixture: Fixture
    run_dir: Path
    calls: list[dict[str, Any]] = field(default_factory=list)
    bundle: Path | None = None
    capture_error: str | None = None
    sleep: Callable[[float], None] = time.sleep

    def act(self, verb: str, *args: str) -> ActionResult:
        """Run one action; record it; raise FixtureError when it cannot run."""
        try:
            result = self.fixture.run(verb, args, self.run_dir)
        except FixtureError as exc:
            self.calls.append(
                {"verb": verb, "args": list(args), "json_status": None, "error": str(exc)}
            )
            raise
        self.calls.append(
            {
                "verb": verb,
                "args": list(args),
                "json_status": result.data["status"],
                "exit": result.returncode,
            }
        )
        return result


Check = Callable[[Session], tuple[bool, dict[str, Any]]]


def _describe(session: Session) -> tuple[bool, dict[str, Any]]:
    result = session.act("describe")
    try:
        check(
            result.data,
            "fixture",
            session.fixture.profile_dir / "fixture.yaml",
            "describe",
            " (describe)",
        )
    except HopboundFileError as exc:
        return False, {"error": str(exc)}
    return result.ok, {"describe": result.data}


def _verbs_exist(session: Session) -> tuple[bool, dict[str, Any]]:
    problems = {}
    for verb in session.fixture.verbs:
        try:
            session.fixture.script(verb)
        except FixtureError as exc:
            problems[verb] = str(exc)
    return not problems, {"declared": list(session.fixture.verbs), "problems": problems}


def _lifecycle(session: Session) -> tuple[bool, dict[str, Any]]:
    session.act("reset")
    starts = [session.act("start").ok for _ in range(2)]
    up = [session.act("status").data.get("running") for _ in range(2)]
    stops = [session.act("stop").ok for _ in range(2)]
    down = [session.act("status").data.get("running") for _ in range(2)]
    passed = all(starts) and up == [True, True] and all(stops) and down == [False, False]
    return passed, {
        "start_ok": starts,
        "running_after_start": up,
        "stop_ok": stops,
        "running_after_stop": down,
    }


def _counter(status: Mapping[str, Any], effect: Mapping[str, str]) -> int:
    parts = status.get("parts")
    counters = parts.get(effect["part"]) if isinstance(parts, dict) else None
    value = counters.get(effect["counter"]) if isinstance(counters, dict) else None
    if not isinstance(value, int):
        raise FixtureError(f"status reports no counter {effect['part']}.{effect['counter']}")
    return value


def _shows(probe: Mapping[str, Any], effect: Mapping[str, Any]) -> bool:
    """The cause is at work: its counter moved by at least what the profile declares (default 1)."""
    return bool(probe["moved"] >= effect.get("at_least", 1))


def _probe(session: Session, effect: Mapping[str, str]) -> dict[str, Any]:
    """How far the effect's counter moves over one probe window, and the state read back."""
    before = _counter(session.act("status").data, effect)
    session.sleep(EFFECT_PROBE_S)
    status = session.act("status").data
    return {"moved": _counter(status, effect) - before, "state": status.get("state")}


def _not_revertible(point: Mapping[str, Any]) -> str:
    once = ", once per run" if point.get("once_per_run") else ""
    return f"{point['point']} {point['kind']}: skipped round trip: declared not revertible{once}"


def _inject_revert(session: Session) -> tuple[bool, dict[str, Any]]:
    """The cause shows in its counter while injected, and no longer after ``revert``."""
    _offered(session, "injections", ("inject", "revert"))
    declared = session.fixture.spec.get("injections", [])
    lines = [_not_revertible(i) for i in declared if not revertible(i)]
    points = [i for i in declared if revertible(i)]
    if not points:
        raise NotOffered("; ".join(lines))
    trips = []
    session.act("start")
    for point in points:
        spot, effect = (point["point"], point["kind"]), point.get("effect")
        trip: dict[str, Any] = {"action": ["inject", *spot], "effect": effect, "observed": False}
        trips.append(trip)
        did = session.act("inject", *spot).ok
        if effect is not None:
            trip["during"] = _probe(session, effect)
        undid = session.act("revert", *spot).ok
        if effect is None:
            trip["error"] = "the injection declares no effect to observe"
            continue
        trip["after"] = _probe(session, effect)
        moved = _shows(trip["during"], effect) and not _shows(trip["after"], effect)
        trip["observed"] = did and undid and moved
    session.act("stop")
    detail: dict[str, Any] = {"round_trips": trips, **({"lines": lines} if lines else {})}
    return all(t["observed"] for t in trips), detail


def _apply_revert(session: Session) -> tuple[bool, dict[str, Any]]:
    """A control is judged with a cause active, the one injected at the control's component (else
    the first declared): applied, it stops the cause's counter; reverted, the counter moves."""
    _offered(session, "controls", ("apply", "revert"))
    declared = session.fixture.spec.get("injections", [])
    injections = [i for i in declared if "effect" in i and revertible(i)]
    if not injections:
        return False, {"error": "no injection with a declared effect to judge a control by"}
    trips = []
    session.act("start")
    for control in session.fixture.spec.get("controls", []):
        at = [i for i in injections if i["point"] == control.get("component")]
        chosen = (at or injections)[0]
        cause, effect = (chosen["point"], chosen["kind"]), chosen["effect"]
        session.act("inject", *cause)
        did = session.act("apply", control["id"]).ok
        during = _probe(session, effect)
        undid = session.act("revert", control["id"]).ok
        after = _probe(session, effect)
        session.act("revert", *cause)
        observed = did and undid and not _shows(during, effect) and _shows(after, effect)
        trips.append(
            {
                "action": ["apply", control["id"]],
                "with_injection": list(cause),
                "effect": effect,
                "during": during,
                "after": after,
                "observed": observed,
            }
        )
    session.act("stop")
    return bool(trips) and all(t["observed"] for t in trips), {"round_trips": trips}


def _loads(session: Session) -> tuple[bool, dict[str, Any]]:
    _offered(session, "loads", ("load",))
    runs = []
    session.act("start")
    for aggressor in session.fixture.spec.get("loads", []):
        for level in [*aggressor["levels"], "idle"]:
            runs.append(
                {
                    "load": aggressor["id"],
                    "level": level,
                    "ok": session.act("load", aggressor["id"], level).ok,
                }
            )
    session.act("stop")
    return bool(runs) and all(r["ok"] for r in runs), {"runs": runs}


def _record(result: ActionResult) -> list[dict[str, Any]]:
    return [{"verb": result.verb, "args": list(result.args), "status": str(result.data["status"])}]


def _bundle(session: Session) -> Path:
    """Capture once: start, window with ``stimulate`` inside, ``stop`` right after the window."""
    if session.bundle is not None:
        return session.bundle
    if session.capture_error is not None:
        raise FixtureError(session.capture_error)
    profile = session.fixture.profile_dir
    out = session.run_dir.parent / "bundle"
    try:
        probes = load(profile / "probes.yaml", expect="probes").data
        chain = load(profile / "chain.yaml", expect="chain").data
        session.act("reset")
        session.act("start")
        stimulate = session.fixture.offers("stimulate")
        options = Options(
            during=lambda: _record(session.act("stimulate")) if stimulate else [],
            after=lambda: _record(session.act("stop")),
            running=lambda: says_running(session.act("status").data),
            seams=with_live_pairs(Seams(), session.fixture, probes, session.act),
        )
        capture(Target(probes, chain, session.run_dir), CONFORM_WINDOW_S, out, options)
    except (HopboundFileError, FixtureError) as exc:
        session.capture_error = f"capture for conformance failed: {exc}"
        raise FixtureError(session.capture_error) from exc
    finally:
        session.act("stop")
    session.bundle = out
    return out


def _collect(session: Session) -> tuple[bool, dict[str, Any]]:
    _offered(session, "", ("collect",))
    bundle = _bundle(session)
    files = session.act("collect").data.get("files", [])
    probes = load(session.fixture.profile_dir / "probes.yaml", expect="probes").data["probes"]
    by_file = {p["args"]["file"]: p["id"] for p in probes if "file" in p.get("args", {})}
    compared = []
    for entry in files:
        probe = by_file.get(entry["path"])
        recorded = conformance.raw_checksum(bundle, probe) if probe else None
        compared.append(
            {
                **entry,
                "probe": probe,
                "bundle_sha256": recorded,
                "match": recorded == entry["sha256"],
            }
        )
    uncollected = sorted(set(by_file.values()) - {c["probe"] for c in compared})
    passed = bool(compared) and all(c["match"] for c in compared) and not uncollected
    return passed, {"files": compared, "probes_not_collected": uncollected}


def _stimulated(session: Session) -> tuple[bool, dict[str, Any]]:
    return conformance.observed_boundaries_have_events(_bundle(session))


def _instrument(check_bundle: Callable[[Path], tuple[bool, dict[str, Any]]]) -> Check:
    def item(session: Session) -> tuple[bool, dict[str, Any]]:
        return check_bundle(_bundle(session))

    return item


def _all_json(session: Session) -> tuple[bool, dict[str, Any]]:
    bad = [c for c in session.calls if c.get("json_status") is None]
    verbs = sorted({c["verb"] for c in session.calls})
    unused = sorted(set(session.fixture.verbs) - set(verbs))
    return not bad and not unused, {
        "invocations": len(session.calls),
        "verbs": verbs,
        "never_called": unused,
    }


FIXTURE_ITEMS: tuple[tuple[str, Check], ...] = (
    ("verbs-exist", _verbs_exist),
    ("describe-validates", _describe),
    ("start-status-stop-idempotent", _lifecycle),
    ("inject-revert-round-trip", _inject_revert),
    ("apply-revert-round-trip", _apply_revert),
    ("loads-run", _loads),
    ("collect-checksums-match-bundle", _collect),
    ("stimulate-observed-boundaries-have-events", _stimulated),
)
INSTRUMENT_ITEMS: tuple[tuple[str, Check], ...] = (
    ("probes-produce-events", _instrument(conformance.probes_produce_events)),
    ("checksums-verify", _instrument(conformance.checksums_verify)),
    ("decode-twice-identical", _instrument(conformance.decode_twice_identical)),
)
LAST_ITEMS: tuple[tuple[str, Check], ...] = (("every-verb-returns-json-status", _all_json),)


def run_items(
    session: Session, items: tuple[tuple[str, Check], ...], layer: str
) -> list[ItemResult]:
    """Run items in order; an action that cannot run fails its item, never the whole check."""
    results = []
    for name, item in items:
        try:
            passed, detail = item(session)
        except NotOffered as exc:
            results.append(ItemResult(layer, name, True, {"reason": str(exc)}, skipped=True))
            continue
        except (FixtureError, HopboundFileError) as exc:
            passed, detail = False, {"error": str(exc)}
        results.append(ItemResult(layer, name, passed, detail))
    return results


def passed(results: list[ItemResult]) -> bool:
    """No item failed, and the lifecycle and instrument items ran (were not skipped)."""
    ran = {r.item for r in results if not r.skipped}
    return bool(results) and all(r.passed for r in results) and ran >= REQUIRED_ITEMS


def conform_profile(fixture: Fixture, run_dir: Path) -> list[ItemResult]:
    """Run both parts; always leave the target stopped and reset."""
    session = Session(fixture, run_dir / "target")
    try:
        return [
            *run_items(session, FIXTURE_ITEMS, "fixture"),
            *run_items(session, INSTRUMENT_ITEMS, "instrument"),
            *run_items(session, LAST_ITEMS, "fixture"),
        ]
    finally:
        for verb in ("stop", "reset"):
            if fixture.offers(verb):
                session.act(verb)


def write_results(results: list[ItemResult], out: Path) -> None:
    """One JSON file per item in ``out`` (canonical JSON)."""
    out.mkdir(parents=True, exist_ok=True)
    for result in results:
        (out / f"{result.layer}-{result.item}.json").write_text(
            dump_json(result.as_json()), encoding="utf-8"
        )
