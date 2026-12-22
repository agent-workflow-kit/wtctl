"""Running the setup scripts of a worktree (docs/interface.md, Worktree setup, Scripts).

A script is the project's own code, declared in ``.worktree`` or user config, and runs unsandboxed
with the caller's permissions (the threat model is accidents, not a script that cheats). This
module is the mechanism and nothing else:

* :func:`script_env` builds the environment: the caller's, minus token variables, ``GIT_*`` and
  every name the main checkout's env files assign, plus what the user listed, plus the ``WTCTL_*``
  variables and, last, the reserved values.
* :func:`run_event` runs one argv through ``gateway.run_step`` (own session and process group, stdin
  ``/dev/null``, bounded capture, SIGTERM then SIGKILL of exactly that group), masks and logs the
  output, and returns a :class:`ScriptResult` in the shape of ``setup_result``.
* A script that has no usable worktree runs from a **materialised copy** of the one script file in
  a fresh private directory (:func:`private_script_dir`); the **saved copies** kept beside the
  reservation (:class:`CopyStore`) serve ``pre-remove`` and ``post-remove``. A script is read from
  the worktree or the commit, never from the main checkout.
* :func:`read_worktree_script` reads a script of a worktree through a no-follow chain.

Seams: the teardown of a failed create runs in setupcreate (#131), that of ``remove``
(``pre-remove`` and ``post-remove``, the ``teardown`` checks) in removal_teardown (#132);
``release`` and a removal call :meth:`CopyStore.remove`; TODO(#134) ``show`` and ``status``
reporting of the results.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import fsafe, gateway
from .bootstrapper import Worktree, _mask, mask_values, step_env
from .errors import WtctlError
from .gitsetup import tmp_root
from .setupdecl import EVENTS, script_path
from .state import _check_id, _prepare_dir, state_path

MAX_SCRIPT_BYTES = 1024 * 1024
LOG_BYTES = 64 * 1024  # the log keeps the last 64 KiB
TAIL_BYTES = 4096  # output_tail
TERM_GRACE = 10.0  # seconds between SIGTERM and SIGKILL
MIN_MASKED_VALUE = 4  # reserved values shorter than this are not masked (too many false hits)
SAFE_PATH = "/usr/local/bin:/usr/bin:/bin"  # when the caller has no absolute PATH entry left


class ScriptRefused(Exception):
    """A script file cannot be used: not found, a symlink, not a regular file, too large."""

    def __init__(self, message: str, kind: str | None = None) -> None:
        super().__init__(message)
        self.message = message
        # what was wrong, for callers that decide on it: an fsafe kind (``missing``, ``symlink``,
        # ``not_regular``, ...), ``name``, ``oversize``, ``unreadable``, ``no_command``,
        # ``changed``; never matched on ``message``
        self.kind = kind


@dataclass(frozen=True)
class ScriptResult:
    """What one script run did. ``exit`` is None when it was killed, timed out or never started
    (``start_error`` says why)."""

    event: str
    exit: int | None
    duration_ms: int
    timed_out: bool
    output_tail: str
    log: str | None
    signal: int | None = None
    start_error: str | None = None
    pgid: int | None = None
    output_incomplete: bool = False
    stopped: bool = False  # the caller's tick ended it (a lost lease)

    @property
    def ok(self) -> bool:
        """Success is exit 0 and nothing else: a timeout, a signal or a failure to start fails."""
        return self.exit == 0 and not self.timed_out and not self.stopped

    def as_dict(self) -> dict[str, Any]:
        """The ``setup_result`` object of ``schemas/defs.json``."""
        return {
            "event": self.event,
            "exit": self.exit,
            "duration_ms": self.duration_ms,
            "timed_out": self.timed_out,
            "output_tail": self.output_tail,
            "log": self.log,
        }

    def reason(self) -> str:
        if self.timed_out:
            return "it timed out"
        if self.start_error is not None:
            return "it could not be started"
        if self.stopped:
            return "it was stopped (the lease on the record was lost)"
        if self.signal is not None:
            return f"it was killed by signal {self.signal}"
        return f"it exited with status {self.exit}"


def refused_result(event: str, message: str) -> ScriptResult:
    """The result of a script that was not run because its file cannot be used."""
    return ScriptResult(
        event=event,
        exit=None,
        duration_ms=0,
        timed_out=False,
        output_tail=message,
        log=None,
        start_error=message,
    )


def state_dir() -> Path:
    return state_path().parent


# --------------------------------------------------------------------------------------------
# The environment
# --------------------------------------------------------------------------------------------


def script_env(
    config: Any,
    settings: Any,
    caller: Mapping[str, str],
    *,
    event: str,
    record_id: str,
    repo: str,
    path: str,
    main_checkout: str,
    strip_names: Sequence[str],
    values: Sequence[Mapping[str, str]],
) -> dict[str, str]:
    """The environment of a script (docs/interface.md, Scripts, Environment).

    The caller's, minus every ``hosts.*.token_env`` variable, every ``GIT_*`` variable and every
    name in ``strip_names`` (the names the main checkout's env files assign), with relative
    ``PATH`` entries dropped; plus the caller's values of ``bootstrap.pass_env`` and
    ``bootstrap.env`` (which keep a stripped name the user listed); plus ``WTCTL_EVENT``,
    ``WTCTL_ID``, ``WTCTL_REPO``, ``WTCTL_PATH`` and ``WTCTL_MAIN_CHECKOUT``; plus every reserved
    value under its variable name, which overrides all of the above."""
    if event not in EVENTS:
        raise ValueError(f"unknown setup event {event!r}")
    stripped = set(strip_names)
    base = {k: v for k, v in caller.items() if k not in stripped and not k.startswith("GIT_")}
    # step_env applies the token rule, pass_env and bootstrap.env, the WTCTL_ID/PATH/REPO set and
    # the PATH rule; the caller's own pass_env values come from ``caller`` untouched by stripping
    env = step_env(config, base, settings, record_id=record_id, path=path, repo=repo)
    for name in settings.bootstrap.pass_env:
        if name in caller:
            env.setdefault(name, caller[name])
    if "PATH" not in env:
        env["PATH"] = SAFE_PATH
    env.update(
        WTCTL_EVENT=event,
        WTCTL_ID=record_id,
        WTCTL_REPO=repo,
        WTCTL_PATH=path,
        WTCTL_MAIN_CHECKOUT=main_checkout,
    )
    for v in values:
        env[v["name"]] = v["value"]
    return env


def mask_list(
    config: Any,
    caller: Mapping[str, str],
    env: Mapping[str, str],
    values: Sequence[Mapping[str, str]],
) -> list[str]:
    """The strings that never reach a log or an output tail: ``mask_env`` and token values, and
    every reserved value of at least :data:`MIN_MASKED_VALUE` characters."""
    found = set(mask_values(config, caller, env))
    found.update(v["value"] for v in values if len(v["value"]) >= MIN_MASKED_VALUE)
    return sorted(found)


# --------------------------------------------------------------------------------------------
# Files below a directory (no-follow, exclusive)
# --------------------------------------------------------------------------------------------


def _safe_rel(rel: str) -> list[str]:
    parts = rel.split("/")
    if not rel or rel.startswith("/") or any(p in ("", ".", "..") for p in parts) or "\0" in rel:
        raise ScriptRefused(f"not a safe relative script path: {rel!r}", kind="name")
    return parts


def _write_below(base: str, rel: str, data: bytes, mode: int) -> None:
    """Create ``rel`` below the directory ``base`` with ``data``: every directory is made (0700)
    or opened with ``O_NOFOLLOW`` and the file is created exclusively, never following a link."""
    parts = _safe_rel(rel)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(base, flags)
    try:
        for comp in parts[:-1]:
            try:
                os.mkdir(comp, 0o700, dir_fd=fd)
            except FileExistsError:
                pass
            nxt = os.open(comp, flags, dir_fd=fd)
            os.close(fd)
            fd = nxt
        out = os.open(
            parts[-1],
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            mode,
            dir_fd=fd,
        )
        try:
            os.fchmod(out, mode)  # not subject to the umask
            with os.fdopen(out, "wb", closefd=False) as f:
                f.write(data)
        finally:
            os.close(out)
    finally:
        os.close(fd)


@contextlib.contextmanager
def private_script_dir(rel: str | None, data: bytes = b"") -> Iterator[str]:
    """A fresh, empty, wtctl-owned directory under ``<state dir>/tmp/`` that holds the one script
    file ``rel`` (with its executable bit); removed afterwards. A script that has no usable
    worktree runs there, with this directory as its working directory. Nothing else of the tree
    is beside it: the script must be self-contained. With ``rel`` None the directory stays empty (a
    script looked up on ``PATH`` or named by an absolute path)."""
    if len(data) > MAX_SCRIPT_BYTES:
        raise ScriptRefused(f"the script is larger than {MAX_SCRIPT_BYTES} bytes")
    path = tempfile.mkdtemp(prefix="s-", dir=tmp_root())  # mode 0700
    try:
        if rel is not None:
            _write_below(path, rel, data, 0o700)
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def read_worktree_script(wt: Worktree, rel: str) -> bytes:
    """The bytes of script ``rel`` of a worktree, read through a no-follow chain below its anchor:
    a regular file of at most 1 MiB; a symlink on the way or as the file is refused
    (:class:`ScriptRefused`)."""
    parts = _safe_rel(rel)
    try:
        dirfd = fsafe.open_chain(wt.anchor, wt.anchor.fd, parts[:-1], start_path=wt.anchor.path)
        try:
            fd = fsafe.open_file(wt.anchor, dirfd, parts[-1])
        finally:
            os.close(dirfd)
        try:
            data = b""
            while len(data) <= MAX_SCRIPT_BYTES:
                chunk = os.read(fd, MAX_SCRIPT_BYTES + 1 - len(data))
                if not chunk:
                    break
                data += chunk
        finally:
            os.close(fd)
    except fsafe.FsafeError as exc:
        raise ScriptRefused(
            f"script {rel!r} cannot be used in the worktree ({exc.kind})", kind=exc.kind
        ) from None
    except OSError as exc:
        raise ScriptRefused(
            f"script {rel!r} cannot be read ({exc.strerror})", kind="unreadable"
        ) from None
    if len(data) > MAX_SCRIPT_BYTES:
        raise ScriptRefused(
            f"script {rel!r} is larger than {MAX_SCRIPT_BYTES} bytes", kind="oversize"
        )
    return data


# --------------------------------------------------------------------------------------------
# Saved copies of the scripts, kept beside the reservation
# --------------------------------------------------------------------------------------------


class CopyStore:
    """``<state dir>/setup-scripts/<id>/<event>/<relative script path>``: the copy of one script
    file per event, taken from the commit at create. It serves partial records and every run
    without a usable worktree, and is deleted with the reservation."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = (state_dir() if root is None else root) / "setup-scripts"

    def _dir(self, record_id: str, event: str) -> Path:
        _check_id(record_id)
        if event not in EVENTS:
            raise ValueError(f"unknown setup event {event!r}")
        return self.root / record_id / event

    def save(self, record_id: str, event: str, rel: str, data: bytes) -> None:
        """Replace the copy of ``event`` with ``data`` at ``rel`` (a failure leaves the old one: the
        old copy is moved aside, not deleted, until the new one is in place)."""
        if len(data) > MAX_SCRIPT_BYTES:
            raise ScriptRefused(f"the script is larger than {MAX_SCRIPT_BYTES} bytes")
        _safe_rel(rel)
        target = self._dir(record_id, event)
        _prepare_dir(self.root)
        _prepare_dir(self.root / record_id)
        old = self.root / record_id / f".{event}.old"
        if not os.path.lexists(target) and os.path.isdir(old) and not os.path.islink(old):
            # A crash left only the aside copy: put it back before anything can delete it.
            os.rename(old, target)
        fresh = self.root / record_id / f".{event}.new"
        shutil.rmtree(fresh, ignore_errors=True)
        try:
            fresh.mkdir(mode=0o700)
            _write_below(str(fresh), rel, data, 0o700)
            shutil.rmtree(old, ignore_errors=True)
            had_old = False
            try:
                os.rename(target, old)
                had_old = True
            except FileNotFoundError:
                pass
            try:
                os.rename(fresh, target)
            except BaseException:
                if had_old:
                    os.rename(old, target)  # the old copy comes back
                raise
            shutil.rmtree(old, ignore_errors=True)
        except BaseException:
            shutil.rmtree(fresh, ignore_errors=True)
            raise

    def load(self, record_id: str, event: str, rel: str) -> bytes | None:
        """The saved copy, or None when there is none. Read no-follow, at most 1 MiB."""
        parts = _safe_rel(rel)
        base = self._dir(record_id, event)
        old = base.with_name(f".{event}.old")
        if not os.path.lexists(base) and os.path.isdir(old) and not os.path.islink(old):
            with contextlib.suppress(OSError):  # a replacement died between its two renames
                os.rename(old, base)
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            fd = os.open(base, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ScriptRefused(f"the saved copy cannot be opened ({exc.strerror})") from None
        try:
            for comp in parts[:-1]:
                nxt = os.open(comp, flags, dir_fd=fd)
                os.close(fd)
                fd = nxt
            out = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            try:
                if not stat.S_ISREG(os.fstat(out).st_mode):
                    raise ScriptRefused("the saved copy is not a regular file")
                data = os.read(out, MAX_SCRIPT_BYTES + 1)
            finally:
                os.close(out)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ScriptRefused(f"the saved copy cannot be read ({exc.strerror})") from None
        finally:
            os.close(fd)
        if len(data) > MAX_SCRIPT_BYTES:
            raise ScriptRefused("the saved copy is larger than the script limit")
        return data

    def remove(self, record_id: str) -> None:
        """Delete every saved copy of a record (its reservation was released)."""
        _check_id(record_id)
        shutil.rmtree(self.root / record_id, ignore_errors=True)


# --------------------------------------------------------------------------------------------
# Logs
# --------------------------------------------------------------------------------------------


def log_path(record_id: str, event: str, root: Path | None = None) -> Path:
    _check_id(record_id)
    if event not in EVENTS:
        raise ValueError(f"unknown setup event {event!r}")
    return (state_dir() if root is None else root) / "setup-logs" / record_id / f"{event}.log"


def write_log(path: Path, data: bytes) -> bool:
    """Write ``data`` (already masked) as ``path``: mode 0600, never through a link, replacing the
    previous run's log. False when it could not be written (a log is never a reason to fail)."""
    try:
        _prepare_dir(path.parent.parent)
        _prepare_dir(path.parent)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "wb", closefd=False) as f:
                f.write(data)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        return True
    except Exception:  # noqa: BLE001 - reported by the caller through ``log: None``
        return False


def remove_logs(record_id: str, root: Path | None = None) -> None:
    """Delete the logs of a record (its tombstone is gone and no reservation is left)."""
    _check_id(record_id)
    shutil.rmtree(
        (state_dir() if root is None else root) / "setup-logs" / record_id, ignore_errors=True
    )


# --------------------------------------------------------------------------------------------
# Running
# --------------------------------------------------------------------------------------------


def run_event(
    event: str,
    argv: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str],
    cwd: str,
    record_id: str,
    mask: Sequence[str],
    term_grace: float = TERM_GRACE,
    on_tick: Callable[[], bool | None] | None = None,
    on_start: Callable[[int], None] | None = None,
    runner: Callable[..., gateway.StepResult] = gateway.run_step,
    logs_root: Path | None = None,
    warn: Callable[[str], None] | None = None,
    on_result: Callable[[str, ScriptResult], None] | None = None,
) -> ScriptResult:
    """Run one script: ``argv`` directly (no shell, no template), in its own session and process
    group, stdin ``/dev/null``, combined output capped to the last 64 KiB. On the timeout, or when
    ``on_tick`` returns True, the group gets SIGTERM and then SIGKILL after ``term_grace``
    (``run_step`` signals exactly the group it created, never by name). The masked output is
    written to the event's log (mode 0600) and its last 4096 bytes are returned."""
    if event not in EVENTS:
        raise ValueError(f"unknown setup event {event!r}")
    if not argv:
        raise ValueError("a script needs a command")
    stopped = False
    # Keep a little more than the log holds, so that a secret straddling the cut is masked whole
    # before the last LOG_BYTES are taken.
    overlap = max((len(m.encode("utf-8", "replace")) for m in mask if m), default=1) - 1

    def tick() -> bool:
        nonlocal stopped
        stop = bool(on_tick()) if on_tick is not None else False
        stopped = stopped or stop
        return stop

    res = runner(
        list(argv),
        env=env,
        cwd=cwd,
        timeout=float(timeout),
        max_stdout=LOG_BYTES + overlap,
        tail=True,
        term_grace=term_grace,
        term_on_stop=True,
        merge_stderr=True,
        on_tick=tick,
        on_start=on_start,
    )
    raw = res.stdout if res.start_error is None else res.start_error.encode("utf-8", "replace")
    masked = _mask(raw, list(mask))[-LOG_BYTES:]
    if res.output_incomplete and warn is not None:
        warn(
            f"{event}: a process it left behind kept its output open; the output may be incomplete"
        )
    path = log_path(record_id, event, logs_root)
    logged = str(path) if write_log(path, masked[-LOG_BYTES:]) else None
    if logged is None and warn is not None:
        warn(f"{event}: the log of the script could not be written")
    exit_ = res.returncode if res.returncode is not None and res.returncode >= 0 else None
    result = ScriptResult(
        event=event,
        exit=None if res.timed_out or stopped else exit_,
        duration_ms=int(res.duration * 1000),
        timed_out=res.timed_out,
        output_tail=masked[-TAIL_BYTES:].decode("utf-8", "replace"),
        log=logged,
        signal=res.signal,
        start_error=res.start_error,
        pgid=res.pgid,
        output_incomplete=res.output_incomplete,
        stopped=stopped,
    )
    if on_result is not None:
        on_result(record_id, result)
    return result


