# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Command-line entry point: ``hopbound <verb>``."""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hopbound.fixture.conform import conform_profile, passed, write_results
from hopbound.fixture.pairing import with_live_pairs
from hopbound.fixture.runner import ActionResult, Fixture, FixtureError, says_running
from hopbound.instrument import comply, stat
from hopbound.instrument.capture import Options, Seams, Target, capture, finalized_by_stop
from hopbound.instrument.decode import decode, load_bundle, uncorrelated, write_outputs
from hopbound.instrument.files import VERSION, HopboundFileError, load
from hopbound.instrument.host import read_host, write_host
from hopbound.method.loop import VERIFIED, loop, selftest
from hopbound.method.identity import content_sha256
from hopbound.method.plan import load_plan, profile_sha256
from hopbound.method.presence import RESULT, PresenceOptions, presence
from hopbound.method.run import RunOptions, run

Handler = Callable[[argparse.Namespace], int]


def _validate(args: argparse.Namespace) -> int:
    document = load(Path(args.file))
    print(f"{args.file}: valid hopbound/{document.kind}/{VERSION}")
    return 0


def fresh_dir(path: Path) -> Path:
    """Create a run directory; refuse one that exists and is not empty."""
    if path.exists() and any(path.iterdir()):
        raise HopboundFileError(f"{path}: exists and is not empty")
    path.mkdir(parents=True, exist_ok=True)
    return path


RUNS_DIR_ENV = "HOPBOUND_RUNS_DIR"
DEFAULT_RUNS_DIR = "hopbound-runs"


RUNS_HELP = (
    "where a run directory is created when --out is absent "
    f"(default: ${RUNS_DIR_ENV}, else {DEFAULT_RUNS_DIR}/)"
)

UNCOMMITTED_HELP = (
    "run a profile that is not as committed, for development; the record names the files and "
    "is no evidence"
)


def runs_dir(flag: str | None = None) -> Path:
    """Where run directories go: ``--runs-dir``, else ``$HOPBOUND_RUNS_DIR``, else
    ``hopbound-runs/`` in the working directory."""
    return Path(flag or os.environ.get(RUNS_DIR_ENV) or DEFAULT_RUNS_DIR)


def default_run_dir(prefix: str, runs: str | None = None) -> Path:
    """``<runs directory>/<prefix>-<UTC time>``."""
    return runs_dir(runs) / f"{prefix}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"


def _conform(args: argparse.Namespace) -> int:
    profile = Path(args.profile)
    out = fresh_dir(Path(args.out) if args.out else default_run_dir("conform", args.runs_dir))
    fixture = Fixture.load(profile)
    results = conform_profile(fixture, out) if fixture else []
    write_results(results, out / "conformance")
    for result in results:
        reason = f"  ({result.detail['reason']})" if result.skipped else ""
        print(f"{result.layer:10} {result.item:34} {result.result.upper()}{reason}")
        for line in result.detail.get("lines", ()):
            print(f"{'':10} {line}")
    ok = passed(results)
    print(f"conform {profile}: {'PASS' if ok else 'FAIL'} ({out})")
    return 0 if ok else 1


def _list(args: argparse.Namespace) -> int:
    probes = load(Path(args.profile) / "probes.yaml", expect="probes").data
    print(f"reference clock: {probes['reference_clock']}")
    for domain in probes["domains"]:
        print(
            f"domain {domain['id']}: kind {domain['kind']}, clock {domain['clock']}, "
            f"binding {domain['binding']}"
        )
    for probe in probes["probes"]:
        extra = " (declared unobserved)" if probe.get("unobserved") else ""
        print(
            f"probe {probe['id']}: domain {probe['domain']}, source {probe['source']}, "
            f"args {probe.get('args', {})}{extra}"
        )
    return 0


def _actions(result: ActionResult) -> list[dict[str, Any]]:
    if not result.ok:
        raise FixtureError(f"{result.verb} {' '.join(result.args)}: {result.data}")
    return [{"verb": result.verb, "args": list(result.args), "status": str(result.data["status"])}]


def _live_seams(fixture: Fixture | None, probes: dict[str, Any], run_dir: Path | None) -> Seams:
    """The host's readers, pairing clocks through the fixture when it can."""
    if fixture is None or run_dir is None:
        return Seams()
    return with_live_pairs(
        Seams(), fixture, probes, lambda verb, *given: fixture.run(verb, given, run_dir)
    )


