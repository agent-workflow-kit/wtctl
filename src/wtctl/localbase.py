"""Containment in the local base branch (docs/interface.md, Local mode, Base and containment).

In local mode a worktree's commits are safe to remove only when the record's base branch contains
them. The base is the record's ``base``, else ``refs/heads/<repos.<id>.base>``: never guessed from
the checked-out branch and never "whichever local branch holds the commit". A commit is contained
when it is the base's tip or an ancestor of it, with the ancestry re-hashed commit by commit (the
same content-verified path as the mirror's pushed test), in the clone, with the hardened settings.
A missing object, a failing git call or a hash mismatch is "not contained", never a pass.

Everything here reads, except :func:`delete_branch`, the one ``update-ref --stdin`` transaction
that deletes the worktree's branch while verifying the base it was judged against.
"""

from __future__ import annotations

import dataclasses
import re
from collections.abc import Callable, Iterable
from typing import Any

from . import worktrees
from .hardgit import Git
from .mirror import (
    Pushed,
    find_path,
    parse_cat_file_batch,
    verify_path,
)

SHA = re.compile(r"[0-9a-f]{40}")
HEADS = "refs/heads/"
TIMEOUT = 60
MAX_ABANDONED = 100  # entries reported
DELETE_ATTEMPTS = 3
PROBLEMS = ("unset", "missing", "symbolic", "same_branch")
NOT_LOGGED = ("false", "0", "no", "off")


@dataclasses.dataclass(frozen=True)
class Base:
    """The base of a record. ``problem`` is None when ``tip`` can be used."""

    ref: str | None  # the full ref name tried; None when unset
    tip: str | None = None
    problem: str | None = None

    def detail(self, head: str) -> dict[str, Any]:
        """The ``unpushed_head`` detail of an unavailable base."""
        return {
            "sha": head,
            "detail": "base_unavailable",
            "base": self.ref,
            "base_problem": self.problem,
        }


def base_ref(record: dict[str, Any], settings: Any) -> str | None:
    """The full ref name of the record's base, else of the configured one; None when neither."""
    recorded = record["base"]
    if recorded:
        return recorded if recorded.startswith(HEADS) else HEADS + recorded
    if settings.base:
        return HEADS + settings.base
    return None


def read_base(git: Git, record: dict[str, Any], settings: Any) -> Base:
    """Read the base now. A recorded base that no longer resolves is not replaced by the
    configured one."""
    ref = base_ref(record, settings)
    if ref is None:
        return Base(None, problem="unset")
    branch = record["branch"]
    if branch and ref.casefold() == (HEADS + branch).casefold():
        return Base(ref, problem="same_branch")
    common = record["common_dir"]
    r = git.run(
        ["for-each-ref", "--format=%(objecttype) %(objectname) %(refname)", HEADS],
        git_dir=common,
        cwd=common,
        timeout=TIMEOUT,
    )
    if r.returncode != 0 or r.timed_out:
        return Base(ref, problem="missing")
    found: tuple[str, str] | None = None
    for line in r.stdout.decode("utf-8", "surrogateescape").split("\n"):
        kind, _, rest = line.partition(" ")
        sha, _, name = rest.partition(" ")
        if name == ref:  # byte for byte
            found = (kind, sha)
            break
    if found is None or found[0] != "commit" or not SHA.fullmatch(found[1]):
        return Base(ref, problem="missing")
    if worktrees.is_symbolic_branch(git, common, ref[len(HEADS) :]):
        return Base(ref, problem="symbolic")
    return Base(ref, tip=found[1])


