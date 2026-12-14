# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Command-line entry point: ``hopbound <verb>``."""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from pathlib import Path

from hopbound.fixture.conform import conform_fixture, write_results
from hopbound.fixture.runner import Fixture, FixtureError
from hopbound.instrument.files import VERSION, HopboundFileError, load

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


def default_run_dir(prefix: str) -> Path:
    """``hopbound-runs/<prefix>-<UTC time>`` under the working directory."""
    return Path("hopbound-runs") / f"{prefix}-{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}"


def _conform(args: argparse.Namespace) -> int:
    profile = Path(args.profile)
    out = fresh_dir(Path(args.out) if args.out else default_run_dir("conform"))
    fixture = Fixture.load(profile)
    results = conform_fixture(fixture, out) if fixture else []
    write_results(results, out / "conformance")
    for result in results:
        print(f"{result.layer:10} {result.item:34} {'PASS' if result.passed else 'FAIL'}")
    passed = bool(results) and all(r.passed for r in results)
    print(f"conform {profile}: {'PASS' if passed else 'FAIL'} ({out})")
    return 0 if passed else 1


def build_parser() -> tuple[argparse.ArgumentParser, dict[str, Handler]]:
    """Return the parser and the handler for each verb."""
    parser = argparse.ArgumentParser(prog="hopbound", description="Per-hop timing evidence.")
    verbs = parser.add_subparsers(dest="verb", required=True)
    handlers: dict[str, Handler] = {}

    validate = verbs.add_parser("validate", help="validate any Hopbound file against its schema")
    validate.add_argument("file")
    handlers["validate"] = _validate

    conform = verbs.add_parser(
        "conform", help="run the conformance check on an integration profile"
    )
    conform.add_argument("profile")
    conform.add_argument("--out", help="run directory (created; refused if not empty)")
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
