"""The main checkout's env files, read for worktree setup (docs/interface.md, Worktree setup,
Env files).

Only reads: nothing here writes a file. The files are opened component by component with
``O_NOFOLLOW`` below an anchor on the main checkout (so they are on its device and mount), must be
regular files with link count 1 of at most 1 MiB, and every listed name must have exactly one
assignment line.

Assignment line: optional blanks, an optional ``export`` and blanks, the name, optional blanks
around ``=``, then a value that is ``"..."`` or ``'...'`` without a backslash or an inner quote, or
unquoted without blanks, quotes or ``#``, then optionally blanks and a ``#`` comment. A comment
that touches the value (``3000#x``) is refused rather than guessed at: a shell reads that ``#`` as
part of the value.

Seam: TODO(#129) the env-file rewriting uses :func:`parse_env` and writes the worktree's copies.
"""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from . import fsafe
from .output import escape_control
from .setupdecl import SetupDeclaration
from .setupload import CAUSE_ENV_FILE, SetupError

MAX_ENV_BYTES = 1024 * 1024
_BLANKS = " \t"
_VALUE = r"""(?:"(?P<dq>[^"'\\]*)"|'(?P<sq>[^"'\\]*)'|(?P<bare>[^\s"'#]*))"""
_TAIL = r"(?:[ \t]+#.*)?[ \t]*\Z"
_PREFIX = r"[ \t]*(?:export[ \t]+)?"
_NAME_AT_START = re.compile(_PREFIX + r"(?P<name>[A-Za-z_][A-Za-z0-9_]*)[ \t]*=")


@dataclass(frozen=True)
class Assignment:
    name: str
    value: str
    line: int  # zero-based index of the line


def _shown(text: str) -> str:
    return escape_control(text)