class Containment:
    """Whether commits are contained in one reading of the base (``base.tip``)."""

    def __init__(self, git: Git, common: str, base: Base) -> None:
        self.git = git
        self.common = common
        self.base = base
        self._cache: dict[str, Pushed] = {}

    @property
    def available(self) -> bool:
        return self.base.problem is None and self.base.tip is not None

    def _run(self, args: list[str], stdin: bytes | None = None) -> Any:
        return self.git.run(
            args, git_dir=self.common, cwd=self.common, stdin=stdin, timeout=TIMEOUT
        )

    def contains(self, commit: str) -> Pushed:
        """``Pushed(True)`` when ``commit`` is the base tip or an ancestor of it, verified."""
        got = self._cache.get(commit)
        if got is None:
            got = self._cache[commit] = self._contains(commit)
        return got

    def _contains(self, commit: str) -> Pushed:
        tip = self.base.tip
        if not self.available or tip is None:
            return Pushed(False, "base_unavailable")
        if not SHA.fullmatch(commit):
            return Pushed(False, "invalid_sha")
        if commit == tip:
            return (
                Pushed(True)
                if self._verified(commit, tip)
                else Pushed(False, "ancestry_unverified")
            )
        anc = self._run(["merge-base", "--is-ancestor", commit, tip])
        if anc.timed_out or anc.returncode not in (0, 1):
            return Pushed(False, "ancestry_unverified")  # an object is missing, or git failed
        if anc.returncode == 1:
            return Pushed(False, "not_ancestor")
        if self._verified(commit, tip):
            return Pushed(True)
        return Pushed(False, "ancestry_unverified")

    def _verified(self, commit: str, tip: str) -> bool:
        """Find a parent path tip -> commit and re-hash every commit on it."""
        if tip == commit:
            path = [tip]
        else:
            r = self._run(["rev-list", "--parents", "--ancestry-path", f"{commit}..{tip}"])
            if r.returncode != 0 or r.timed_out:
                return False
            edges: dict[str, list[str]] = {}
            for line in r.out.split("\n"):
                if not line:
                    continue
                shas = line.split(" ")
                if not all(SHA.fullmatch(s) for s in shas):
                    return False
                edges[shas[0]] = shas[1:]
            found = find_path(edges, tip, commit)
            if found is None:
                return False
            path = found
        got = self._run(["cat-file", "--batch"], ("\n".join(path) + "\n").encode())
        if got.returncode != 0 or got.timed_out:
            return False
        try:
            return verify_path(path, parse_cat_file_batch(got.stdout))
        except ValueError:
            return False


# -- the commits that removal would leave unreferenced ---------------------------------------------


def logs_all_ref_updates(git: Git, common: str) -> bool:
    """False when the clone's repository config turns reflogs off (``core.logAllRefUpdates`` set
    to a false value): branch reflogs are then incomplete and the abandoned-commit check cannot
    be trusted."""
    r = git.run(
        ["config", "--local", "--get-all", "core.logAllRefUpdates"],
        git_dir=common,
        cwd=common,
        timeout=TIMEOUT,
    )
    if r.timed_out or r.returncode not in (0, 1):
        return False
    values = [v.strip().lower() for v in r.out.split("\n") if v.strip()]
    return not (values and values[-1] in NOT_LOGGED)


def worktree_ref_commits(git: Git, admin: str) -> list[str] | None:
    """The commits that the worktree's own refs (``refs/bisect``, ``refs/worktree``,
    ``refs/rewritten``, which live below ``<admin_dir>/refs``) point at, tags peeled; None when
    they cannot be listed."""
    r = git.run(
        [
            "for-each-ref",
            "--format=%(objecttype) %(objectname) %(*objecttype) %(*objectname)",
            "refs/bisect/",
            "refs/worktree/",
            "refs/rewritten/",
        ],
        git_dir=admin,
        cwd=admin,
        timeout=TIMEOUT,
    )
    if r.returncode != 0 or r.timed_out:
        return None
    out: list[str] = []
    for line in r.out.split("\n"):
        if not line:
            continue
        f = line.split(" ")
        if len(f) != 4:
            return None
        if f[0] == "commit" and SHA.fullmatch(f[1]):
            out.append(f[1])
        elif f[0] == "tag" and f[2] == "commit" and SHA.fullmatch(f[3]):
            out.append(f[3])
    return out


def referenced(git: Git, common: str, commit: str) -> bool | None:
    """Whether a local branch, a tag or a remote-tracking ref reaches ``commit``."""
    r = git.run(
        [
            "for-each-ref",
            "--contains",
            commit,
            "--count=1",
            "--format=%(refname)",
            "refs/heads/",
            "refs/tags/",
            "refs/remotes/",
        ],
        git_dir=common,
        cwd=common,
        timeout=TIMEOUT,
    )
    if r.returncode != 0 or r.timed_out:
        return None
    return bool(r.out.strip())


