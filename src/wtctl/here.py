"""``wtctl create --here``: name the repo by the current directory (docs/interface.md, create).

Reads files only, apart from one hardened ``git config`` read of the origin URL: the nearest
ancestor of the resolved current directory that has a ``.git`` entry
gives the common git dir, through no-follow reads of ``.git`` and, for a linked worktree, of its
admin entry (whose back-pointer must agree). The directory is untrusted, so nothing here runs git
in it and nothing here decides the clone: the caller runs normal clone resolution for the id found
and requires the same common git dir (``Found.common``).
"""

from __future__ import annotations

import dataclasses
import os
import stat
from collections.abc import Iterator
from typing import Any

from . import urls
from .context import Context
from .errors import UsageError, WtctlError
from .gitsetup import open_git

MAX_POINTER = 4096
MAX_CONFIG = 65536
GITDIR_PREFIX = "gitdir: "


@dataclasses.dataclass(frozen=True)
class Found:
    repo: str
    common: str  # the real path of the common git dir the current directory belongs to


def _shown(path: str) -> str:
    return path.encode("utf-8", "backslashreplace").decode("ascii", "backslashreplace")


def _same(a: str, b: str) -> bool:
    """Whether two paths are the same file, by identity (case-insensitive file systems, links)."""
    try:
        sa, sb = os.stat(a), os.stat(b)
    except (OSError, ValueError):
        return False
    return (sa.st_dev, sa.st_ino) == (sb.st_dev, sb.st_ino)


def _ancestors(path: str) -> Iterator[str]:
    while True:
        yield path
        parent = os.path.dirname(path)
        if parent == path:
            return
        path = parent


def _identities(path: str) -> set[tuple[int, int]]:
    out = set()
    for d in _ancestors(path):
        try:
            st = os.stat(d)
        except OSError:
            continue
        out.add((st.st_dev, st.st_ino))
    return out


