"""The scripts of ``create`` (docs/interface.md, Worktree setup, Create with setup): the saved
copies written with the reservation (step 12), ``pre-create`` (step 12a, in a private directory,
under the per-clone lease) and ``post-create`` (step 14, in the worktree after the bootstrap
steps). Nothing here decides what a failure does to the record: :class:`~wtctl.commands.create.
Creator` unwinds or keeps the worktree.

A repo that is not opted in has no :class:`CreateScripts` at all, a record created with
``--no-bootstrap`` has ``scripts`` off in its reservation and runs nothing, and a declaration
without an event runs nothing for it.

Seams: TODO(#131) the teardown after a failed create and the record's setup state; the teardown
events (``pre-remove``, ``post-remove``) are run by the remove order, TODO(#132).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from . import gateway, setupenv
from .bootstrapper import Worktree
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
    ) -> None:
        self.config, self.settings, self.state, self.setup = config, settings, state, setup
        self.main_env, self.repo, self.clone_path, self.path = main_env, repo, clone_path, path
        self.warn = warn
        self.store = store or CopyStore()
        self.runner, self.term_grace = runner, term_grace
        self.environ = os.environ if environ is None else environ
        self.logs_root = logs_root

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
        return run_event(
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
        )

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
            return refused_result("pre-create", exc.message)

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
                return refused_result("post-create", exc.message)
        return self._run("post-create", record, wt.cwd, on_tick)
