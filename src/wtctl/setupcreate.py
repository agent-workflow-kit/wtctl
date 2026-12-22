"""The scripts of ``create`` (docs/interface.md, Worktree setup, Create with setup): the saved
copies written with the reservation (step 12), ``pre-create`` (step 12a, in a private directory,
under the per-clone lease) and ``post-create`` (step 14, in the worktree after the bootstrap
steps). Nothing here decides what a failure does to the record: :class:`~wtctl.commands.create.
Creator` unwinds or keeps the worktree.

A repo that is not opted in has no :class:`CreateScripts` at all, a record created with
``--no-bootstrap`` has ``scripts`` off in its reservation and runs nothing, and a declaration
without an event runs nothing for it.

The teardown after a failed create (:meth:`CreateScripts.teardown`) acts only on the values of the
record's reservation and the commands stored with it (the stored commands, the saved script copies
and a private directory: the worktree of a failed create is never trusted to say what to run),
after the checks of Teardown that apply to a create (``value_in_main`` always, ``env_mismatch`` when
the worktree was kept and its env files were written, ``variables_changed``). A refusal is a failed
teardown with no script run.

Seams: the teardown of ``remove`` (the order, ``--skip-teardown``, the current declaration and the
checks that read it) is :mod:`wtctl.removal_teardown`; the release after it is
:mod:`wtctl.remover`'s.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import gateway, setupenv
from .bootstrapper import Worktree, open_worktree
from .config import Config, RepoSettings
from .setupload import LoadedSetup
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
)
from .state import State

Tick = Callable[[], bool | None]


@dataclass
class TeardownOutcome:
    """What the teardown of a failed create did. ``state`` is the ``teardown_state`` of the record
    (``none``: nothing ran and nothing was needed, ``done``, ``failed``); ``problem`` says why it
    failed (a refused check or a script), for the message; ``results`` are the runs."""

    state: str = "none"
    results: list[ScriptResult] = field(default_factory=list)
    problem: str | None = None

    @property
    def ok(self) -> bool:
        return self.state != "failed"

    def details(self) -> dict[str, Any]:
        return {"state": self.state, "results": [r.as_dict() for r in self.results]}


class CreateScripts:
    def __init__(
        self,
        *,
        config: Config,
        settings: RepoSettings,
        state: State,
        setup: LoadedSetup,
        main_env: setupenv.MainEnv,
        repo: str,
        clone_path: str,
        path: str,
        warn: Callable[[str], None],
        store: CopyStore | None = None,
        runner: Callable[..., gateway.StepResult] = gateway.run_step,
        term_grace: float = TERM_GRACE,
        environ: Mapping[str, str] | None = None,
        logs_root: Path | None = None,
        on_result: Callable[[ScriptResult], None] | None = None,
    ) -> None:
        self.config, self.settings, self.state, self.setup = config, settings, state, setup
        self.main_env, self.repo, self.clone_path, self.path = main_env, repo, clone_path, path
        self.warn = warn
        self.store = store or CopyStore()
        self.runner, self.term_grace = runner, term_grace
        self.environ = os.environ if environ is None else environ
        self.logs_root = logs_root
        self.on_result = on_result

    # -- what is declared ----------------------------------------------------------------------

    def declared(self, event: str) -> bool:
        return event in self.setup.declaration.scripts_by_event()

    def enabled(self, record_id: str) -> bool:
        """Whether this record runs scripts at all (``--no-bootstrap`` turns them off for good)."""
        reservation = self.state.reservation(record_id)
        return reservation is not None and reservation["scripts"]

    def will_run(self, record_id: str, event: str) -> bool:
        return self.declared(event) and self.enabled(record_id)

    # -- step 12: the saved copies -------------------------------------------------------------

    def save_copies(self, record_id: str) -> None:
        """Save the commit's script files beside the reservation (they serve a record without a
        usable worktree at removal). Raises :class:`ScriptRefused` or ``OSError``. A record that
        runs no scripts keeps none."""
        if not self.enabled(record_id):
            return
        for event, file in self.setup.script_files.items():
            self.store.save(record_id, event, file.path, file.data)

    def drop_copies(self, record_id: str) -> None:
        """Delete the saved copies when the reservation no longer exists."""
        if self.state.reservation(record_id) is None:
            self.store.remove(record_id)

    # -- running -------------------------------------------------------------------------------

    def _run(
        self, event: str, record: Mapping[str, Any], cwd: str, on_tick: Tick | None
    ) -> ScriptResult:
        reservation = self.state.reservation(record["id"])
        assert reservation is not None
        script = self.setup.declaration.scripts_by_event()[event]
        env = script_env(
            self.config,
            self.settings,
            self.environ,
            event=event,
            record_id=record["id"],
            repo=self.repo,
            path=self.path,
            main_checkout=self.clone_path,
            strip_names=reservation["main_names"],
            values=reservation["values"],
        )
        mask = mask_list(self.config, self.environ, env, reservation["values"])
        result = run_event(
            event,
            list(script.run),
            timeout=script.timeout,
            env=env,
            cwd=cwd,
            record_id=record["id"],
            mask=mask,
            term_grace=self.term_grace,
            on_tick=on_tick,
            runner=self.runner,
            logs_root=self.logs_root,
            warn=self.warn,
            on_result=self.on_result,
        )
        self.state.add_result(record["id"], result.as_dict())  # shown by show and status
        return result

    # -- the teardown after a failed create ----------------------------------------------------

    def check_teardown(self, record_id: str, *, worktree: Mapping[str, Any] | None) -> str | None:
        """The checks of Teardown that apply to a failed create; the refusal as text, or None.
        ``worktree`` is the record (path, admin_dir, dir_id) when a worktree was kept, else None.
        Values come only from the reservation: a main-checkout env file that now assigns one of
        them, a listed name the reservation has no value for, and (a kept worktree whose env files
        were written) an env file that does not hold the reserved values all refuse."""
        reservation = self.state.reservation(record_id)
        assert reservation is not None
        values = reservation["values"]
        have = {v["name"] for v in values}
        listed = [v.name for v in self.setup.declaration.variables or []]
        missing = [n for n in listed if n not in have]
        if missing:
            return f"variables_changed: no reserved value for {', '.join(sorted(missing))}"
        try:
            held = setupenv.main_holds_reserved(self.clone_path, values)
        except setupenv.SetupError as exc:
            return f"value_in_main: {exc.message}"
        if held:
            return f"value_in_main: the main checkout assigns the reserved value of {held[0]}"
        if worktree is not None and reservation["env_ready"] and values:
            try:
                with open_worktree(
                    worktree["path"], worktree["admin_dir"], worktree["dir_id"]
                ) as wt:
                    wrong = setupenv.worktree_matches(wt.anchor, values)
            except Exception as exc:  # noqa: BLE001 - a worktree that cannot be opened changed
                return f"env_mismatch: the worktree cannot be opened ({type(exc).__name__})"
            if wrong is not None:
                return f"env_mismatch: {wrong}"
        return None

    def teardown_events(self, record_id: str) -> list[str] | None:
        """The teardown events to run for this record, in order: None when no teardown applies
        (scripts disabled, setup never started, or no reservation)."""
        reservation = self.state.reservation(record_id)
        if reservation is None or not reservation["scripts"] or not reservation["started"]:
            return None
        return [e for e in ("pre-remove", "post-remove") if e in reservation["commands"]]

    def teardown_event(
        self, record: Mapping[str, Any], event: str, on_tick: Tick | None
    ) -> ScriptResult:
        """Run the stored command of ``event`` in a private directory that holds only its saved
        copy. A copy that is missing or unusable is a failure that runs nothing."""
        reservation = self.state.reservation(record["id"])
        assert reservation is not None
        cmd = reservation["commands"][event]
        run = [str(x) for x in cmd["run"]]
        rel = relative_script(run[0])
        data = b""
        try:
            if rel is not None:
                loaded = self.store.load(record["id"], event, rel)
                if loaded is None:
                    return refused_result(event, f"the saved copy of the {event} script is missing")
                data = loaded
            with private_script_dir(rel, data) as d:
                env = script_env(
                    self.config,
                    self.settings,
                    self.environ,
                    event=event,
                    record_id=record["id"],
                    repo=reservation["repo"],
                    path=reservation["path"],
                    main_checkout=self.clone_path,
                    strip_names=reservation["main_names"],
                    values=reservation["values"],
                )
                mask = mask_list(self.config, self.environ, env, reservation["values"])
                return run_event(
                    event,
                    run,
                    timeout=cmd["timeout"],
                    env=env,
                    cwd=d,
                    record_id=record["id"],
                    mask=mask,
                    term_grace=self.term_grace,
                    on_tick=on_tick,
                    runner=self.runner,
                    logs_root=self.logs_root,
                    warn=self.warn,
                    on_result=self.on_result,
                )
        except ScriptRefused as exc:
            return refused_result(event, exc.message)

    def teardown(
        self,
        record: Mapping[str, Any],
        *,
        worktree: Mapping[str, Any] | None,
        on_tick: Tick | None,
        events: tuple[str, ...] = ("pre-remove", "post-remove"),
        out: TeardownOutcome | None = None,
        final: bool = True,
    ) -> TeardownOutcome:
        """Teardown for a failed create. The create calls it for ``pre-remove`` before it unwinds a
        worktree and for ``post-remove`` after (``out`` carries the outcome from the first call to
        the second; ``final`` stores the result). Nothing runs when no teardown applies (state
        ``none``). A refused check runs no script and is ``failed``; a failed event stops the
        teardown (the next one is not run: whatever the script failed to stop may be in use)."""
        rid = record["id"]
        out = out if out is not None else TeardownOutcome()
        todo = self.teardown_events(rid)
        if todo is None or out.state == "failed":
            return out
        reservation = self.state.reservation(rid)
        assert reservation is not None
        if not todo:  # no teardown script declared: that counts as a successful teardown
            out.state = "done"
            if final:
                self.state.set_teardown(rid, "done", reservation["results"])
            return out
        if out.state in ("none", "done"):
            # the checks run before the first script and again before a later one: what the first
            # script did to the main checkout or the variables must not reach the next (the
            # worktree is gone by then, so only the checks that do not need it)
            first = out.state == "none"
            why = self.check_teardown(rid, worktree=worktree if first else None)
            if why is not None:
                out.state, out.problem = "failed", f"the teardown was refused ({why})"
            else:
                out.state = "done"
        try:
            for event in todo:
                if out.state == "failed":
                    break
                if event not in events:
                    continue
                result = self.teardown_event(record, event, on_tick)
                out.results.append(result)
                if not result.ok:
                    out.state = "failed"
                    out.problem = f"the {event} script failed ({result.reason()})"
        except BaseException:
            self.state.set_teardown(
                rid, "failed", self.merged_results(reservation["results"], out.results)
            )
            raise
        if final or out.state == "failed":
            self.state.set_teardown(
                rid, out.state, self.merged_results(reservation["results"], out.results)
            )
        return out

    @staticmethod
    def merged_results(
        stored: Sequence[Mapping[str, Any]], new: Sequence[ScriptResult]
    ) -> list[dict[str, Any]]:
        """The stored results: the last run of each event."""
        by_event = {r["event"]: dict(r) for r in stored}
        by_event.update({r.event: r.as_dict() for r in new})
        return [by_event[k] for k in sorted(by_event)]

    def pre_create(self, record: Mapping[str, Any], on_tick: Tick | None) -> ScriptResult | None:
        """Step 12a. Marks setup started right before the run. The script runs in a fresh private
        directory that holds only the commit's blob of the script (a script looked up on ``PATH``
        or named by an absolute path gets an empty one)."""
        if not self.will_run(record["id"], "pre-create"):
            return None
        self.state.mark_setup_started(record["id"])
        file = self.setup.script_files.get("pre-create")
        try:
            with private_script_dir(file.path if file else None, file.data if file else b"") as d:
                return self._run("pre-create", record, d, on_tick)
        except ScriptRefused as exc:
            refused = refused_result("pre-create", exc.message)
            self.state.add_result(record["id"], refused.as_dict())
            return refused

    def post_create(
        self, record: Mapping[str, Any], wt: Worktree, on_tick: Tick | None
    ) -> ScriptResult | None:
        """Step 14, after the bootstrap steps: in the worktree (the directory the open handle
        holds, as for a step). A relative script file is first read through a no-follow chain of
        the worktree: a symlink, a directory, a special file or a file over 1 MiB is refused and
        never run. The check and the run are two steps (a change between them is the accident
        model's residual risk); the file is the worktree's own, never the main checkout's."""
        if not self.will_run(record["id"], "post-create"):
            return None
        self.state.mark_setup_started(record["id"])
        script = self.setup.declaration.scripts_by_event()["post-create"]
        rel = relative_script(script.run[0])
        if rel is not None:
            try:
                read_worktree_script(wt, rel)
            except ScriptRefused as exc:
                refused = refused_result("post-create", exc.message)
                self.state.add_result(record["id"], refused.as_dict())
                return refused
        return self._run("post-create", record, wt.cwd, on_tick)