def _lines(text: str) -> list[str]:
    return [ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")]


def _is_comment(line: str) -> bool:
    return line.lstrip(_BLANKS).startswith("#")


def _closes(rest: str) -> bool:
    """Whether the quote that opens ``rest`` is closed on the line; a quote preceded by an odd
    number of backslashes is escaped and does not close it."""
    quote = rest[0]
    i = 1
    while i < len(rest):
        if rest[i] == "\\":
            i += 2
            continue
        if rest[i] == quote:
            return True
        i += 1
    return False


def parse_env(text: str, names: Collection[str], label: str) -> dict[str, Assignment]:
    """The one assignment of each name of ``names``. A name with no assignment line, with two, or
    whose line does not follow the grammar is a :class:`SetupError` (``env_file``); the message
    names the file and the variable, never a value."""
    wanted = set(names)
    found: dict[str, Assignment] = {}
    if text.startswith("\ufeff"):
        raise SetupError(f"{label}: begins with a byte-order mark", CAUSE_ENV_FILE)
    if "\x00" in text:
        raise SetupError(f"{label}: contains a NUL byte", CAUSE_ENV_FILE)
    for index, line in enumerate(_lines(text)):
        m = _NAME_AT_START.match(line)
        if m is None:
            continue
        name = m.group("name")
        rest = line[m.end() :].lstrip(_BLANKS)
        if rest[:1] in ("'", '"') and not _closes(rest):
            # a quote that runs over the line break could hide or fake another assignment
            raise SetupError(
                f"{label}: the line that assigns {name} opens a quote it does not close on "
                "that line",
                CAUSE_ENV_FILE,
            )
        if name not in wanted:
            continue
        v = re.compile(_VALUE + _TAIL).match(rest)
        if v is None:
            raise SetupError(
                f"{label}: the line that assigns {name} has a value wtctl cannot parse "
                "(quote it plainly or drop blanks, quotes and #)",
                CAUSE_ENV_FILE,
            )
        bare = v.group("bare")
        if bare is not None and ("$" in bare or "`" in bare):
            raise SetupError(
                f"{label}: the line that assigns {name} has a value wtctl cannot parse "
                "(an unquoted value with $ or a backtick is expanded by a shell; quote it)",
                CAUSE_ENV_FILE,
            )
        if name in found:
            raise SetupError(f"{label}: {name} is assigned more than once", CAUSE_ENV_FILE)
        value = next(g for g in (v.group("dq"), v.group("sq"), v.group("bare")) if g is not None)
        found[name] = Assignment(name, value, index)
    for name in sorted(wanted - found.keys()):
        raise SetupError(f"{label}: {name} is not assigned", CAUSE_ENV_FILE)
    return found


def lines_embedding(text: str, value: str, names: Collection[str]) -> bool:
    """Whether a line other than a comment and the line of a listed name contains ``value``."""
    if not value:
        return False
    wanted = set(names)
    for line in _lines(text):
        if _is_comment(line):
            continue
        m = _NAME_AT_START.match(line)
        if m is not None and m.group("name") in wanted:
            continue
        if value in line:
            return True
    return False


def read_env_file(anchor: fsafe.Anchor, rel: str) -> bytes:
    """One file of the main checkout: every component no-follow, a regular file with link count 1,
    at most :data:`MAX_ENV_BYTES`. Raises :class:`SetupError` (``env_file``)."""
    parts = rel.split("/")
    shown = _shown(rel)
    try:
        dirfd = fsafe.open_chain(anchor, anchor.fd, parts[:-1], start_path=anchor.path)
        try:
            fd = fsafe.open_file(anchor, dirfd, parts[-1], single_link=True)
        finally:
            os.close(dirfd)
        try:
            data = b""
            while len(data) <= MAX_ENV_BYTES:
                chunk = os.read(fd, MAX_ENV_BYTES + 1 - len(data))
                if not chunk:
                    break
                data += chunk
        finally:
            os.close(fd)
    except fsafe.FsafeError as exc:
        what = "does not exist in" if exc.kind == "missing" else f"cannot be used ({exc.kind}) in"
        raise SetupError(f"env file {shown} {what} the main checkout", CAUSE_ENV_FILE) from None
    except OSError as exc:
        raise SetupError(
            f"env file {shown} cannot be read in the main checkout ({exc.strerror})", CAUSE_ENV_FILE
        ) from None
    if len(data) > MAX_ENV_BYTES:
        raise SetupError(f"env file {shown} is larger than {MAX_ENV_BYTES} bytes", CAUSE_ENV_FILE)
    return data


@dataclass(frozen=True)
class MainEnv:
    """What the main checkout's listed env files say: ``texts`` by file, ``values`` by name."""

    texts: dict[str, str]
    values: dict[str, str]


def read_main_env(
    main_checkout: str, variables: Iterable[tuple[str, str]], *, anchor_fs: fsafe.Fs | None = None
) -> MainEnv:
    """Read every env file of ``variables`` (``(name, file)`` pairs) from ``main_checkout`` and
    find each name's one assignment. Raises :class:`SetupError` (``env_file``)."""
    pairs = list(variables)
    files = sorted({f for _n, f in pairs})
    try:
        anchor = fsafe.open_anchor(main_checkout, expected=None, fs=anchor_fs)
    except fsafe.FsafeError as exc:
        raise SetupError(
            f"the main checkout cannot be opened to read its env files ({exc.kind})",
            CAUSE_ENV_FILE,
        ) from None
    texts: dict[str, str] = {}
    try:
        for rel in files:
            raw = read_env_file(anchor, rel)
            try:
                texts[rel] = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise SetupError(
                    f"env file {_shown(rel)} of the main checkout is not valid UTF-8",
                    CAUSE_ENV_FILE,
                ) from None
    finally:
        anchor.close()
    values: dict[str, str] = {}
    for rel in files:
        names = [n for n, f in pairs if f == rel]
        for name, a in parse_env(texts[rel], names, f"env file {_shown(rel)}").items():
            values[name] = a.value
    return MainEnv(texts, values)


def read_declared(main_checkout: str, decl: SetupDeclaration) -> MainEnv:
    """:func:`read_main_env` for the variables of a declaration."""
    return read_main_env(main_checkout, [(v.name, v.file) for v in decl.variables or []])


def embedded(decl: SetupDeclaration, main: MainEnv) -> list[tuple[str, str]]:
    """``(file, variable)`` of every ``identifier`` variable whose main-checkout value another line
    of a listed env file contains (a URL that holds the database name): that line keeps the main
    value in every worktree. Never the value."""
    names_by_file: dict[str, list[str]] = {}
    for v in decl.variables or []:
        names_by_file.setdefault(v.file, []).append(v.name)
    found: list[tuple[str, str]] = []
    for var in decl.variables or []:
        if var.identifier is None:
            continue
        for rel, text in main.texts.items():
            if lines_embedding(text, main.values[var.name], names_by_file.get(rel, [])):
                found.append((rel, var.name))
    return found


MAX_SHOWN = 200  # characters of a path in a message (schemas/cli/validate.json: 400 in all)
MAX_VARIABLE_SHOWN = 48


def embedded_message(file: str, variable: str) -> str:
    shown = _shown(file)
    if len(shown) > MAX_SHOWN:
        shown = shown[:MAX_SHOWN] + "..."
    name = _shown(variable)
    if len(name) > MAX_VARIABLE_SHOWN:
        name = name[:MAX_VARIABLE_SHOWN] + "..."
    return (
        f"setup_value_embedded: a line of {shown} other than the assignment of {name} "
        "contains its main checkout value; that line keeps it in every worktree"
    )
