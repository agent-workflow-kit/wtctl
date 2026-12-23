"""``repos.<id>.bootstrap.detect``: bootstrap steps derived from known lockfiles.

The table below is an allow-list: a step is chosen by the *name* of a lockfile that is a regular
file in the root of the commit being checked out, never by anything in a file's content. Each
lockfile maps to one exact argv (no shell) with a frozen or locked install mode, so the install
does not rewrite the lockfile. Within one ecosystem group the first present lockfile wins (one
tool per group); the groups run in the order of ``TABLE``.

The commit tree is read with ``git ls-tree`` (never the file system), so a lockfile that is a
symlink (mode 120000), a submodule or a directory is ignored and nothing outside the tree is
followed.
"""

from __future__ import annotations

import dataclasses
import os
import tempfile
from collections.abc import Sequence
from typing import Any

from .config import BootstrapStep

DEFAULT_TIMEOUT = 600
MAX_TREE_BYTES = 8 * 1024 * 1024  # a root listing past this is not read (treated as unreadable)


@dataclasses.dataclass(frozen=True)
class Entry:
    group: str
    lockfile: str
    argv: tuple[str, ...]


# Order matters: groups run in the order they first appear; inside a group the first lockfile
# present wins. Documented in docs/interface.md (Bootstrap detection).
TABLE: tuple[Entry, ...] = (
    Entry("node", "pnpm-lock.yaml", ("pnpm", "install", "--frozen-lockfile")),
    Entry("node", "package-lock.json", ("npm", "ci")),
    Entry("python", "uv.lock", ("uv", "sync", "--frozen")),
    Entry("python", "poetry.lock", ("poetry", "install", "--no-interaction")),
    Entry("rust", "Cargo.lock", ("cargo", "fetch", "--locked")),
    Entry("go", "go.sum", ("go", "mod", "download")),
)

_REGULAR_MODES = frozenset({"100644", "100755"})


@dataclasses.dataclass(frozen=True)
class Detected:
    lockfile: str
    step: BootstrapStep


def table_rows() -> list[dict[str, Any]]:
    """The table as ``{group, lockfile, argv}`` rows, in precedence order (for ``validate``)."""
    return [{"group": e.group, "lockfile": e.lockfile, "argv": list(e.argv)} for e in TABLE]


def parse_root_files(raw: bytes) -> set[str]:
    """Names of the regular files in ``git ls-tree -z`` output (one tree level)."""
    out: set[str] = set()
    for rec in raw.split(b"\0"):
        meta, sep, name = rec.partition(b"\t")
        if not sep:
            continue
        parts = meta.split(b" ")
        if len(parts) != 3 or parts[1] != b"blob":
            continue
        if parts[0].decode("ascii", "replace") in _REGULAR_MODES:
            out.add(name.decode("utf-8", "surrogateescape"))
    return out


def detect(files: set[str]) -> list[Detected]:
    """The detected steps for the regular root files ``files``."""
    seen: set[str] = set()
    found: list[Detected] = []
    for e in TABLE:
        if e.group in seen or e.lockfile not in files:
            continue
        seen.add(e.group)
        step = BootstrapStep(argv=list(e.argv), timeout=DEFAULT_TIMEOUT)
        found.append(Detected(e.lockfile, step))
    return found


def read_root_files(git: Any, treeish: str, **git_kwargs: Any) -> set[str] | None:
    """The regular files at the root of ``treeish``; None when git cannot read it (it fails, times
    out or lists more than ``MAX_TREE_BYTES``)."""
    with tempfile.TemporaryDirectory(prefix="wtctl-lstree-") as scratch:
        out = os.path.join(scratch, "tree")
        res = git.run(
            ["ls-tree", "-z", treeish, "--"],
            timeout=60,
            stdout_path=out,
            max_stdout_bytes=MAX_TREE_BYTES,
            **git_kwargs,
        )
        if res.timed_out or res.output_limit or res.returncode != 0:
            return None
        with open(out, "rb") as f:
            return parse_root_files(f.read(MAX_TREE_BYTES + 1))


def effective_steps(
    explicit: Sequence[BootstrapStep], enabled: bool, files: set[str] | None
) -> tuple[list[BootstrapStep], list[Detected]]:
    """``(steps to run, detected)``: explicit steps win and detection adds nothing."""
    if explicit:
        return list(explicit), []
    if not enabled or files is None:
        return [], []
    found = detect(files)
    return [d.step for d in found], found