def _print_probes(out: Path, bundle: dict[str, Any]) -> None:
    """Counts per probe, then what each adapter reports."""
    for probe_id, counts in bundle["counts"].items():
        print(
            f"{probe_id}: events {counts['events']}, lost {counts['lost']}, "
            f"silent {counts['silent']}"
        )
    if bundle["chain"] is None:
        return
    for probe_id, report in sorted(decode(out, bundle).reports.items()):
        for line in report:
            print(f"{probe_id}: {line}")


def _capture(args: argparse.Namespace) -> int:
    profile = Path(args.profile)
    probes = load(profile / "probes.yaml", expect="probes").data
    chain_path = profile / "chain.yaml"
    chain = load(chain_path, expect="chain").data if chain_path.exists() else None
    env_dir = os.environ.get("HOPBOUND_RUN_DIR")
    run_dir = Path(args.run_dir) if args.run_dir else (Path(env_dir) if env_dir else None)
    loads: list[tuple[str, str]] = []
    for spec in args.load:
        aggressor, sep, level = spec.partition(":")
        if not (aggressor and sep and level):
            raise HopboundFileError(f"--load takes <aggressor>:<level>, got '{spec}'")
        loads.append((aggressor, level))
    finalized = finalized_by_stop(probes)
    needed = args.stimulate or loads or finalized
    fixture = Fixture.load(profile) if needed or run_dir is not None else None
    if (args.stimulate or loads) and (fixture is None or run_dir is None):
        raise HopboundFileError(
            "--stimulate and --load need the profile's fixture and a run directory"
        )
    if finalized and (fixture is None or run_dir is None):
        raise HopboundFileError(
            "a probe is finalized_by stop: capture needs the profile's fixture and a run directory"
        )

    def during() -> list[dict[str, Any]]:
        done: list[dict[str, Any]] = []
        if fixture is None or run_dir is None:
            return done
        for aggressor, level in loads:
            done += _actions(fixture.run("load", (aggressor, level), run_dir))
        if args.stimulate:
            done += _actions(fixture.run("stimulate", (), run_dir))
        return done

    def after() -> list[dict[str, Any]]:
        """Every step is attempted; each failure is printed, and the first is raised at the end."""
        done: list[dict[str, Any]] = []
        if fixture is None or run_dir is None:
            return done
        steps: list[tuple[str, tuple[str, ...]]] = [("load", (a, "idle")) for a, _ in loads]
        if finalized:  # the probe file is complete only after stop: stop before the copy
            steps.append(("stop", ()))
        first: FixtureError | None = None
        for verb, given in steps:
            try:
                done += _actions(fixture.run(verb, given, run_dir))
            except FixtureError as exc:
                print(f"hopbound capture: after the window: {exc}", file=sys.stderr)
                first = first or exc
        if first is not None:
            raise first
        return done

    def running() -> bool | str | None:
        if fixture is None or run_dir is None or not fixture.offers("status"):
            return None
        result = fixture.run("status", (), run_dir)
        _actions(result)  # a status that fails is an error
        return says_running(result.data)

    out = Path(args.out)
    options = Options(during, after, running, _live_seams(fixture, probes, run_dir))
    bundle = capture(Target(probes, chain, run_dir), args.window, out, options)
    calibration = bundle["calibration"]
    print(
        f"calibration: {calibration['verdict']}"
        + "".join(f"\n  {r}" for r in calibration["reasons"])
    )
    _print_probes(out, bundle)
    print(f"bundle: {out}")
    return 0


def _stat(args: argparse.Namespace) -> int:
    for line in stat.lines(stat.summary(Path(args.bundle))):
        print(line)
    return 0


def _ledger(args: argparse.Namespace) -> int:
    refused = uncorrelated(load_bundle(Path(args.bundle)))
    if refused is not None:
        raise HopboundFileError(f"{args.bundle}: {refused}")
    outputs = write_outputs(Path(args.bundle))
    print(f"ledger: {outputs.ledger}\nevents: {outputs.events}\nclocks: {outputs.clocks}")
    return 0


def _comply(args: argparse.Namespace) -> int:
    given = Path(args.record)
    path = given / "record.json" if given.is_dir() else given
    record = load(path, expect="record").data
    manifest = record["manifest"]
    profile = Path(manifest.get("target", {}).get("profile", Path(manifest["chain"]).parent))
    contracts = comply.load_contracts(
        Path(args.contracts) if args.contracts else profile / "contracts.yaml"
    )
    views = [comply.view(path.parent, entry) for entry in record["captures"]]
    first = path.parent / record["captures"][0]["bundle"] / "bundle.json"
    chain = load(first, expect="bundle").data["chain"]  # the chain as captured
    criteria = manifest.get("decision", {}).get("pass", [])
    branch_of = {p["contract"]: p["branch"] for p in criteria if "branch" in p}
    rows = comply.comply(contracts, chain, views, branch_of)
    identity = record["identity"]
    rule = (
        content_sha256 if "profile_state" in identity else profile_sha256
    )  # the rule it was made by
    if args.contracts or rule(profile) != identity["profile_sha256"]:
        print("note: these contracts were not part of the profile as it was when the run was made")
    _print_rows(rows)
    print(f"compliance: {comply.write_compliance(contracts, rows, path.parent)}")
    return 0


