# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""Command-line entry point: ``hopbound <verb>``."""

from __future__ import annotations

import argparse


def main(argv: list[str] | None = None) -> int:
    """Parse the command line and run one verb."""
    parser = argparse.ArgumentParser(prog="hopbound")
    parser.parse_args(argv)
    return 0
