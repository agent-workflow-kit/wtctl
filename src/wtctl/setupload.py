"""Loading and checking a setup declaration (docs/interface.md, Worktree setup).

Only a repo that user config opted in (``repos.<id>.setup.enabled`` or a user declaration) is
looked at: for any other repo :func:`load_setup` returns ``None`` before it runs a single git
command, so a ``.worktree`` file is never read, parsed or trusted. A declaration is read from the
user's config, else from the **commit** a worktree is created from (a regular blob; never the
working tree, never a symlink), parsed as strictly as config, and its env files are tested against
that commit: not tracked, no parent that is not a directory, and ignored by a ``.gitignore`` of the
commit itself (not a parent directory, not a negated pattern, not ``info/exclude`` or a global
ignore file) with a hardened ``git check-ignore --no-index -v`` against a private work tree that
holds only those ``.gitignore`` files.

Nothing here runs a script or writes outside a private directory that is removed again.

Seams: the env files are read and written by ``setupenv`` and the scripts are run by
``setupscripts`` (the script blobs read here are its ``pre-create`` copy and the saved copies kept
with the reservation); the teardown of a failed create is in setupcreate.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from .config import RepoSettings, describe_validation_error, parse_yaml
from .errors import WtctlError
from .gitsetup import private_dir
from .hardgit import Git
from .locate import NotAClone, check_clone_gitdir
from .output import escape_control
from .setupdecl import (
    MAX_DECLARATION_BYTES,
    SetupDeclaration,
    check_lease_wait,
    check_token_names,
    fold_name,
    script_path,
)

MAX_SCRIPT_BYTES = 1024 * 1024
MAX_GITIGNORE_BYTES = 1024 * 1024
GIT_TIMEOUT_S = 60
COMMITTED_NAME = ".worktree"
SCRIPT_EVENTS_FROM_COMMIT = ("pre-create", "post-remove")  # the others come from the worktree
SCRIPT_EVENTS_SAVED = ("pre-remove",)  # also saved at create, for a record without a usable tree

CAUSE_DECLARATION = "setup_declaration"
CAUSE_ENV_FILE = "env_file"
CAUSE_UNREADABLE = "unreadable"  # git could not be asked; the declaration is not at fault

_SHA = re.compile(r"[0-9a-f]{40}\Z")
_REGULAR = ("100644", "100755")


class SetupError(Exception):
    """The declaration or an env file is not acceptable. ``cause`` is the ``details.cause`` of
    ``create_failed`` (``setup_declaration`` or ``env_file``), or ``unreadable`` when git could
    not answer. The message holds no file content."""

    def __init__(self, message: str, cause: str = CAUSE_DECLARATION) -> None:
        super().__init__(message)
        self.message = message
        self.cause = cause


@dataclass(frozen=True)
class ScriptFile:
    path: str  # relative path in the commit
    blob: str  # the blob's object id
    data: bytes = b""  # the blob's bytes (at most 1 MiB), read at load


@dataclass
class LoadedSetup:
    declaration: SetupDeclaration
    source: str  # "repos.<id>.setup.declaration" or ".worktree"
    commit: str
    # pre-create and post-remove (and pre-remove when the commit has it): the blobs of the commit
    script_files: dict[str, ScriptFile] = field(default_factory=dict)


def _shown(text: str, limit: int = 120) -> str:
    text = escape_control(text)
    return text if len(text) <= limit else text[:limit] + "..."


_fold = fold_name  # the commit's tree entries are compared the way env files are


# --------------------------------------------------------------------------------------------
# Reading a commit
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    kind: str
    sha: str
    name: str


class CommitTree:
    """Read-only access to one commit of a clone through hardened git (``GIT_ALLOW_PROTOCOL``
    is ``none``: a missing object fails, it is never fetched)."""

    def __init__(self, git: Git, git_dir: str, commit: str) -> None:
        if not _SHA.fullmatch(commit):
            raise SetupError("the commit is not a full lowercase sha-1", CAUSE_UNREADABLE)
        self.git, self.git_dir, self.commit = git, git_dir, commit
        self._trees: dict[str, list[TreeEntry]] = {}

    def _run(self, args: list[str], what: str) -> bytes:
        r = self.git.run(args, git_dir=self.git_dir, cwd=self.git_dir, timeout=GIT_TIMEOUT_S)
        if r.returncode != 0 or r.timed_out:
            raise SetupError(f"cannot read {what} of the commit", CAUSE_UNREADABLE)
        return bytes(r.stdout)

    def listing(self, tree: str | None = None) -> list[TreeEntry]:
        """The entries of the commit's root tree, or of the tree object ``tree``."""
        key = tree or self.commit
        if key in self._trees:
            return self._trees[key]
        if tree is not None and not _SHA.fullmatch(tree):
            raise SetupError("not a tree object id", CAUSE_UNREADABLE)
        out = self._run(["ls-tree", "-z", key], "the tree")
        entries: list[TreeEntry] = []
        for record in out.split(b"\0"):
            if not record:
                continue
            head, tab, name = record.partition(b"\t")
            parts = head.split(b" ")
            if not tab or len(parts) != 3:
                raise SetupError("unrecognized tree listing", CAUSE_UNREADABLE)
            entries.append(
                TreeEntry(
                    parts[0].decode("ascii", "replace"),
                    parts[1].decode("ascii", "replace"),
                    parts[2].decode("ascii", "replace"),
                    name.decode("utf-8", "surrogateescape"),
                )
            )
        self._trees[key] = entries
        return entries

    def check_size(self, sha: str, limit: int, what: str, cause: str) -> None:
        """Refuse a blob larger than ``limit`` without reading it."""
        if not _SHA.fullmatch(sha):
            raise SetupError("not a blob object id", CAUSE_UNREADABLE)
        size = self._run(["cat-file", "-s", sha], what).strip()
        if not size.isdigit() or int(size) > limit:
            raise SetupError(f"{what} is larger than {limit} bytes", cause)

    def blob(self, sha: str, limit: int, what: str, cause: str) -> bytes:
        """A blob's bytes; larger than ``limit`` is refused before it is read."""
        self.check_size(sha, limit, what, cause)
        return self._run(["cat-file", "blob", sha], what)

    def lookup(self, path: str) -> TreeEntry | None:
        """The entry at the slash-separated ``path`` (exact names), or None; a component that is
        not a directory on the way is an absent path too."""
        entries = self.listing()
        parts = path.split("/")
        for i, comp in enumerate(parts):
            hit = next((e for e in entries if e.name == comp), None)
            if hit is None:
                return None
            if i == len(parts) - 1:
                return hit
            if hit.kind != "tree" or hit.mode != "040000":
                return None
            entries = self.listing(hit.sha)
        return None