def _read_small(path: str, limit: int = MAX_POINTER) -> bytes | None:
    """A regular file's content (at most ``MAX_POINTER`` bytes), read without following a link;
    None for anything else or an unreadable or larger file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, limit + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    return None if len(data) > limit else data


def _text_line(data: bytes | None) -> str | None:
    if data is None:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = text[:-1] if text.endswith("\n") else text
    return None if "\n" in text or "\0" in text else text


def _no_repo(message: str) -> WtctlError:
    return WtctlError("not_found", message)


def _is_gitdir(path: str) -> bool:
    try:
        return stat.S_ISDIR(os.lstat(path).st_mode) and stat.S_ISREG(
            os.lstat(os.path.join(path, "HEAD")).st_mode
        )
    except OSError:
        return False


def _looks_like_gitdir(path: str) -> bool:
    """A git directory (bare repository, ``.git``, a module directory): a regular ``HEAD`` with
    ``objects`` and ``refs`` directories. The search never climbs out of one."""
    try:
        return (
            stat.S_ISREG(os.lstat(os.path.join(path, "HEAD")).st_mode)
            and stat.S_ISDIR(os.lstat(os.path.join(path, "objects")).st_mode)
            and stat.S_ISDIR(os.lstat(os.path.join(path, "refs")).st_mode)
        )
    except OSError:
        return False


def _core_worktree(gitdir: str) -> str | None:
    """The ``core.worktree`` value of ``gitdir/config`` (a bounded read, no git, no includes)."""
    data = _read_small(os.path.join(gitdir, "config"), MAX_CONFIG)
    if data is None:
        return None
    section = ""
    value = None
    for raw in data.decode("utf-8", "replace").splitlines():
        line = raw.strip()
        if line.startswith("["):
            section = line.split("]", 1)[0][1:].strip().lower()
            continue
        key, sep, val = line.partition("=")
        if section == "core" and sep and key.strip().lower() == "worktree":
            val = val.strip()
            if len(val) >= 2 and val[0] == val[-1] == '"':
                val = val[1:-1]
            value = val
    return value or None


@dataclasses.dataclass(frozen=True)
class _Where:
    top: str  # the directory that holds the `.git` entry
    common: str
    admin: str | None  # the admin entry of a linked worktree


def _find(cwd: str) -> _Where:
    for top in _ancestors(cwd):
        entry = os.path.join(top, ".git")
        try:
            st = os.lstat(entry)
        except FileNotFoundError:
            # only a directory with no `.git` entry can be a git directory: a working tree may
            # hold a `HEAD` file with `objects` and `refs` directories of its own
            if _looks_like_gitdir(top):
                raise _no_repo(f"{_shown(top)} is a git directory, not a working tree") from None
            continue
        except OSError as exc:
            raise _no_repo(f"cannot read {_shown(entry)}: {exc.strerror}") from None
        if stat.S_ISDIR(st.st_mode):
            if not _is_gitdir(entry):
                raise _no_repo(f"{_shown(entry)} is not a git directory")
            return _Where(top, os.path.realpath(entry), None)
        if not stat.S_ISREG(st.st_mode):
            # a link or anything else stops the search: an outer repository must not stand in
            raise _no_repo(f"{_shown(entry)} is not a file or a directory")
        return _linked(top, entry)
    raise _no_repo(f"{_shown(cwd)} is not inside a git repository")


def _linked(top: str, entry: str) -> _Where:
    line = _text_line(_read_small(entry))
    if line is None or not line.startswith(GITDIR_PREFIX):
        raise _no_repo(f"{_shown(entry)} is not a gitdir pointer")
    value = line[len(GITDIR_PREFIX) :]
    admin = os.path.realpath(os.path.join(top, value))
    if not _is_gitdir(admin):
        raise _no_repo(f"{_shown(entry)} names no git directory")
    common_line = _text_line(_read_small(os.path.join(admin, "commondir")))
    if common_line is None:
        # a gitdir with no commondir (separate git dir, submodule) is a repository of its own, but
        # a pointer at another working tree's `.git` must not make that one stand in
        wt = _core_worktree(admin)
        if wt is not None:
            ok = _same(os.path.join(admin, wt), top)  # submodules, and any layout that says so
        else:
            # `git clone --separate-git-dir` records no core.worktree: accept a git directory
            # that is not itself some working tree's `.git` (or inside one)
            ok = ".git" not in admin.split(os.sep)
        if not ok:
            raise _no_repo(f"{_shown(entry)} names a git directory that is not this one's")
        return _Where(top, admin, None)
    common = os.path.realpath(os.path.join(admin, common_line))
    back = _text_line(_read_small(os.path.join(admin, "gitdir")))
    if (
        not _is_gitdir(common)
        or os.path.basename(os.path.dirname(admin)) != "worktrees"
        or os.path.dirname(os.path.dirname(admin)) != common
        or back is None
        or not os.path.isabs(back)
        or os.path.realpath(os.path.dirname(back)) != os.path.realpath(top)
        or os.path.basename(back) != ".git"
    ):
        raise _no_repo(f"{_shown(entry)} and its admin entry do not point at each other")
    return _Where(top, common, admin)


def _check_not_wtctl(ctx: Context, cwd: str, admin: str | None) -> None:
    here = _identities(cwd)
    roots = [(ctx.config.effective_throwaway_root, "the throwaway root")]
    roots += [(r["path"], f"the worktree {r['id']}") for r in ctx.state.records() if r["path"]]
    for path, what in roots:
        try:
            st = os.stat(path)
        except (OSError, ValueError):
            continue
        if (st.st_dev, st.st_ino) in here:
            raise UsageError(f"--here: the current directory is inside {what}; run it from a clone")
    if admin is not None:
        for r in ctx.state.records():
            if r["admin_dir"] and _same(r["admin_dir"], admin):
                raise UsageError(
                    f"--here: the current directory is inside the worktree {r['id']}; "
                    "run it from a clone"
                )


def _candidates(rows: list[tuple[str, str]]) -> list[dict[str, Any]]:
    return [{"id": None, "path": path} for _, path in rows]  # id: null for clone candidates


def _ambiguous(rows: list[tuple[str, str]], common: str) -> WtctlError:
    return WtctlError(
        "ambiguous",
        f"several repos name the clone {_shown(common)} ({', '.join(r for r, _ in rows)}); "
        "use --repo",
        candidates=_candidates(rows),
    )


def _from_config(ctx: Context, common: str) -> list[tuple[str, str]]:
    hits = []
    for rid in sorted(ctx.config.repos):
        clone = ctx.config.repo(rid).clone
        if clone and (c := clone_common(clone)) is not None and _same(c, common):
            hits.append((rid, clone))
    return hits


def _from_state(ctx: Context, common: str) -> list[tuple[str, str]]:
    return [
        (r["repo"], r["path"])
        for r in ctx.state.clones_with_common_dir()
        if _same(r["common_dir"], common)
    ]


def _from_origin(ctx: Context, common: str) -> str | None:
    git = open_git(ctx.config, ctx.gateway)
    r = git.run(
        ["config", "--no-includes", "-z", "--get-all", "remote.origin.url"],
        git_dir=common,
        timeout=60,
    )
    values = [v for v in r.stdout.split(b"\0") if v]
    if r.returncode != 0 or len(values) != 1:
        return None
    return _id_from_origin(ctx, values[0])


def _id_from_origin(ctx: Context, value: bytes) -> str | None:
    """The repo id of one ``remote.origin.url`` value: its normalized form, else the one
    configured repo whose clone_url matches; None when neither gives an id."""
    try:
        raw = value.decode("utf-8")
    except UnicodeDecodeError:
        return None
    stripped = urls.strip_userinfo(raw)
    norm = urls.normalize_url(stripped)
    if norm is not None:
        try:
            return urls.validate_repo_id(norm)
        except UsageError:
            pass
    found = [
        rid
        for rid in ctx.config.repos
        if urls.matches_repo(stripped, rid, clone_url=ctx.config.repo(rid).clone_url)
    ]
    return str(found[0]) if len(found) == 1 else None


def identify(ctx: Context) -> Found:
    """The repo id and common git dir of the current directory (exit 2, 10 or 21)."""
    try:
        cwd = os.path.realpath(os.getcwd())
    except OSError as exc:
        raise _no_repo(f"the current directory cannot be read: {exc.strerror}") from None
    _check_not_wtctl(ctx, cwd, None)  # before reading anything: the throwaway root has repos
    where = _find(cwd)
    _check_not_wtctl(ctx, cwd, where.admin)
    for rows in (_from_config(ctx, where.common), _from_state(ctx, where.common)):
        if len(rows) > 1:
            raise _ambiguous(rows, where.common)
        if rows:
            return Found(rows[0][0], where.common)
    repo = _from_origin(ctx, where.common)
    if repo is None:
        raise _no_repo(
            f"no repo id for the clone {_shown(where.common)}: it is not a configured or recorded "
            "clone and has no usable 'origin' remote; use --repo"
        )
    return Found(repo, where.common)


def clone_common(clone: str) -> str | None:
    """The common git dir of a clone, resolved as for the current directory (None: not a repo)."""
    try:
        return _find(os.path.realpath(clone)).common
    except WtctlError:
        return None


def same_clone(found: Found, clone_path: str) -> bool:
    """Whether clone resolution found the clone the caller stands in."""
    common = clone_common(clone_path)
    return common is not None and _same(found.common, common)


Where = _Where


def find_checkout(cwd: str) -> Where:
    """The checkout ``cwd`` is in, by the reading of ``create --here`` (exit 10 when none)."""
    return _find(cwd)


def id_from_origin(ctx: Context, value: bytes) -> str | None:
    """See ``_id_from_origin`` (shared with ``config suggest``)."""
    return _id_from_origin(ctx, value)


def origin_urls(ctx: Context, common: str) -> list[bytes] | None:
    """The values of ``remote.origin.url`` of the clone (a hardened ``git config`` read, no
    includes); empty values are kept; None when the read failed."""
    git = open_git(ctx.config, ctx.gateway)
    r = git.run(
        ["config", "--no-includes", "-z", "--get-all", "remote.origin.url"],
        git_dir=common,
        timeout=60,
    )
    if r.timed_out or r.returncode not in (0, 1):
        return None
    values = r.stdout.split(b"\0")
    return values[:-1] if values[-1] == b"" else values  # -z ends each value with NUL
