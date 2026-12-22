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

The worktree's copies are made by :func:`write_env_files`: each listed file is read from the main
checkout (the same no-follow rules), the listed lines are rewritten **in memory** with the reserved
values, and the result is created exclusively (never overwriting, never following a link) in the
worktree with the source's permission bits. There is no copy-then-edit window.
"""

from __future__ import annotations

import contextlib
import os
import re
import stat
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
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
    """Whether the quote that opens ``rest`` is closed on the line. Inside double quotes a quote
    preceded by an odd number of backslashes is escaped and does not close it; inside single
    quotes a backslash is literal (the shell rule)."""
    quote = rest[0]
    i = 1
    while i < len(rest):
        if rest[i] == "\\" and quote == '"':
            i += 2
            continue
        if rest[i] == quote:
            return True
        i += 1
    return False


def parse_env(
    text: str, names: Collection[str], label: str, *, require_all: bool = True
) -> dict[str, Assignment]:
    """The one assignment of each name of ``names``. A name with no assignment line, with two, or
    whose line does not follow the grammar is a :class:`SetupError` (``env_file``); the message
    names the file and the variable, never a value. With ``require_all`` False a name that has no
    assignment line is simply absent from the result (the other refusals stay)."""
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
    if require_all:
        for name in sorted(wanted - found.keys()):
            raise SetupError(f"{label}: {name} is not assigned", CAUSE_ENV_FILE)
    return found


def assigned_names(texts: Iterable[str]) -> list[str]:
    """Every name that some assignment line of ``texts`` assigns (the line shape of
    :data:`_NAME_AT_START`; a comment never matches), sorted. A script's environment drops these
    names so that a caller that has the main checkout's env loaded does not hand them on."""
    found: set[str] = set()
    for text in texts:
        for line in _lines(text):
            m = _NAME_AT_START.match(line)
            if m is not None:
                found.add(m.group("name"))
    return sorted(found)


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
    return read_env_file_mode(anchor, rel)[0]


def read_env_file_mode(anchor: fsafe.Anchor, rel: str) -> tuple[bytes, int]:
    """:func:`read_env_file` and the permission bits (``0o7777`` masked to ``0o777``) of the file
    as opened."""
    parts = rel.split("/")
    shown = _shown(rel)
    try:
        dirfd = fsafe.open_chain(anchor, anchor.fd, parts[:-1], start_path=anchor.path)
        try:
            fd = fsafe.open_file(anchor, dirfd, parts[-1], single_link=True)
        finally:
            os.close(dirfd)
        try:
            mode = stat.S_IMODE(os.fstat(fd).st_mode) & 0o777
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
    return data, mode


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


def assigns_any(data: bytes | str, names: Collection[str]) -> bool:
    """Whether some line of ``data`` assigns one of ``names`` (the line shape of
    :data:`_NAME_AT_START`; a comment never does). Used by ``copy_env`` to skip a file that would
    compete with the worktree's own value."""
    text = data if isinstance(data, str) else data.decode("utf-8", "replace")
    wanted = set(names)
    return any(
        (m := _NAME_AT_START.match(line)) is not None and m.group("name") in wanted
        for line in _lines(text)
    )


def _unsafe_value(value: str) -> bool:
    return not value or any(c in value for c in "\"'\\#$`\n\r\x00 \t")


def rewrite_values(text: str, values: Mapping[str, str], label: str) -> str:
    """``text`` with the one assignment of each name of ``values`` given its new value: only the
    value itself is replaced (between the quotes when quoted); every other byte, line ending,
    comment and trailing comment is kept. Raises :class:`SetupError` (``env_file``) when a name is
    not assigned exactly once in the shape wtctl accepts, or a value could not be written safely.
    """
    found = parse_env(text, values.keys(), label)  # also refuses a BOM and a NUL
    raw = text.split("\n")
    for name, new in values.items():
        if _unsafe_value(new):
            raise SetupError(
                f"{label}: the value reserved for {name} cannot be written", CAUSE_ENV_FILE
            )
        line = raw[found[name].line]
        cr = "\r" if line.endswith("\r") else ""
        body = line[:-1] if cr else line
        m = _NAME_AT_START.match(body)
        assert m is not None
        start = len(body) - len(body[m.end() :].lstrip(_BLANKS))
        v = re.compile(_VALUE + _TAIL).match(body, start)
        if v is None:  # parse_env accepted this very line
            raise SetupError(f"{label}: the line that assigns {name} changed", CAUSE_ENV_FILE)
        group = next(g for g in ("dq", "sq", "bare") if v.group(g) is not None)
        a, b = v.span(group)
        raw[found[name].line] = body[:a] + new + body[b:] + cr
    out = "\n".join(raw)
    again = parse_env(out, values.keys(), label)
    if {n: a.value for n, a in again.items()} != dict(values):
        raise SetupError(
            f"{label}: the rewritten file does not hold the reserved values", CAUSE_ENV_FILE
        )
    return out


def _create_dest(wt_anchor: fsafe.Anchor, rel: str, data: bytes, mode: int) -> None:
    """Create ``rel`` below the worktree anchor: parents no-follow (made when missing), the file
    exclusively with ``mode``; a partial file is removed again."""
    parts = rel.split("/")
    fd = os.dup(wt_anchor.fd)
    try:
        for comp in parts[:-1]:
            # 0o777: the umask applies, like the parents of any other file of the worktree
            nfd, _created = fsafe.ensure_dir(wt_anchor, fd, comp, mode=0o777)
            os.close(fd)
            fd = nfd
        out = fsafe.create_new_file(fd, parts[-1], mode=mode)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(out, view) :]
            os.fsync(out)
        except OSError:
            with contextlib.suppress(OSError):
                os.unlink(parts[-1], dir_fd=fd)
            raise
        finally:
            os.close(out)
    finally:
        os.close(fd)


