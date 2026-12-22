"""The teardown of ``remove`` (docs/interface.md, Worktree setup, Teardown).

Teardown is ``pre-remove`` then ``post-remove``. This module holds what ``remove`` needs of it and
nothing about the order of the removal, which stays in :mod:`wtctl.remover`:

* :meth:`Teardown.open` decides whether a teardown applies to a record at all (a reservation with
  scripts enabled and setup started, in a repo that is still opted in);
* :meth:`Teardown.check` is the ``teardown`` check: the current declaration (a *usable* worktree
  only), the reserved values against the declared names, the worktree's env files and the main
  checkout. It reads, it never writes (``status`` runs it);
* :meth:`Teardown.refresh_store` replaces the stored commands and the saved script copies from the
  current declaration, right before ``pre-remove`` (so ``post-remove`` is read before the worktree
  is deleted);
* :meth:`Teardown.run` runs one event: ``pre-remove`` in the worktree when it is usable, anything
  else from a private directory that holds the saved copy of the one script file.

Values come only from the record's reservation, never from a file. A script is run from its argv,
unsandboxed, with the reserved values in its environment (:func:`wtctl.setupscripts.script_env`);
whatever the main checkout's env files assign is stripped from it, the names at create (kept with
the reservation) and the names now.

The release of the reservation after a finished teardown is :mod:`wtctl.remover`'s (and the human
``release`` command's); nothing here releases.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from . import audit, fsafe, setupenv
from .bootstrapper import open_worktree
from .config import RepoSettings
from .context import Context
from .output import escape_control
from .setupcreate import CreateScripts
from .setupdecl import SetupDeclaration, check_lease_wait, check_token_names
from .setupload import COMMITTED_NAME, SetupError, parse_declaration
from .setupscripts import (
    TERM_GRACE,
    CopyStore,
    ScriptRefused,
    ScriptResult,
    mask_list,
    private_script_dir,
    read_worktree_script,
    refused_result,
    relative_script,
    run_event,
    script_env,
    script_logger,
)

EVENTS = ("pre-remove", "post-remove")
Tick = Callable[[], bool | None]

DECLARATION_MISSING = "declaration_missing"
DECLARATION_INVALID = "declaration_invalid"
VARIABLES_CHANGED = "variables_changed"
ENV_MISMATCH = "env_mismatch"
VALUE_IN_MAIN = "value_in_main"
SCRIPT_FAILED = "script_failed"


@dataclass(frozen=True)
class Problem:
    """A refused ``teardown`` check: its ``cause`` and a message that never holds a value."""

    cause: str
    message: str
    name: str | None = None
    file: str | None = None

    def detail(self) -> dict[str, Any]:
        """The ``details`` item of ``checks.teardown`` (``schemas/defs.json``)."""
        return {"cause": self.cause, "name": self.name, "file": self.file}

    def text(self) -> str:
        return f"{self.cause}: {self.message}"


def _shown(text: str) -> str:
    return escape_control(text)


class Teardown:
    def __init__(
        self,
        ctx: Context,
        record: Mapping[str, Any],
        settings: RepoSettings,
        reservation: Mapping[str, Any],
        *,
        usable: bool,
        warn: Callable[[str], None],
        store: CopyStore | None = None,
    ) -> None:
        self.ctx, self.record, self.settings = ctx, record, settings
        self.state, self.config = ctx.state, ctx.config
        self.rid = record["id"]
        self.reservation = reservation
        self.usable = usable
        self.warn = warn
        self.on_result = script_logger(
            audit.journal_for(ctx),
            actor=ctx.actor.value,
            repo=record["repo"],
            decision_ids=ctx.decision_ids,
            warn=warn,
        )
        self.store = store or CopyStore()
        self.decl: SetupDeclaration | None = None
        self.load_problem: Problem | None = None
        self.events: dict[str, dict[str, Any]] = {}  # what will run, by event
        self.stale: list[str] = []  # stored events the current declaration no longer has
        self.copies: dict[str, tuple[str, bytes]] = {}  # event -> (relative path, bytes)
        self.pre_ran = False
        self.pinned: tuple[dict[str, dict[str, Any]], dict[str, tuple[str, bytes]]] | None = None
        self.results: list[ScriptResult] = []
        self.load()

    # -- whether a teardown applies -----------------------------------------------------------

    @classmethod
    def open(
        cls,
        ctx: Context,
        record: Mapping[str, Any],
        settings: RepoSettings,
        *,
        warn: Callable[[str], None],
        usable: bool | None = None,
        store: CopyStore | None = None,
    ) -> Teardown | None:
        """The teardown of ``record``, or None when none applies: no reservation (not opted in at
        create, adopted, a throwaway), setup never started (nothing to tear down), scripts
        disabled (``--no-bootstrap``: a warning with the values and commands, nothing runs) or a
        repo that is no longer opted in (a warning; the reservation is kept)."""
        res = ctx.state.reservation(record["id"])
        if res is None:
            return None
        if not res["scripts"]:
            warn(_disabled_note(record["id"], res))
            return None
        if not res["started"]:
            return None
        if not settings.setup_opted_in:
            warn(
                f"the repo {record['repo']} is no longer opted in to worktree setup: no teardown "
                "script was run and the reserved values are kept"
            )
            return None
        if usable is None:
            usable = bool(record["state"] in ("active", "creating") and res["env_ready"])
        return cls(ctx, record, settings, res, usable=usable, warn=warn, store=store)

    # -- what is declared ---------------------------------------------------------------------

    @property
    def stored(self) -> dict[str, dict[str, Any]]:
        return {e: c for e, c in self.reservation["commands"].items() if e in EVENTS}

    @property
    def has_pre(self) -> bool:
        return "pre-remove" in self.events

    @property
    def has_post(self) -> bool:
        return "post-remove" in self.events

    def shown(self) -> list[str]:
        """The commands that will run, for the confirmation."""
        return [
            f"{event}: {_shown(' '.join(str(x) for x in self.events[event]['run']))}"
            for event in EVENTS
            if event in self.events
        ]

    def pin(self) -> None:
        """Remember what the confirmation showed: the commands and the script bytes. What runs
        is only ever this (:meth:`unpinned_problem`)."""
        self.pinned = (
            {e: {"run": list(c["run"]), "timeout": c["timeout"]} for e, c in self.events.items()},
            dict(self.copies),
        )

    def unpinned_problem(self) -> Problem | None:
        """None while the commands and script bytes are those shown at the confirmation (or
        nothing was pinned); else the ``declaration_invalid`` refusal that they changed."""
        if self.pinned is None:
            return None
        events, copies = self.pinned
        same = {e: {"run": list(c["run"]), "timeout": c["timeout"]} for e, c in self.events.items()}
        if same == events and self.copies == copies:
            return None
        return Problem(
            DECLARATION_INVALID,
            "the teardown commands or script files changed since the confirmation; nothing was run",
        )

    def load(self) -> None:
        """Read the current declaration of a usable worktree. The user-config declaration is used
        whole; else ``.worktree`` of the worktree, read no-follow (a regular file). What is read is
        validated like ``create`` does, and a script file it names must be usable. A problem is
        kept, not raised, for :meth:`check` (a record with nothing stored and nothing declared
        needs no declaration). A worktree that is not usable follows its stored commands."""
        self.decl, self.load_problem, self.stale, self.copies = None, None, [], {}
        stored = self.stored
        self.events = dict(stored)
        if not self.usable:
            return
        rec = self.record
        try:
            with open_worktree(rec["path"], rec["admin_dir"], rec["dir_id"]) as wt:
                decl = self._declaration(wt)
                for event in EVENTS:
                    script = decl.scripts_by_event().get(event)
                    rel = relative_script(script.run[0]) if script is not None else None
                    if rel is None:
                        continue
                    try:
                        self.copies[event] = (rel, read_worktree_script(wt, rel))
                    except ScriptRefused as exc:
                        raise _Invalid(f"scripts.{event}.run[0]: {exc.message}") from None
        except _Missing as exc:
            self.load_problem = Problem(DECLARATION_MISSING, exc.message)
            return
        except _Invalid as exc:
            self.load_problem = Problem(DECLARATION_INVALID, exc.message)
            return
        except (fsafe.FsafeError, OSError) as exc:
            kind = getattr(exc, "kind", type(exc).__name__)
            self.load_problem = Problem(
                DECLARATION_INVALID, f"the worktree cannot be opened to read it ({kind})"
            )
            return
        self.decl = decl
        declared = {
            e: {"run": [str(x) for x in s.run], "timeout": s.timeout}
            for e, s in decl.scripts_by_event().items()
            if e in EVENTS
        }
        self.events = declared
        self.stale = [e for e in stored if e not in declared]

    def _declaration(self, wt: Any) -> SetupDeclaration:
        if self.settings.setup_declaration is not None:
            return self.settings.setup_declaration
        try:
            data = read_worktree_script(wt, COMMITTED_NAME)
        except ScriptRefused as exc:
            if exc.kind == "missing":
                raise _Missing(f"{COMMITTED_NAME} is not in the worktree") from None
            raise _Invalid(f"{COMMITTED_NAME}: {exc.message}") from None
        try:
            decl = parse_declaration(COMMITTED_NAME, data)
            check_token_names(decl, self.config.token_envs)
            check_lease_wait(decl, self.config.lease_wait_s)
        except SetupError as exc:
            raise _Invalid(exc.message) from None
        except ValueError as exc:
            raise _Invalid(f"{COMMITTED_NAME}: {exc}") from None
        return decl

    # -- the teardown check -------------------------------------------------------------------

    def check(self) -> Problem | None:
        """The ``teardown`` check. Reads the declaration again (a refusal that it changed or
        became invalid is found here), then in the order of the table: ``declaration_missing``,
        ``declaration_invalid``, ``variables_changed``, ``env_mismatch``, ``value_in_main``. The
        first four concern the current declaration or the worktree and so apply only to a usable
        one; ``value_in_main`` applies to every teardown. Nothing to run (no event stored, none
        declared) is nothing to check."""
        self.load()
        if self.load_problem is not None and self.stored:
            return self.load_problem
        if self.load_problem is not None or not self.events:
            return None
        return self._values_problem(worktree=self.usable)

    def check_post(self) -> Problem | None:
        """The checks that need no worktree, before ``post-remove`` (it is gone by then)."""
        return self._values_problem(worktree=False)

    def _values_problem(self, *, worktree: bool) -> Problem | None:
        res = self.state.reservation(self.rid)
        if res is None:
            return Problem(VARIABLES_CHANGED, "the reservation of the record is gone")
        values = res["values"]
        if self.decl is not None:
            have = {v["name"] for v in values}
            missing = sorted(v.name for v in self.decl.variables or [] if v.name not in have)
            if missing:
                return Problem(
                    VARIABLES_CHANGED,
                    f"the declaration names {', '.join(missing)}, which the record has no "
                    "reserved value for",
                    name=missing[0],
                )
        if worktree and res["env_ready"] and values:
            rec = self.record
            try:
                with open_worktree(rec["path"], rec["admin_dir"], rec["dir_id"]) as wt:
                    wrong = setupenv.worktree_matches(wt.anchor, values)
            except Exception as exc:  # noqa: BLE001 - a worktree that cannot be opened changed
                wrong = f"the worktree cannot be opened ({type(exc).__name__})"
            if wrong is not None:
                return Problem(ENV_MISMATCH, wrong)
        try:
            held = setupenv.main_holds_reserved(self.record["clone_path"], values)
        except SetupError as exc:
            return Problem(VALUE_IN_MAIN, exc.message)
        if held:
            file = next((v["file"] for v in values if v["name"] == held[0]), None)
            return Problem(
                VALUE_IN_MAIN,
                f"the main checkout assigns the reserved value of {held[0]}",
                name=held[0],
                file=file,
            )
        return None

    # -- before pre-remove --------------------------------------------------------------------

    def refresh_store(self) -> None:
        """A usable worktree: the current declaration's commands and script copies replace the
        reservation's for each event it declares (a copy that cannot be saved is a failure, with
        the old copy kept). Nothing for a worktree that is not usable."""
        if not self.usable or self.decl is None:
            return
        for event, (rel, data) in self.copies.items():
            self.store.save(self.rid, event, rel, data)
        merged = dict(self.reservation["commands"])
        merged.update(self.events)
        self.state.set_commands(self.rid, merged)
        self.reservation = {**self.reservation, "commands": merged}

    # -- running ------------------------------------------------------------------------------

    def _names_now(self) -> list[str]:
        """The names the main checkout's env files of the reserved values assign now (best
        effort: an unreadable file is the ``value_in_main`` check's to refuse)."""
        files = sorted({v["file"] for v in self.reservation["values"]})
        if not files:
            return []
        texts: list[str] = []
        try:
            with fsafe.open_anchor(self.record["clone_path"], expected=None) as anchor:
                for rel in files:
                    try:
                        texts.append(setupenv.read_env_file(anchor, rel).decode("utf-8"))
                    except (SetupError, UnicodeDecodeError, fsafe.FsafeError, OSError):
                        continue
        except (fsafe.FsafeError, OSError):
            return []
        return setupenv.assigned_names(texts)

    def _env(self, event: str) -> tuple[dict[str, str], list[str]]:
        res = self.state.reservation(self.rid) or self.reservation
        strip = sorted({*res["main_names"], *self._names_now()})
        env = script_env(
            self.config,
            self.settings,
            os.environ,
            event=event,
            record_id=self.rid,
            repo=res["repo"],
            path=self.record["path"],
            main_checkout=self.record["clone_path"],
            strip_names=strip,
            values=res["values"],
        )
        return env, mask_list(self.config, os.environ, env, res["values"])

    def run(
        self, event: str, on_tick: Tick | None, *, term_grace: float = TERM_GRACE
    ) -> ScriptResult:
        """Run ``event``. ``pre-remove`` of a usable worktree runs in the worktree (its own script
        file, looked at just before the run); everything else runs in a private directory that
        holds only the saved copy of the script, with the reserved values in the environment."""
        cmd = self.events.get(event)
        if cmd is None:
            result = refused_result(event, f"no {event} command is declared any more")
            self.results.append(result)
            return result
        run = [str(x) for x in cmd["run"]]
        env, mask = self._env(event)
        kw: dict[str, Any] = {
            "timeout": cmd["timeout"],
            "env": env,
            "record_id": self.rid,
            "mask": mask,
            "term_grace": term_grace,
            "on_tick": on_tick,
            "warn": self.warn,
            "on_result": self.on_result,
        }
        rel = relative_script(run[0])
        try:
            if event == "pre-remove" and self.usable:
                rec = self.record
                with open_worktree(rec["path"], rec["admin_dir"], rec["dir_id"]) as wt:
                    if rel is not None:
                        data = read_worktree_script(wt, rel)
                        if event in self.copies and data != self.copies[event][1]:
                            raise ScriptRefused(
                                f"script {rel!r} changed since the check; it was not run",
                                kind="changed",
                            )
                    result = run_event(event, run, cwd=wt.cwd, **kw)
            else:
                data = b""
                if rel is not None:
                    loaded = self.store.load(self.rid, event, rel)
                    if loaded is None:
                        result = refused_result(
                            event, f"the saved copy of the {event} script is missing"
                        )
                        self.results.append(result)
                        return result
                    data = loaded
                with private_script_dir(rel, data) as d:
                    result = run_event(event, run, cwd=d, **kw)
        except ScriptRefused as exc:
            result = refused_result(event, exc.message)
        except (fsafe.FsafeError, OSError) as exc:
            result = refused_result(
                event, f"the worktree cannot be opened to run {event} ({type(exc).__name__})"
            )
        self.results.append(result)
        return result

    # -- what is stored -----------------------------------------------------------------------

    def _merged(self) -> list[dict[str, Any]]:
        held = self.state.reservation(self.rid)
        return CreateScripts.merged_results(held["results"] if held else [], self.results)

    def mark_running(self) -> None:
        """Before a script runs: the teardown is ``failed`` until it ends well, so a crash or an
        interrupt leaves a truthful record (a later ``remove`` runs the teardown again)."""
        self.state.set_teardown(self.rid, "failed", self._merged())

    def mark_failed(self) -> None:
        self.state.set_teardown(self.rid, "failed", self._merged())

    def mark_complete(self) -> str:
        """Every declared event ran: ``done``, or ``skipped`` when a stored event has no command
        in the current declaration (a ``skipped`` teardown keeps the reservation)."""
        state = "skipped" if self.stale else "done"
        self.state.set_teardown(self.rid, state, self._merged())
        return state

    def mark_skipped(self) -> None:
        self.state.set_teardown(self.rid, "skipped", self._merged())


class _Missing(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class _Invalid(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _disabled_note(record_id: str, res: Mapping[str, Any]) -> str:
    """A record made with ``--no-bootstrap`` runs no teardown: say what it reserved and what was
    declared, so whatever was run by hand with them can be cleaned up (output only)."""
    values = ", ".join(f"{v['name']}={v['value']}" for v in res["values"]) or "none"
    commands = (
        "; ".join(
            f"{e}: {' '.join(str(x) for x in c['run'])}" for e, c in sorted(res["commands"].items())
        )
        or "none"
    )
    return _shown(
        f"{record_id} was created with --no-bootstrap: no teardown script is run; reserved "
        f"values: {values}; declared commands: {commands}"
    )


__all__ = ["EVENTS", "Problem", "Teardown"]