def script_logger(
    journal: Any,
    *,
    actor: str | None,
    repo: str | None,
    decision_ids: Sequence[str],
    warn: Callable[[str], None],
) -> Callable[[str, ScriptResult], None]:
    """An ``on_result`` callback that appends one ``setup_script`` log event per script run:
    the event name, exit, duration in ms and the log path. Never the output, the command or a
    value. A failed write, or a record the journal refuses, only warns."""

    def log(record_id: str, result: ScriptResult) -> None:
        try:
            text = journal.log_best_effort(
                "setup_script",
                actor=actor,
                level="info" if result.ok else "warn",
                id=record_id,
                repo=repo,
                decision_ids=decision_ids,
                details={
                    "event": result.event,
                    "exit": result.exit,
                    "duration_ms": result.duration_ms,
                    "log": result.log,
                },
            )
        except WtctlError as exc:  # a log record the journal refuses: never raise into the run
            text = f"could not log the setup_script event: {exc.message}"
        if text:
            warn(text)

    return log


def relative_script(run0: str) -> str | None:
    """The tree-relative path of ``run[0]`` when it names a file of the worktree or commit (a
    relative path with a ``/``); None for a bare name (looked up on ``PATH``) or an absolute
    path."""
    rel = script_path(run0)
    return rel or None


__all__ = [
    "LOG_BYTES",
    "MAX_SCRIPT_BYTES",
    "TAIL_BYTES",
    "TERM_GRACE",
    "CopyStore",
    "ScriptRefused",
    "ScriptResult",
    "log_path",
    "mask_list",
    "script_logger",
    "private_script_dir",
    "read_worktree_script",
    "refused_result",
    "relative_script",
    "remove_logs",
    "run_event",
    "script_env",
    "state_dir",
    "write_log",
]
