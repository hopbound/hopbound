# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Command-line entry point: ``hopbound <verb>``."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable
from pathlib import Path

from hopbound.instrument.files import VERSION, HopboundFileError, load

Handler = Callable[[argparse.Namespace], int]


def _validate(args: argparse.Namespace) -> int:
    document = load(Path(args.file))
    print(f"{args.file}: valid hopbound/{document.kind}/{VERSION}")
    return 0


def build_parser() -> tuple[argparse.ArgumentParser, dict[str, Handler]]:
    """Return the parser and the handler for each verb."""
    parser = argparse.ArgumentParser(prog="hopbound", description="Per-hop timing evidence.")
    verbs = parser.add_subparsers(dest="verb", required=True)
    handlers: dict[str, Handler] = {}

    validate = verbs.add_parser("validate", help="validate any Hopbound file against its schema")
    validate.add_argument("file")
    handlers["validate"] = _validate
    return parser, handlers


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run one verb; errors go to stderr with exit status 1."""
    parser, handlers = build_parser()
    args = parser.parse_args(argv)
    try:
        return handlers[args.verb](args)
    except HopboundFileError as exc:
        print(f"hopbound {args.verb}: {exc}", file=sys.stderr)
        return 1