def _print_rows(rows: list[dict[str, Any]]) -> None:
    for line in comply.lines(rows):
        print(line)


def _run(args: argparse.Namespace) -> int:
    plan = load_plan(Path(args.manifest))
    out = fresh_dir(Path(args.out) if args.out else default_run_dir("run", args.runs_dir))
    record = run(plan, out, RunOptions(uncommitted=args.uncommitted))
    for entry in record["captures"]:
        reasons = "; ".join(entry["calibration"]["reasons"])
        print(
            f"{entry['arm']} r{entry['repetition']}: calibration {entry['calibration']['verdict']}"
            + (f" ({reasons})" if reasons else "")
        )
    _print_rows(record["compliance"])
    print(f"record: {out / 'record.json'} (tags: {', '.join(record['provenance']['tags'])})")
    return 0


def _loop(args: argparse.Namespace) -> int:
    """A finished loop exits 0 whatever its verdict: ``no verdict`` is an answer too."""
    plan = load_plan(Path(args.manifest))
    out = fresh_dir(Path(args.out) if args.out else default_run_dir("loop", args.runs_dir))
    record = loop(plan, out, RunOptions(uncommitted=args.uncommitted))
    _print_rows(record["compliance"])
    for found in record["attribution"]:
        print(f"{found['compared']} against control, attributed: {found['attributed']}")
        for hop in found["hops"]:
            print(
                f"  {hop['hop']}: shift {hop['shift_ns']} ns, noise rule {hop['bound_ns']} ns: "
                f"{hop['result']}"
            )
    for control in record["controls"]:
        print(f"control: {control['id']} on {control['hop']}")
    _print_verification(record, out)
    return 0


def _print_verification(record: dict[str, Any], out: Path) -> None:
    verification = record["verification"]
    print(f"verification: {verification['outcome']} ({verification['reason']})")
    print(f"record: {out / 'record.json'} (tags: {', '.join(record['provenance']['tags'])})")


def _selftest(args: argparse.Namespace) -> int:
    plan = load_plan(Path(args.manifest))
    out = fresh_dir(Path(args.out) if args.out else default_run_dir("selftest", args.runs_dir))
    options = RunOptions(uncommitted=args.uncommitted)
    record = selftest(plan, out, options, progress=lambda line: print(line, flush=True))
    _print_verification(record, out)
    return 0 if record["verification"]["outcome"] == VERIFIED else 1


def _host(args: argparse.Namespace) -> int:
    document = read_host(args.binary, search=[Path(d) for d in args.search])
    path = write_host(document, Path(args.out))
    for binary in document["binaries"]:
        found = binary.get("build_id") or "no build id" if binary["found"] else binary["reason"]
        print(f"{binary['name']}: {found}")
    print(f"host: {path}")
    return 0


NS_PER_S = 1_000_000_000


def _presence(args: argparse.Namespace) -> int:
    """Exit 0 only when every check passes."""
    out = fresh_dir(Path(args.out) if args.out else default_run_dir("presence", args.runs_dir))
    options = PresenceOptions(uncommitted=args.uncommitted)
    result = presence(Path(args.profile), out, args.check, options)
    for one in result["checks"]:
        print(f"{one['id']}: {one['status'].upper()}  {one['capability']}")
        for reason in one["reasons"]:
            print(f"  {reason}")
        for number, taken in enumerate(one["captures"], 1):
            actions = taken["actions"]
            took = (actions[-1]["end_ns"] - actions[0]["start_ns"]) / NS_PER_S
            print(
                f"  cycle {number}: {took:.1f} s from start to stop (operational, not a result); "
                f"calibration {taken['calibration']['verdict']}"
            )
    print(f"presence: {out / RESULT} (tags: {', '.join(result['provenance']['tags'])})")
    return 0 if all(c["status"] == "pass" for c in result["checks"]) else 1


