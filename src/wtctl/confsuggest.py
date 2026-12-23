"""``wtctl config suggest``: a commented repo entry for the current repository (docs/interface.md,
config suggest). Prints text only: nothing is written, enabled or run, and ``state.db`` is not
opened."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from . import hardgit, here, urls
from .context import Context
from .errors import UsageError, WtctlError
from .gitsetup import open_git

HEADER: tuple[str, ...] = (
    "## wtctl config suggest: REVIEW BEFORE USE.",
    "## This text is a suggestion. wtctl wrote nothing and enabled nothing.",
    "## To use it, read it, then copy it into your config (config.yaml or a file in config.d/)",
    "## and remove the leading '# ' of the lines that have it; lines that start with '## ' are",
    "## notes.",
    "## Setup scripts, bootstrap and other features are never part of a suggestion.",
)
_BAD_ID_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
_PLAIN_KEY = re.compile(r"[A-Za-z0-9._/-]+")


@dataclass(frozen=True)
class Suggestion:
    repo: str
    exists: bool
    text: str  # the fragment, or the one-line message when ``exists``


def quote(value: str) -> str:
    """A double-quoted, ASCII-only YAML string: nothing in it can add a line, key or comment."""
    out = []
    for ch in value:
        code = ord(ch)
        if 0xD800 <= code <= 0xDFFF:
            raise UsageError("config suggest: a path or branch name is not valid UTF-8")
        if ch in '"\\':
            out.append("\\" + ch)
        elif 0x20 <= code < 0x7F:
            out.append(ch)
        elif code <= 0xFF:
            out.append(f"\\x{code:02x}")
        elif code <= 0xFFFF:
            out.append(f"\\u{code:04x}")
        else:
            out.append(f"\\U{code:08x}")
    return '"' + "".join(out) + '"'


def _key(value: str) -> str:
    return value if _PLAIN_KEY.fullmatch(value) else quote(value)


def local_id(clone: str) -> str:
    name = _BAD_ID_CHARS.sub("-", os.path.basename(clone)).strip(".-")
    try:
        return urls.validate_repo_id(f"local/{name}")
    except UsageError:
        raise UsageError(
            f"config suggest: the directory name {here._shown(os.path.basename(clone))!r} gives no "
            "valid repo id; write the entry by hand (docs/interface.md, Identifiers)"
        ) from None


def _clone_path(where: here.Where) -> str:
    if where.admin is None:
        return where.top
    if os.path.basename(where.common) != ".git":
        raise WtctlError(
            "not_found",
            "config suggest: this is a linked worktree of a clone whose main checkout is not "
            "next to its git directory; run it from the clone",
        )
    return os.path.dirname(where.common)


def _origin_id(ctx: Context, common: str) -> str | None | bool:
    """The id of the ``origin`` URL; None when there is no ``origin``; False when it gives none."""
    values = here.origin_urls(ctx, common)
    if values is None or len(values) > 1:
        return False
    if not values:
        return None
    try:
        raw = values[0].decode("utf-8")
    except UnicodeDecodeError:
        return False
    stripped = urls.strip_userinfo(raw)
    norm = urls.normalize_url(stripped)
    if norm is None:
        return False
    try:
        return urls.validate_repo_id(norm)
    except UsageError:
        return False


def _branch(ctx: Context, where: here.Where, clone: str) -> str | None:
    git = open_git(ctx.config, ctx.gateway)
    r = git.run(["symbolic-ref", "-q", "HEAD"], git_dir=where.common, cwd=clone, timeout=60)
    if r.timed_out or r.returncode not in (0, 1):
        raise WtctlError("internal", "config suggest: cannot read HEAD of the clone")
    if r.returncode == 1:
        return None
    ref = r.stdout.decode("utf-8", "surrogateescape").rstrip("\n")
    return ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None


def _check_not_throwaway(ctx: Context, cwd: str) -> None:
    root = ctx.config.effective_throwaway_root
    try:
        st = os.stat(root)
    except (OSError, ValueError):
        return
    if (st.st_dev, st.st_ino) in here._identities(cwd):
        raise UsageError("config suggest: the current directory is inside the throwaway root")


def suggest(ctx: Context) -> Suggestion:
    try:
        return _suggest(ctx)
    except hardgit.UnsafePathError as exc:  # e.g. a newline in the git directory's path
        raise UsageError(f"config suggest: the repository path is not safe: {exc}") from None


def _suggest(ctx: Context) -> Suggestion:
    try:
        cwd = os.path.realpath(os.getcwd())
    except OSError as exc:
        msg = f"the current directory cannot be read: {exc.strerror}"
        raise WtctlError("not_found", msg) from None
    _check_not_throwaway(ctx, cwd)
    where = here.find_checkout(cwd)
    clone = _clone_path(where)
    origin = _origin_id(ctx, where.common)
    if origin is False:
        raise WtctlError(
            "not_found",
            f"no repo id for the clone {here._shown(clone)}: its 'origin' remote gives none",
        )
    repo = origin if isinstance(origin, str) else local_id(clone)

    configured = ctx.config.repos
    for rid in sorted(configured):
        c = ctx.config.repo(rid).clone
        if c and (cc := here.clone_common(c)) is not None and here._same(cc, where.common):
            return _exists(repo, f"{rid} (clone {c})")
    if repo in configured:
        other = ctx.config.repo(repo).clone
        return _exists(repo, f"{repo} (with the clone {other})")

    branch = _branch(ctx, where, clone)
    lines: list[str] = list(HEADER)
    if origin is None:
        lines.append(
            "## The repo has no 'origin' remote: the entry is a local-mode repo with none."
        )
    else:
        lines.append(
            "## Local mode and other features are opt-ins you may add yourself (docs/interface.md)."
        )
    if branch is None:
        lines.append("## HEAD is detached: set base to the local branch work is merged into.")
    lines.append("# repos:")
    lines.append(f"#   {_key(repo)}:")
    lines.append(f"#     clone: {quote(clone)}")
    if branch is not None:
        lines.append(f"#     base: {quote(branch)}")
    if origin is None:
        lines.append("#     local_mode: true")
        lines.append("#     remote: null")
    return Suggestion(repo, False, "\n".join(lines) + "\n")


def _exists(repo: str, what: str) -> Suggestion:
    return Suggestion(repo, True, f"## already configured, nothing to suggest: {what}\n")