# --------------------------------------------------------------------------------------------
# The declaration
# --------------------------------------------------------------------------------------------


def parse_declaration(label: str, data: bytes) -> SetupDeclaration:
    """Parse and validate one declaration document as strictly as config (UTF-8, one document,
    no anchors, aliases, merge keys, duplicate or non-string keys, bounded depth and events);
    ``label`` names it in messages. At most 256 KiB."""
    if len(data) > MAX_DECLARATION_BYTES:
        raise SetupError(f"{label}: larger than {MAX_DECLARATION_BYTES} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SetupError(f"{label}: not valid UTF-8") from None
    try:
        raw = parse_yaml(label, text)
        return SetupDeclaration.model_validate(raw)
    except WtctlError as exc:  # config_invalid from the loader
        raise SetupError(exc.message) from None
    except ValidationError as exc:
        raise SetupError(describe_validation_error(exc, label).message) from None


def read_committed(tree: CommitTree) -> bytes | None:
    """The bytes of the commit's ``.worktree``; None when the commit has none. A directory, a
    symlink or a submodule of that name is refused, not skipped."""
    entry = next((e for e in tree.listing() if e.name == COMMITTED_NAME), None)
    if entry is None:
        return None
    if entry.kind != "blob" or entry.mode not in _REGULAR:
        raise SetupError(f"{COMMITTED_NAME} of the commit is not a regular file")
    return tree.blob(
        entry.sha, MAX_DECLARATION_BYTES, f"{COMMITTED_NAME} of the commit", CAUSE_DECLARATION
    )


def read_script_files(tree: CommitTree, decl: SetupDeclaration) -> dict[str, ScriptFile]:
    """The commit's blob of every ``pre-create`` and ``post-remove`` script whose ``run[0]`` is a
    relative path with a ``/``: a regular file of at most 1 MiB, never a symlink; its bytes are
    read here (``pre-create`` runs from them, ``post-remove`` is saved with the reservation). A
    ``pre-remove`` script is saved the same way when the commit has it as a regular file (the
    worktree's own file is the one that runs while the worktree is usable)."""
    found: dict[str, ScriptFile] = {}
    for event in SCRIPT_EVENTS_FROM_COMMIT:
        script = decl.scripts_by_event().get(event)
        if script is None:
            continue
        rel = script_path(script.run[0])
        if not rel:  # a bare name or an absolute path; "" cannot get here (validated)
            continue
        entry = tree.lookup(rel)
        if entry is None or entry.kind != "blob" or entry.mode not in _REGULAR:
            raise SetupError(
                f"scripts.{event}.run[0] ({_shown(script.run[0])}) is not a regular file of the "
                "commit"
            )
        data = tree.blob(entry.sha, MAX_SCRIPT_BYTES, f"scripts.{event}.run[0]", CAUSE_DECLARATION)
        found[event] = ScriptFile(rel, entry.sha, data)
    for event in SCRIPT_EVENTS_SAVED:
        script = decl.scripts_by_event().get(event)
        rel = script_path(script.run[0]) if script is not None else None
        entry = tree.lookup(rel) if rel else None
        if rel and entry is not None and entry.kind == "blob" and entry.mode in _REGULAR:
            try:
                data = tree.blob(
                    entry.sha, MAX_SCRIPT_BYTES, f"scripts.{event}.run[0]", CAUSE_DECLARATION
                )
            except SetupError as exc:
                if exc.cause == CAUSE_UNREADABLE:
                    raise
                continue  # too large: read leniently, no copy (the worktree's own file runs)
            found[event] = ScriptFile(rel, entry.sha, data)
    return found


# --------------------------------------------------------------------------------------------
# Env files: tracked, parents, ignored
# --------------------------------------------------------------------------------------------


def _walk(tree: CommitTree, file: str) -> list[tuple[str, str]]:
    """Check ``file`` against the commit's tree and return the ``(directory, blob)`` of every
    ``.gitignore`` along its path (the root's directory is ``""``)."""
    parts = file.split("/")
    entries: list[TreeEntry] | None = tree.listing()
    ignores: list[tuple[str, str]] = []
    for i, comp in enumerate(parts):
        assert entries is not None
        directory = "/".join(parts[:i])
        ign = next((e for e in entries if e.name == ".gitignore"), None)
        # a symlinked .gitignore is never read by git; only a regular blob counts
        if ign is not None and ign.kind == "blob" and ign.mode in _REGULAR:
            ignores.append((directory, ign.sha))
        matches = [e for e in entries if _fold(e.name) == _fold(comp)]
        if i == len(parts) - 1:
            if matches:
                raise SetupError(
                    f"env file {_shown(file)} is tracked in the commit (or collides with a "
                    "tracked name)",
                    CAUSE_ENV_FILE,
                )
            return ignores
        if not matches:
            return ignores  # the directory does not exist in the commit
        exact = [m for m in matches if m.name == comp]
        if len(matches) != 1 or not exact or exact[0].kind != "tree" or exact[0].mode != "040000":
            raise SetupError(
                f"env file {_shown(file)}: a parent of it is not a directory in the commit",
                CAUSE_ENV_FILE,
            )
        entries = tree.listing(exact[0].sha)
    return ignores


def _parse_check_ignore(out: bytes) -> dict[str, tuple[str, str]]:
    """``-v -z`` output: source, line number, pattern and path, each NUL-terminated."""
    fields = out.split(b"\0")
    if fields and fields[-1] == b"":
        fields.pop()
    if len(fields) % 4:
        raise SetupError("unrecognized check-ignore output", CAUSE_UNREADABLE)
    result: dict[str, tuple[str, str]] = {}
    for i in range(0, len(fields), 4):
        source, _line, pattern, path = (
            f.decode("utf-8", "surrogateescape") for f in fields[i : i + 4]
        )
        result[path] = (source, pattern)
    return result


def check_env_files(tree: CommitTree, files: list[str]) -> None:
    """Every env file must be, in ``tree``'s commit: untracked, with no parent that is not a
    directory, and ignored by a ``.gitignore`` of that commit (the file itself, by a pattern that
    is not negated, and no parent directory ignored)."""
    if not files:
        return
    for file in files:
        if any(comp.startswith(":") for comp in file.split("/")):
            # pathspec magic (``:(top)``, ``:/``, ``:!``, ``:(glob)``): refused here as well as
            # in the declaration. This up-front refusal of every path component is the only
            # protection against pathspec magic (git check-ignore rejects literal pathspecs)
            raise SetupError(
                f"env file {_shown(file)} has a component that starts with ':'", CAUSE_ENV_FILE
            )
    needed: dict[str, str] = {}  # directory -> .gitignore blob
    for file in files:
        for directory, sha in _walk(tree, file):
            needed[directory] = sha
    with private_dir() as p:
        wt = os.path.join(p, "wt")
        git = tree.git
        r = git.run(["init", "--template=", "-q", wt], private_dir=p, timeout=GIT_TIMEOUT_S)
        if r.returncode != 0 or r.timed_out:
            raise SetupError("cannot create the private work tree", CAUSE_UNREADABLE)
        written = _populate(tree, wt, files, needed)
        paths: list[str] = []
        for file in files:
            parts = file.split("/")
            paths += ["/".join(parts[:i]) for i in range(1, len(parts))]
            paths.append(file)
        stdin = b"".join(os.fsencode(x) + b"\0" for x in dict.fromkeys(paths))
        res = git.run(
            ["check-ignore", "-v", "-z", "--no-index", "--stdin"],
            git_dir=os.path.join(wt, ".git"),
            work_tree=wt,
            cwd=wt,
            stdin=stdin,
            timeout=GIT_TIMEOUT_S,
            # the global ignore file never counts
            overrides=[("core.excludesFile", "/dev/null")],
        )
        if res.returncode not in (0, 1) or res.timed_out:
            # the layout was made and the commit read: git failing on the declared paths is a
            # problem of the env files, not an unreadable repository
            raise SetupError("git check-ignore failed on the env files", CAUSE_ENV_FILE)
        matched = _parse_check_ignore(bytes(res.stdout))
    _judge(files, matched, written)


def _populate(tree: CommitTree, wt: str, files: list[str], needed: dict[str, str]) -> set[str]:
    """Make the directories of the env files and write the commit's ``.gitignore`` files; the
    names written (relative to ``wt``) are returned. The env files themselves are not created."""
    written: set[str] = set()
    try:
        for file in files:
            os.makedirs(os.path.join(wt, *file.split("/")[:-1]), mode=0o700, exist_ok=True)
        for directory, sha in needed.items():
            data = tree.blob(sha, MAX_GITIGNORE_BYTES, ".gitignore of the commit", CAUSE_ENV_FILE)
            rel = f"{directory}/.gitignore" if directory else ".gitignore"
            fd = os.open(
                os.path.join(wt, rel),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                0o600,
            )
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            written.add(rel)
    except OSError as exc:
        raise SetupError(
            f"cannot lay out the env file directories ({exc.strerror})", CAUSE_ENV_FILE
        ) from None
    return written


def _judge(files: list[str], matched: dict[str, tuple[str, str]], written: set[str]) -> None:
    for file in files:
        parts = file.split("/")
        for i in range(1, len(parts)):
            parent = "/".join(parts[:i])
            hit = matched.get(parent)
            if hit is not None and not hit[1].startswith("!"):
                raise SetupError(
                    f"env file {_shown(file)}: its directory {_shown(parent)} is ignored by the "
                    "commit's .gitignore; git would not list anything below it",
                    CAUSE_ENV_FILE,
                )
        hit = matched.get(file)
        if hit is None or hit[1].startswith("!") or hit[0] not in written:
            raise SetupError(
                f"env file {_shown(file)} is not git-ignored by a .gitignore of the commit "
                "(info/exclude, a global ignore file, a negated pattern and an ignored "
                "parent directory do not count)",
                CAUSE_ENV_FILE,
            )


# --------------------------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------------------------


def load_setup(
    git: Git,
    git_dir: str,
    commit: str,
    settings: RepoSettings,
    *,
    token_envs: list[str],
    lease_wait_s: int,
) -> LoadedSetup | None:
    """The checked declaration for a worktree created from ``commit``, or None when the repo is
    not opted in (no git command runs then) or the commit has no ``.worktree`` and no user
    declaration exists. Raises :class:`SetupError`."""
    if not settings.setup_opted_in:
        return None
    tree = CommitTree(git, git_dir, commit)
    if settings.setup_declaration is not None:
        decl = settings.setup_declaration
        source = f"repos.{settings.repo_id}.setup.declaration"
    else:
        data = read_committed(tree)
        if data is None:
            return None
        decl = parse_declaration(COMMITTED_NAME, data)
        source = COMMITTED_NAME
    try:
        check_token_names(decl, token_envs)
        check_lease_wait(decl, lease_wait_s)
    except ValueError as exc:
        raise SetupError(f"{source}: {exc}") from None
    check_env_files(tree, decl.env_files())
    return LoadedSetup(decl, source, commit, read_script_files(tree, decl))


def clone_git_dir(clone: str) -> str:
    """The ``.git`` directory of a clone path, checked as ``locate`` checks a clone (a real
    directory, no ``commondir`` or alternates); raises :class:`SetupError` (``unreadable``)."""
    try:
        return check_clone_gitdir(clone)
    except NotAClone as exc:
        raise SetupError(exc.message, CAUSE_UNREADABLE) from None


def resolve_head(git: Git, git_dir: str) -> str:
    """The commit ``HEAD`` of the main checkout."""
    r = git.run(
        ["rev-parse", "--verify", "-q", "HEAD^{commit}"],
        git_dir=git_dir,
        cwd=git_dir,
        timeout=GIT_TIMEOUT_S,
    )
    sha = r.out.strip()
    if r.returncode != 0 or r.timed_out or not _SHA.fullmatch(sha):
        raise SetupError("the main checkout has no readable HEAD commit", CAUSE_UNREADABLE)
    return sha


def create_failed(exc: SetupError, **extra: Any) -> WtctlError:
    """``create_failed`` for a declaration or env file that cannot be used."""
    cause = CAUSE_DECLARATION if exc.cause == CAUSE_UNREADABLE else exc.cause
    return WtctlError("create_failed", exc.message, details={"cause": cause, **extra})
