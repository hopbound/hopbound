# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Conformance check, fixture part: the profile's TIP verbs behave as the protocol requires.

Items: ``describe`` validates; every declared verb exists and returns JSON with a status;
``start``/``status``/``stop`` are idempotent (twice each); ``inject``/``revert`` and
``apply``/``revert`` round-trip, judged on the target state ``status`` reads back before, during
and after; every declared load level runs; ``collect`` checksums match the files.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hopbound.fixture.runner import ActionResult, Fixture, FixtureError
from hopbound.instrument.files import HopboundFileError, check, dump_json


@dataclass(frozen=True)
class ItemResult:
    """The outcome of one conformance item."""

    layer: str
    item: str
    passed: bool
    detail: dict[str, Any]

    def as_json(self) -> dict[str, Any]:
        """The item as written to the run directory."""
        return {
            "layer": self.layer,
            "item": self.item,
            "result": "pass" if self.passed else "fail",
            "detail": self.detail,
        }


@dataclass
class Session:
    """Runs actions for the check and keeps every invocation for the 'returns JSON' item."""

    fixture: Fixture
    run_dir: Path
    calls: list[dict[str, Any]] = field(default_factory=list)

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

    def state(self) -> object:
        """The target state that ``status`` reads back."""
        return self.act("status").data.get("state")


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


def _round_trip(session: Session, do: tuple[str, ...], undo: tuple[str, ...]) -> dict[str, Any]:
    before = session.state()
    did = session.act(*do).ok
    during = session.state()
    undid = session.act(*undo).ok
    after = session.state()
    return {
        "action": list(do),
        "undo": list(undo),
        "ok": did and undid,
        "before": before,
        "during": during,
        "after": after,
        "changed_then_restored": did and undid and during != before and after == before,
    }


def _inject_revert(session: Session) -> tuple[bool, dict[str, Any]]:
    trips = []
    session.act("start")
    for point in session.fixture.spec.get("injections", []):
        spot = (point["point"], point["kind"])
        trips.append(_round_trip(session, ("inject", *spot), ("revert", *spot)))
    session.act("stop")
    return bool(trips) and all(t["changed_then_restored"] for t in trips), {"round_trips": trips}


def _apply_revert(session: Session) -> tuple[bool, dict[str, Any]]:
    """A control is judged with the first declared injection active, so lifting a cause shows."""
    trips = []
    injections = session.fixture.spec.get("injections", [])
    session.act("start")
    cause = (injections[0]["point"], injections[0]["kind"]) if injections else None
    if cause:
        session.act("inject", *cause)
    for control in session.fixture.spec.get("controls", []):
        trips.append(_round_trip(session, ("apply", control["id"]), ("revert", control["id"])))
    if cause:
        session.act("revert", *cause)
    session.act("stop")
    passed = bool(trips) and all(t["changed_then_restored"] for t in trips)
    return passed, {"with_injection": list(cause) if cause else None, "round_trips": trips}


def _loads(session: Session) -> tuple[bool, dict[str, Any]]:
    runs = []
    session.act("start")
    for load in session.fixture.spec.get("loads", []):
        for level in [*load["levels"], "idle"]:
            runs.append(
                {
                    "load": load["id"],
                    "level": level,
                    "ok": session.act("load", load["id"], level).ok,
                }
            )
    session.act("stop")
    return bool(runs) and all(r["ok"] for r in runs), {"runs": runs}


def _collect(session: Session) -> tuple[bool, dict[str, Any]]:
    session.act("start")
    session.act("stimulate")
    session.act("stop")
    files = session.act("collect").data.get("files", [])
    mismatches = [
        f["path"]
        for f in files
        if hashlib.sha256((session.run_dir / f["path"]).read_bytes()).hexdigest() != f["sha256"]
    ]
    return bool(files) and not mismatches, {"files": files, "mismatches": mismatches}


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
    ("collect-checksums", _collect),
    ("every-verb-returns-json-status", _all_json),
)


def run_items(
    session: Session, items: tuple[tuple[str, Check], ...], layer: str
) -> list[ItemResult]:
    """Run items in order; an action that cannot run fails its item, never the whole check."""
    results = []
    for name, item in items:
        try:
            passed, detail = item(session)
        except FixtureError as exc:
            passed, detail = False, {"error": str(exc)}
        results.append(ItemResult(layer, name, passed, detail))
    return results


def conform_fixture(fixture: Fixture, run_dir: Path) -> list[ItemResult]:
    """Run the fixture part; always leave the target stopped and reset."""
    session = Session(fixture, run_dir / "target")
    try:
        return run_items(session, FIXTURE_ITEMS, "fixture")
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