def _branch_reflog_commits(git: Git, common: str, skip: str | None = None) -> set[str] | None:
    """Every commit an entry of a local branch's reflog names, except the reflog of ``skip`` (the
    branch that removal deletes together with its reflog), one branch at a time (never
    ``rev-list --reflog`` or ``--all``: they include the ``HEAD`` reflogs of the linked worktrees,
    this one among them, so the check would always pass)."""
    refs = git.run(
        ["for-each-ref", "--format=%(refname)", HEADS],
        git_dir=common,
        cwd=common,
        timeout=TIMEOUT,
    )
    if refs.returncode != 0 or refs.timed_out:
        return None
    seen: set[str] = set()
    for name in refs.stdout.decode("utf-8", "surrogateescape").split("\n"):
        if not name or name == skip:
            continue
        r = git.run(
            ["log", "-g", "--format=%H", name, "--"],
            git_dir=common,
            cwd=common,
            timeout=TIMEOUT,
        )
        if r.returncode != 0 or r.timed_out:
            return None
        seen.update(x for x in r.out.split("\n") if SHA.fullmatch(x))
    return seen


def abandoned_commits(
    git: Git,
    common: str,
    admin: str,
    head_commits: Iterable[str],
    *,
    head: str,
    contained: Callable[[str], bool],
    own_branch: str | None = None,
) -> list[str] | None:
    """The commits that removal would leave unreferenced: a commit the worktree's attributed
    ``HEAD`` reflog names (``head_commits``) or that one of its own refs points at, other than
    ``HEAD``, that is neither contained in the base, nor reachable from a local branch, a tag or
    a remote-tracking ref, nor named by an entry of another local branch's reflog (the reflog of
    ``own_branch``, the branch removal deletes, keeps nothing). Sorted, at most
    :data:`MAX_ABANDONED`. None when something could not be read in full, or the clone does not
    keep reflogs (``core.logAllRefUpdates`` false)."""
    if not logs_all_ref_updates(git, common):
        return None
    own = worktree_ref_commits(git, admin)
    if own is None:
        return None
    candidates = sorted((set(head_commits) | set(own)) - {head})
    pending: list[str] = []
    for c in candidates:
        if contained(c):
            continue
        ref = referenced(git, common, c)
        if ref is None:
            return None
        if not ref:
            pending.append(c)
    if not pending:
        return []
    logged = _branch_reflog_commits(git, common, f"{HEADS}{own_branch}" if own_branch else None)
    if logged is None:
        return None
    return [c for c in pending if c not in logged][:MAX_ABANDONED]


# -- the branch deletion transaction --------------------------------------------------------------


def delete_branch(
    git: Git, common: str, branch: str, tip: str, base: Base, reread: Callable[[], Base]
) -> tuple[bool, Base]:
    """Delete ``refs/heads/<branch>`` at ``tip`` and verify, in the same ``update-ref --stdin``
    transaction, that the base is still at the sha ``tip`` was judged against. Both commands use
    ``no-deref``: a symbolic ref is never followed. When only the verification fails because the
    base moved, the base is read again and ``tip`` is checked against the new one, up to
    :data:`DELETE_ATTEMPTS` transactions in all. Returns ``(deleted, the base the last
    transaction verified)``; False keeps the branch (it moved, was never contained in the new
    base, or the attempts are used up)."""
    for attempt in range(DELETE_ATTEMPTS):
        if base.ref is None or base.tip is None or base.problem is not None:
            return False, base
        script = (
            f"option no-deref\nverify {base.ref} {base.tip}\n"
            f"option no-deref\ndelete {HEADS}{branch} {tip}\n"
        ).encode("utf-8", "surrogateescape")
        r = git.run(
            ["update-ref", "--stdin"], git_dir=common, cwd=common, stdin=script, timeout=TIMEOUT
        )
        if r.returncode == 0 and not r.timed_out:
            return True, base
        if attempt + 1 == DELETE_ATTEMPTS:
            break
        fresh = reread()
        if fresh.problem is not None or fresh.tip is None or fresh.tip == base.tip:
            return False, fresh  # not just an advanced base: the branch moved, or the base is gone
        if not Containment(git, common, fresh).contains(tip).pushed:
            return False, fresh
        base = fresh
    return False, base