def write_env_files(
    main_checkout: str,
    wt_anchor: fsafe.Anchor,
    values: Sequence[Mapping[str, str]],
    *,
    main_values: Mapping[str, str] | None,
    mark_started: Callable[[], object],
) -> list[str]:
    """Write the worktree's copy of every env file of ``values`` (``{name, file, value}`` rows of
    the reservation). Everything is read, rewritten and checked first; ``mark_started`` is called
    immediately before the first write (a failure before it leaves nothing written). The main
    checkout is only read. ``main_values`` (what the create saw) must still be what the files say.
    Returns the paths written. Raises :class:`SetupError` (``env_file``) for a file that cannot
    be used and ``OSError``/``fsafe.FsafeError`` when a write fails (a file this call created
    is then removed only if it was partial; the caller's unwind removes the rest)."""
    by_file: dict[str, dict[str, str]] = {}
    for row in values:
        by_file.setdefault(row["file"], {})[row["name"]] = row["value"]
    try:
        anchor = fsafe.open_anchor(main_checkout, expected=None)
    except fsafe.FsafeError as exc:
        raise SetupError(
            f"the main checkout cannot be opened to read its env files ({exc.kind})", CAUSE_ENV_FILE
        ) from None
    planned: list[tuple[str, bytes, int]] = []
    try:
        for rel in sorted(by_file):
            raw, mode = read_env_file_mode(anchor, rel)
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise SetupError(
                    f"env file {_shown(rel)} of the main checkout is not valid UTF-8",
                    CAUSE_ENV_FILE,
                ) from None
            label = f"env file {_shown(rel)}"
            if main_values is not None:
                now = parse_env(text, by_file[rel].keys(), label)
                if any(main_values.get(n) != a.value for n, a in now.items()):
                    raise SetupError(
                        f"{label}: changed in the main checkout during create", CAUSE_ENV_FILE
                    )
            planned.append((rel, rewrite_values(text, by_file[rel], label).encode("utf-8"), mode))
    finally:
        anchor.close()
    if not planned:
        return []
    # mark_started runs before the first destination is created, so a started reservation can
    # have no file written: the create then keeps the worktree with setup.state failed and runs
    # the teardown, which acts on the reserved values only (see Creator._write_setup_env).
    mark_started()
    done: list[str] = []
    for rel, data, mode in planned:
        _create_dest(wt_anchor, rel, data, mode)
        done.append(rel)
    return done


# --------------------------------------------------------------------------------------------
# Checks before a teardown (docs/interface.md, Teardown): values come only from the reservation
# --------------------------------------------------------------------------------------------


def _decode(raw: bytes, label: str) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise SetupError(f"{label}: not valid UTF-8", CAUSE_ENV_FILE) from None


def main_holds_reserved(main_checkout: str, values: Sequence[Mapping[str, str]]) -> list[str]:
    """Names (never values) of the reserved ``values`` (``{name, file, value}``) that the main
    checkout's env file ``file`` now assigns the same value. A file or a name that does not exist
    passes; a file that cannot be read safely or parsed is a :class:`SetupError` (the teardown
    must not run when the main checkout's data may be what a script would reach)."""
    by_file: dict[str, list[Mapping[str, str]]] = {}
    for v in values:
        by_file.setdefault(v["file"], []).append(v)
    if not by_file:
        return []
    try:
        anchor = fsafe.open_anchor(main_checkout, expected=None)
    except fsafe.FsafeError as exc:
        raise SetupError(
            f"the main checkout cannot be opened to read its env files ({exc.kind})", CAUSE_ENV_FILE
        ) from None
    hit: list[str] = []
    try:
        for rel in sorted(by_file):
            label = f"env file {_shown(rel)} of the main checkout"
            try:
                raw = read_env_file(anchor, rel)
            except SetupError as exc:
                if "does not exist in" in exc.message:
                    continue
                raise
            names = [v["name"] for v in by_file[rel]]
            found = parse_env(_decode(raw, label), names, label, require_all=False)
            hit += [
                v["name"]
                for v in by_file[rel]
                if v["name"] in found and found[v["name"]].value == v["value"]
            ]
    finally:
        anchor.close()
    return sorted(hit)


def worktree_matches(wt_anchor: fsafe.Anchor, values: Sequence[Mapping[str, str]]) -> str | None:
    """None when every env file of the worktree assigns each of its listed names exactly once with
    the reserved value; otherwise what is wrong (a name or file, never a value). Read no-follow
    below the worktree's anchor."""
    by_file: dict[str, list[Mapping[str, str]]] = {}
    for v in values:
        by_file.setdefault(v["file"], []).append(v)
    for rel in sorted(by_file):
        label = f"env file {_shown(rel)}"
        try:
            text = _decode(read_env_file(wt_anchor, rel), label)
            found = parse_env(text, [v["name"] for v in by_file[rel]], label)
        except SetupError as exc:
            return exc.message
        for v in by_file[rel]:
            if found[v["name"]].value != v["value"]:
                return f"{label}: {v['name']} does not have the reserved value"
    return None
