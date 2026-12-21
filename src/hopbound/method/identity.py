# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Lei Zhou
"""What a record says it was made from: the profile's content and the state it was in, and the
Hopbound that made the measurement.

A profile inside a git work tree must be committed: every file under it tracked and equal to
``HEAD``. Anything else (modified, staged, deleted, untracked, or ignored by git, which can still
change what a script does) is refused by name, or, when the caller asks for it, recorded as
``uncommitted`` with the names. A profile outside any work tree is recorded as such.
``__pycache__`` directories never count.

Files are compared with ``HEAD`` by content and executable bit, not through ``git status``: index
flags and cached file times cannot hide a change. git is only read: no shell, a timeout, no optional
locks, and no ``GIT_*`` variable of the caller (a hook's, say) to point it at another repository.
"""

from __future__ import annotations

import hashlib
import os
import stat
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any

import hopbound
from hopbound.method.plan import PlanError, hash_entries, regular_files

CLEAN, UNCOMMITTED = "clean", "uncommitted"
NOT_VERSIONED = "not under version control"
GIT_TIMEOUT_S = 60
CACHE_DIR = "__pycache__"
SHA1_HEX = 40
EXECUTABLE = "100755"  # git's mode of an executable file


def _git(directory: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    """Run one read-only git command in a directory."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        return subprocess.run(  # noqa: S603 -- DEV-001
            ["git", "--no-optional-locks", *args],  # noqa: S607 -- DEV-002
            cwd=directory,
            env=env,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PlanError(f"{directory}: in a git work tree, but git cannot run: {exc}") from exc


def _names(directory: Path, *args: str) -> list[str]:
    """The NUL-separated output of a git command that must succeed."""
    done = _git(directory, *args)
    if done.returncode != 0:
        said = done.stderr.decode("utf-8", "replace").strip()
        raise PlanError(f"{directory}: git {args[0]} failed: {said}")
    return [os.fsdecode(name) for name in done.stdout.split(b"\0") if name]


def content(directory: Path) -> dict[str, bytes]:
    """Every regular file on disk by relative path, ``__pycache__`` and the repository's own
    ``.git`` left out; a symlink anywhere is refused."""
    found = {}
    for path in regular_files(directory):
        relative = path.relative_to(directory)
        if CACHE_DIR not in relative.parts[:-1] and relative.parts[0] != ".git":
            found[relative.as_posix()] = path.read_bytes()
    return found


def content_sha256(directory: Path) -> str:
    """The profile hash of a record that has a ``profile_state``."""
    return _digest(content(directory))


def _digest(files: Mapping[str, bytes]) -> str:
    return hash_entries((name, hashlib.sha256(data).hexdigest()) for name, data in files.items())


def _blob(data: bytes, like: str) -> str:
    """git's id for a file's content, in the repository's own hash."""
    named = b"blob %d\0" % len(data) + data
    if len(like) == SHA1_HEX:
        return hashlib.sha1(named, usedforsecurity=False).hexdigest()
    return hashlib.sha256(named).hexdigest()


@dataclass(frozen=True)
class Tree:
    """A directory against the commit it belongs to."""

    files: Mapping[str, bytes]  # on disk
    commit: str | None  # None: no work tree, or one without a commit
    versioned: bool  # inside a work tree
    tracked: bool  # at least one of its files is in the commit
    differs: tuple[str, ...]  # files not in the commit as they are on disk, sorted


def look(directory: Path) -> Tree:
    """Compare a directory with ``HEAD``."""
    directory = directory.resolve()
    files = content(directory)
    if not any((parent / ".git").exists() for parent in (directory, *directory.parents)):
        return Tree(files, None, False, False, ())
    if _git(directory, "rev-parse", "--is-inside-work-tree").stdout.strip() != b"true":
        said = _git(directory, "status").stderr.decode("utf-8", "replace").strip()
        raise PlanError(f"{directory}: its git repository cannot be read: {said}")
    head = _git(directory, "rev-parse", "--verify", "--quiet", "HEAD^{commit}")
    if head.returncode != 0:
        return Tree(files, None, True, False, tuple(sorted(files)))
    commit = head.stdout.decode("ascii").strip()
    blobs, programs = {}, set()
    for entry in _names(directory, "ls-tree", "-r", "-z", commit, "--", "."):
        described, name = entry.split("\t", 1)
        mode, _, blobs[name] = described.split()
        if mode == EXECUTABLE:
            programs.add(name)
    changed = _names(
        directory,
        *("diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "--relative", "-z"),
        *(commit, "--", "."),
    )
    differs = {name for name in changed if not _cached(name)}
    differs |= {name for name in blobs if name not in files and not _cached(name)}
    for name, data in files.items():
        runs = bool((directory / name).stat().st_mode & stat.S_IXUSR)
        if blobs.get(name) != _blob(data, commit) or runs != (name in programs):
            differs.add(name)
    return Tree(files, commit, True, bool(blobs), tuple(sorted(differs)))


def _cached(name: str) -> bool:
    return CACHE_DIR in name.split("/")[:-1]


def profile_identity(profile: Path, uncommitted: bool = False) -> dict[str, Any]:
    """The record's ``profile_*`` fields; a profile that is not committed is refused unless
    ``uncommitted`` is asked for."""
    tree = look(profile)
    found: dict[str, Any] = {"profile_sha256": _digest(tree.files)}
    if not tree.versioned:
        return {**found, "profile_state": NOT_VERSIONED}
    if not tree.differs:
        return {**found, "profile_state": CLEAN}
    names = [os.fsencode(name).decode("utf-8", "backslashreplace") for name in tree.differs]
    if not uncommitted:
        raise PlanError(
            f"{profile}: not as committed: {', '.join(names)}; commit or remove them, or "
            "pass --uncommitted (such a record is no evidence)"
        )
    return {**found, "profile_state": UNCOMMITTED, "profile_uncommitted": names}


def instrument_identity(package: Path | None = None) -> dict[str, str]:
    """The Hopbound that measures: version, commit and state. An uncommitted one is recorded,
    never refused. An installed copy inside someone else's work tree has no commit of its own."""
    tree = look(package or Path(hopbound.__file__).parent)
    try:
        version = {"version": metadata.version("hopbound")}
    except metadata.PackageNotFoundError:
        version = {"version": "unknown"}  # run from its source, not installed
    if tree.commit is None or not tree.tracked:
        return {**version, "state": NOT_VERSIONED}
    state = UNCOMMITTED if tree.differs else CLEAN
    return {**version, "commit": tree.commit, "state": state}