def _presence_verbs(
    verbs: argparse._SubParsersAction[argparse.ArgumentParser], handlers: dict[str, Handler]
) -> None:
    """``host`` and ``presence``."""
    host = verbs.add_parser(
        "host", help="read what this host lets an instrument do: kernel, tracefs, binaries"
    )
    host.add_argument("binary", nargs="*", help="programs to identify (default: a declared list)")
    host.add_argument("--out", default="host.json", help="the file to write (default: host.json)")
    host.add_argument(
        "--search", action="append", default=[], metavar="DIR", help="look here too, after PATH"
    )
    handlers["host"] = _host

    present = verbs.add_parser(
        "presence", help="check that the target offers what the profile says; exit 0 if all pass"
    )
    present.add_argument("profile")
    present.add_argument("--check", help="run this check only")
    present.add_argument("--out", help="run directory (created; refused if not empty)")
    present.add_argument("--runs-dir", help=RUNS_HELP)
    present.add_argument("--uncommitted", action="store_true", help=UNCOMMITTED_HELP)
    handlers["presence"] = _presence


def build_parser() -> tuple[argparse.ArgumentParser, dict[str, Handler]]:
    """Return the parser and the handler for each verb."""
    parser = argparse.ArgumentParser(prog="hopbound", description="Per-hop timing evidence.")
    verbs = parser.add_subparsers(dest="verb", required=True)
    handlers: dict[str, Handler] = {}

    listing = verbs.add_parser(
        "list", help="print the domains, clocks, bindings and probes of a profile"
    )
    listing.add_argument("profile")
    handlers["list"] = _list

    cap = verbs.add_parser(
        "capture",
        help="capture one window into a read-only bundle, inside the calibration bracket",
    )
    cap.add_argument("profile")
    cap.add_argument(
        "--for", dest="window", type=float, required=True, metavar="SECONDS", help="window length"
    )
    cap.add_argument(
        "--out", required=True, help="bundle directory (created; refused if not empty)"
    )
    cap.add_argument(
        "--run-dir",
        help="the target's run directory (default: $HOPBOUND_RUN_DIR); "
        "relative probe files resolve here",
    )
    cap.add_argument(
        "--stimulate", action="store_true", help="run the fixture's stimulate inside the window"
    )
    cap.add_argument(
        "--load",
        action="append",
        default=[],
        metavar="AGGRESSOR:LEVEL",
        help="fixture load inside the window",
    )
    handlers["capture"] = _capture

    st = verbs.add_parser(
        "stat",
        help="verdict, per-probe counts, per-hop count/min/median/max",
        epilog=stat.LOST_RULE,
    )
    st.add_argument("bundle")
    handlers["stat"] = _stat

    led = verbs.add_parser(
        "ledger", help="write ledger.jsonl, events.jsonl and clocks.json beside a bundle"
    )
    led.add_argument("bundle")
    handlers["ledger"] = _ledger

    runner = verbs.add_parser("run", help="run every arm of a manifest and write one record")
    runner.add_argument("manifest")
    runner.add_argument("--out", help="run directory (created; refused if not empty)")
    runner.add_argument("--runs-dir", help=RUNS_HELP)
    runner.add_argument("--uncommitted", action="store_true", help=UNCOMMITTED_HELP)
    handlers["run"] = _run

    for verb, handler, about in (
        ("loop", _loop, "profile, attribute, control and verify, from a contract violation"),
        ("selftest", _selftest, "repeat the loop on a planted cause; exit 0 when all are met"),
    ):
        method = verbs.add_parser(verb, help=about)
        method.add_argument("manifest")
        method.add_argument("--out", help="run directory (created; refused if not empty)")
        method.add_argument("--runs-dir", help=RUNS_HELP)
        method.add_argument("--uncommitted", action="store_true", help=UNCOMMITTED_HELP)
        handlers[verb] = handler

    mask = verbs.add_parser(
        "comply", help="check a run's ledgers against the profile's timing contracts"
    )
    mask.add_argument("record", help="a run directory or its record.json")
    mask.add_argument("--contracts", help="contract file (default: the profile's contracts.yaml)")
    handlers["comply"] = _comply

    validate = verbs.add_parser("validate", help="validate any Hopbound file against its schema")
    validate.add_argument("file")
    handlers["validate"] = _validate

    _presence_verbs(verbs, handlers)
    conform = verbs.add_parser(
        "conform", help="run the conformance check on an integration profile"
    )
    conform.add_argument("profile")
    conform.add_argument("--out", help="run directory (created; refused if not empty)")
    conform.add_argument("--runs-dir", help=RUNS_HELP)
    handlers["conform"] = _conform
    return parser, handlers


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run one verb; errors go to stderr with exit status 1."""
    parser, handlers = build_parser()
    args = parser.parse_args(argv)
    try:
        return handlers[args.verb](args)
    except (HopboundFileError, FixtureError) as exc:
        print(f"hopbound {args.verb}: {exc}", file=sys.stderr)
        return 1
