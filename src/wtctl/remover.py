"""``remove`` of a worktree (docs/interface.md, Remove order steps 1 to 11, Partial records).

The flow is: lease, integrity and lock, baseline, in use and holders, mirror refresh, content
checks, confirmation, ``pre-remove`` hooks, the step-9 re-check and fd-based deletion under the
per-clone lease, the branch, the record. Every refusal is the first by the documented precedence;
``--force`` (a human) overrides only ``held``, the dirty and unpushed checks and a fetch failure,
and never anything that is new at the step-9 re-check.

The record is moved to ``partial`` before the first entry is deleted and to ``removed`` after the
last, so a crash at any point in between leaves a truthful record that only a human can finish.

``reconcile`` leaves records this command left ``partial`` alone (finishing them is
human-only).

TODO(#7): the record object comes from ``wtctl.record_view`` once list/show land.
"""

from __future__ import annotations

import dataclasses
import json
import os
import sys
from typing import Any

from . import (
    audit,
    baselinesvc,
    fsafe,
    fsafe_child,
    hooks,
    idlewait,
    linkcheck,
    localbase,
    output,
    reconcile_probe,
    removal_content,
    removal_delete,
    removal_integrity,
    removal_status,
    removalfs,
    worktrees,
)
from .commands import status as status_cmd
from .commands.create import record_object
from .context import Context, Result
from .errors import UsageError, WtctlError
from .gitsetup import open_git, with_filters
from .hardgit import FETCH_CAUSES, Git
from .mirror import Mirror, Tips
from .removal_status import DIRTY, ORDER, UNPUSHED, Status
from .state import LIVE_STATES, TOMBSTONE_STATES, Record, State, clone_lease, record_lease

REMOVE_HOOKS = ("pre-remove", "post-remove")
SHA_LEN = 40
IN_PROGRESS = "removal in progress: if this record is still partial, the removal did not finish"
RECHECKED = ("tracked", "untracked", "ignored", "stash")  # the content checks of step 9


@dataclasses.dataclass
class Options:
    merged_head: str | None
    keep_branch: bool
    holder: str | None
    force: bool
    override_escalation: bool
    hook_flags: dict[str, list[str]]
    wait_idle: int = 0  # seconds


def _escape(text: str) -> str:
    return fsafe.escape_for_details(text)


def _submodule_details(details: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The findings about submodules: what the step-9 re-check compares (the other
    ``nested_repos`` findings are not re-checked). An ``incomplete`` detail is one: a submodule
    check that could not finish must not pass the re-check."""
    return [
        d for d in details if d.get("detail") in ("submodule", "submodule_unpushed", "incomplete")
    ]


def _details_key(details: list[dict[str, Any]]) -> set[str]:
    return {json.dumps(d, sort_keys=True) for d in details}


@dataclasses.dataclass
class Plan:
    """What step 10 will do with the branch, decided (and audited) before anything is deleted."""

    branch: str | None = None
    tip: str | None = None
    delete: bool = False
    kept_reason: str | None = None
    base: localbase.Base | None = None  # local mode: the base the tip was found contained in


class Remover:
    def __init__(self, ctx: Context, opts: Options, record_id: str) -> None:
        self.ctx = ctx
        self.o = opts
        self.rid = record_id
        self.config = ctx.config
        self.state: State = ctx.state
        self.journal = audit.journal_for(ctx)
        self.warnings: list[str] = []
        self.checks: dict[str, dict[str, Any]] = {}
        self.overridden: list[str] = []
        self.budget = fsafe_child.Budget()
        # the deletion has a budget of its own, so the earlier steps cannot starve it
        self.del_budget = fsafe_child.Budget()
        self.decision_ids: list[str] = list(ctx.decision_ids)
        self.head: str | None = None
        self.mirror: Mirror | None = None
        self.tips: Tips | None = None
        self.merged_verified = False
        self.step6: dict[str, set[str]] = {}
        self.step6_failed: dict[str, set[str]] = {}  # what --force overrode at step 6
        self.flipped = False  # this command moved the record to `partial`
        self.idle = idlewait.IdleWait(ctx, opts.wait_idle)
        self.waited = False  # the wait before step 9 found a process
        self.local_mode = False  # the repo is in local mode: containment, no mirror
        self.contain: localbase.Containment | None = None  # the latest reading of the base
        self.head_contained = False  # HEAD was contained in the base at step 9
        self.step6_full: dict[str, set[str]] = {}  # local mode: every detail seen at step 6
        self.audit_common: dict[str, Any] = {}
        self.ignored_deletions: dict[str, Any] | None = None  # local mode: the latest listing

    # -- entry --------------------------------------------------------------------------------

    def run(self) -> Result:
        self.git: Git = open_git(self.config, self.ctx.gateway)
        try:
            with self.state.lease(record_lease(self.rid), wait=self.config.lease_wait_s) as lease:
                self.rlease = lease
                return self._locked(self._fresh())
        except WtctlError as exc:
            self._log_failure(exc)
            raise

    def _fresh(self) -> Record:
        rec = self.state.get_record(self.rid)
        if rec is None or rec["state"] in TOMBSTONE_STATES:
            self.state.resolve(self.rid)  # raises not_found (with the tombstone's details)
            raise WtctlError("not_found", f"no record {self.rid}")
        return rec

    def _locked(self, rec: Record) -> Result:
        removal_status.require_removal_supported(self.config, rec)
        removal_status.require_merged_head_allowed(self.config, rec, self.o.merged_head)
        self._resolved(rec)
        self.settings = self.config.repo(rec["repo"])
        self.local_mode = self.settings.local_mode
        self._status(rec)
        if rec["state"] == "partial" and rec["dir_id"] is None:
            rebound = self._rebind(rec)
            if rebound is None:
                return self._finish_unplaced(rec)
            rec = self.rec = rebound
            self._status(rec)
        return self._normal(rec)

    def _resolved(self, rec: Record) -> None:
        """Step 1: what the record itself refuses."""
        self.rec = rec
        if rec["admin_dir"] is None and rec["state"] != "creating":
            raise self._refuse("main_worktree", f"{rec['path']} is the clone's main worktree")
        if rec["state"] not in ("active", "partial"):
            raise self._refuse("unlinked", f"{rec['id']} is {rec['state']}, not active")
        if not rec["owned"] or rec["state"] == "partial":
            self.ctx.require_human()

    def _status(self, rec: Record) -> None:
        self.st = Status(self.ctx, rec)
        self.st.git = self.git
        self.st.budget = self.budget
        self.st.warnings = self.warnings
        self.st.checks = self.checks

    # -- refusals -----------------------------------------------------------------------------

    def ordered(self) -> dict[str, dict[str, Any]]:
        return {k: self.checks[k] for k in ORDER if k in self.checks}

    def _refuse(self, reason: str, message: str, **fields: Any) -> WtctlError:
        details = fields.pop("details", None)
        extra: dict[str, Any] = {} if details is None else {"details": details}
        return WtctlError(
            "refused", message, reason=reason, checks=self.ordered(), **fields, **extra
        )

    def _unlinked(self, message: str) -> WtctlError:
        return self._refuse("unlinked", message)

    # -- steps 2 to 4 -------------------------------------------------------------------------

    def _links(self, st: Status) -> None:
        """Integrity, then the lock (step 2): ``unlinked`` or ``locked``."""
        rec = st.record
        if rec["dir_id"] is None:
            st.checks["integrity"] = {
                "status": "fail",
                "details": [{"step": "path", "expected": rec["path"], "actual": None}],
            }
            raise self._unlinked(f"{rec['id']} has no recorded directory identity")
        check, links = removal_integrity.integrity_check(self.state, rec, self.git)
        st.checks["integrity"] = check
        if links is None:
            raise self._unlinked(f"{_escape(rec['path'])} is not the recorded worktree")
        lock = removal_integrity.lock_check(rec)
        st.checks["locked"] = lock
        if lock["status"] == "fail":
            reason = lock["details"][0]["lock_reason"]
            raise self._refuse("locked", f"{rec['id']} is locked", details={"lock_reason": reason})
        if lock["status"] != "pass":
            raise self._unlinked(f"the admin entry of {rec['id']} cannot be opened")

    def _baseline(self, st: Status) -> None:
        """Step 3: a git-class change refuses, a claude-class change is a warning."""
        st.baseline()
        check = st.checks["baseline"]
        if check["status"] != "fail":
            return
        current = st.baseline_current
        assert current is not None
        err = baselinesvc.refusal(st.record, current, check["details"])
        raise WtctlError("refused", err.message, **{**err.fields, "checks": self.ordered()})

    def _in_use(self, st: Status) -> None:
        st.in_use()
        check = st.checks["in_use"]
        if check["status"] == "fail":
            raise self._refuse(
                "in_use",
                f"{st.record['id']} is in use by {len(check['details'])} process(es)",
                processes=check["details"],
            )
        if check["status"] != "pass":
            raise self._refuse(
                "in_use",
                f"cannot tell whether {st.record['id']} is in use: no process scanner works",
                processes=[],
            )

    def _held(self, st: Status, *, recheck: bool) -> None:
        st.held(self.o.holder)
        check = st.checks["held"]
        if check["status"] == "pass":
            return
        holders = list(st.record["holders"])
        if recheck:
            known = self.step6.get("held", set())
            if not self.o.force or _details_key(check["details"]) - known:
                raise self._refuse(
                    "held", f"{st.record['id']} has a new holder", details={"holders": holders}
                )
            return
        if not self.o.force:
            raise self._refuse("held", f"{st.record['id']} is held", details={"holders": holders})
        self.overridden.append("held")

    def _gates(self, st: Status, *, recheck: bool) -> None:
        self._links(st)
        self._baseline(st)
        self._in_use(st)
        self._held(st, recheck=recheck)

    # -- the normal flow ----------------------------------------------------------------------

    def _await_located(self, rec: Record) -> Record:
        """``--wait-idle``: wait for a worktree that passes integrity, then read the record again,
        so every step from 2 on runs on what is there after the wait."""
        if not self.idle.pending or rec["dir_id"] is None:
            return rec
        _, links = removal_integrity.integrity_check(self.state, rec, self.git)
        if links is None:
            return rec
        self.idle.wait(rec, self._check_lease)
        fresh = self._fresh()
        self._resolved(fresh)
        self._status(fresh)
        return fresh

    def _pointers_gone(self, rec: Record) -> bool:
        """A ``partial`` record that step 2 routes to :meth:`_finish_partial`."""
        if rec["state"] != "partial" or rec["dir_id"] is None:
            return False
        check, links = removal_integrity.integrity_check(self.state, rec, self.git)
        if links is not None or check["details"][0]["step"] not in (
            removal_status.PARTIAL_FALLBACK_STEPS
        ):
            return False
        self.st.checks["integrity"] = check
        return True

    def _await_partial(self, rec: Record) -> Record:
        """``--wait-idle`` for a ``partial`` record without pointers: wait when the remaining
        directory is verified, then read the record again. The caller routes it anew, since the
        pointers may be back."""
        if not self.idle.pending:
            return rec
        probe = Status(self.ctx, rec)
        probe.partial_worktree_unlinked()
        if probe.checks.get("integrity", {}).get("status") != "pass":
            return rec
        self.idle.wait(rec, self._check_lease)
        fresh = self._fresh()
        self._resolved(fresh)
        self._status(fresh)
        return fresh

    def _normal(self, rec: Record) -> Result:
        rec = self._await_located(rec)
        if self._pointers_gone(rec):
            rec = self._await_partial(rec)
            if self._pointers_gone(rec):
                return self._finish_partial(rec)
        st = self.st
        self._gates(st, recheck=False)
        if rec["state"] == "partial":
            self.warnings.append(
                f"{_escape(rec['path'])} is partial: a previous removal left it behind"
                + (f" ({_escape(rec['last_error'])})" if rec["last_error"] else "")
            )
        self._fetch()
        self._content()
        self._confirm_normal()
        self._pre_hooks()
        return self._delete_normal()

    # -- step 5 -------------------------------------------------------------------------------

    def _mirror(self) -> Mirror:
        return self.st.mirror_for()

    def _fetch(self) -> None:
        if self.local_mode:  # no mirror is created, refreshed or read
            self.checks["fetch"] = removal_content.skipped()
            return
        try:
            mirror = self._mirror()
            with self.state.lease(mirror.lease_name, wait=self.config.lease_wait_s) as lease:
                self.mirror = mirror
                self.tips = mirror.refresh(lease).tips
        except WtctlError as exc:
            if exc.code not in ("fetch_failed", "auth_required") or not self.o.force:
                raise
            details = exc.fields.get("details") or {}
            cause = details.get("cause") if details.get("cause") in FETCH_CAUSES else None
            self.checks["fetch"] = {
                "status": "fail",
                "details": [{"code": exc.code, "cause": cause, "message": _escape(exc.message)}],
            }
            self.overridden.append("fetch")
            self.tips = Tips({})  # nothing is pushed
            self.warnings.append(
                "the mirror could not be refreshed (overridden by --force); nothing counts as "
                "pushed, so the branch is kept"
            )
            return
        self.checks["fetch"] = {"status": "pass", "details": []}

    # -- step 6 -------------------------------------------------------------------------------

    def _inputs(self, st: Status) -> removal_content.Inputs:
        rec = st.record
        git = with_filters(
            self.git, self.settings.allow_filters, self.ctx.gateway, self.warnings.append
        )
        inp = removal_content.Inputs(
            git=git,
            state=self.state,
            record=rec,
            config=self.config,
            disposable=self.settings.disposable,
            mirror=self.mirror,
            tips=self.tips,
            merged_head=self.o.merged_head,
            budget=self.budget,
            warnings=self.warnings,
        )
        if self.local_mode:  # the base is read again at every use: step 6, 9 and the waits
            inp.local = self._containment(rec)
            inp.no_remote = self.settings.remote is None or rec["remote"] is None
        return inp

    def _containment(self, rec: Record) -> localbase.Containment:
        """The base as it is now, and containment in it."""
        base = localbase.read_base(self.git, rec, self.settings)
        self.contain = localbase.Containment(self.git, rec["common_dir"], base)
        return self.contain

    def _content(self) -> None:
        inp = self._inputs(self.st)
        try:
            self.checks.update(removal_content.run_all(inp))
            self.ignored_deletions = inp.ignored_deletions
            self.head = removal_content.head_sha(inp)
        except fsafe.FsafeError as exc:
            self.checks["integrity"] = {
                "status": "fail",
                "details": [
                    {
                        "step": linkcheck.exc_step(exc, self.rec),
                        "expected": self.rec["path"],
                        "actual": None,
                    }
                ],
            }
            raise self._unlinked(
                f"{_escape(self.rec['path'])} changed while it was being checked ({exc.kind})"
            ) from exc
        self.merged_verified = removal_content.merged_head_ok(inp, self.head)
        for name in (*DIRTY, *UNPUSHED):
            if self.checks[name]["status"] not in ("pass", "fail"):
                raise WtctlError("internal", f"the check {name} could not run")
        failed = [n for n in (*DIRTY, *UNPUSHED) if self.checks[n]["status"] == "fail"]
        if failed and not self.o.force:
            dirty = any(n in DIRTY for n in failed)
            raise self._refuse("dirty" if dirty else "unpushed", self._unpushed_message(dirty))
        self.overridden += failed
        self.overridden = [n for n in removal_status.FORCEABLE if n in self.overridden]
        self.step6_failed = {n: _details_key(self.checks[n]["details"]) for n in failed}
        for name in (*RECHECKED, "held"):
            self.step6[name] = _details_key(self.checks[name]["details"])
        self.step6["nested_repos"] = _details_key(
            _submodule_details(self.checks["nested_repos"]["details"])
        )
        self.step6["unpushed_head"] = _details_key(
            _submodule_details(self.checks["unpushed_head"]["details"])
        )
        for name in ("nested_repos", "unpushed_head", "unpushed_branches"):
            self.step6_full[name] = _details_key(self.checks[name]["details"])

    def _unpushed_message(self, dirty: bool) -> str:
        if dirty:
            return f"{self.rid} has changes that would be lost"
        if not self.local_mode:
            return f"{self.rid} has commits that are not pushed"
        text = f"{self.rid} has commits that are not contained in the local base"
        if any(
            d.get("branch") is None and d.get("sha") is not None
            for d in self.checks["unpushed_branches"]["details"]
        ):
            text += (
                "; a commit that no branch, tag or reflog keeps would be lost: tag the reported "
                "sha or merge it into the base (a rescue branch does not clear it)"
            )
        return text

    # -- step 7 -------------------------------------------------------------------------------

    def _summary(self) -> str:
        lines = [f"remove {self.rec['name']} ({_escape(self.rec['path'])})"]
        for name, check in self.ordered().items():
            if check["status"] not in ("pass",):
                lines.append(f"  {name}: {check['status']} ({len(check['details'])})")
        listing = removal_content.ignored_summary(self.ignored_deletions)
        lines += [output.escape_control(x) for x in listing]
        if self.overridden:
            lines.append(f"  --force overrides: {', '.join(self.overridden)}")
        lines += [f"  warning: {w}" for w in self.warnings]
        return "\n".join(lines)

    def _confirm(self, summary: str) -> None:
        if self.ctx.yes:
            return
        if not self.ctx.runtime.stdin_isatty:
            raise WtctlError(
                "confirmation_required",
                f"removing {self.rid} needs confirmation: pass --yes, or run it from a terminal",
            )
        sys.stderr.write(summary + "\nRemove? [y/N] ")
        sys.stderr.flush()
        answer = sys.stdin.readline().strip().lower() if sys.stdin is not None else ""
        if answer not in ("y", "yes"):
            raise WtctlError("confirmation_required", f"removing {self.rid} was not confirmed")

    def _confirm_normal(self) -> None:
        self._confirm(self._summary())

    # -- step 8 -------------------------------------------------------------------------------

    def _pre_hooks(self) -> None:
        rec = self.rec
        payload = hooks.build_payload(
            "pre-remove",
            object_type="worktree",
            object_id=rec["id"],
            repo=rec["repo"],
            labels=rec["labels"],
            record=record_object(rec, self.state.bootstrap_summary(rec["id"])),
            checks=self.ordered(),
            merged_head=self.o.merged_head,
            overridden=list(self.overridden),
            actor=self.ctx.actor.value,
            decision_ids=list(self.ctx.decision_ids),
        )
        env = hooks.hook_env(
            self.config,
            os.environ,
            hook="pre-remove",
            object_id=rec["id"],
            object_type="worktree",
            path=rec["path"],
            repo=rec["repo"],
        )
        specs = hooks.configured_hooks(
            self.config, "pre-remove", self.o.hook_flags.get("pre-remove", [])
        )
        try:
            out = hooks.run_pre_hooks(
                "pre-remove",
                specs,
                payload,
                env=env,
                actor=self.ctx.actor,
                override_escalation=self.o.override_escalation,
                decision_ids=self.ctx.decision_ids,
                on_tick=self.rlease.renew,
            )
        except WtctlError as exc:
            self._log_hooks(getattr(exc, "hook_runs", ()))
            raise
        self._log_hooks(out.runs)
        self.warnings += out.warnings
        self.decision_ids = list(out.decision_ids)

    def _log_hooks(self, runs: Any) -> None:
        for r in runs:
            self._log(
                "hook",
                "warn" if (r.exit_code or r.timed_out or r.start_error) else "info",
                {
                    "hook": r.hook,
                    "cmd": r.cmd,
                    "exit": r.exit_code,
                    "timed_out": r.timed_out,
                    "duration": r.duration,
                    "stderr": r.stderr,
                },
            )

    # -- step 9 to 11 -------------------------------------------------------------------------

    def _recheck(self) -> Status:
        """Step 9 before any deletion: the checks again, under the per-clone lease. A failure
        that is new since step 6 refuses even under ``--force``. After a wait for a process
        (``self.waited``), every step 6 check runs again first."""
        st = Status(self.ctx, self._fresh_record())
        st.git = self.git
        st.budget = self.budget
        st.checks = self.checks  # a refusal shows the re-check's results
        self._gates(st, recheck=True)
        for w in st.warnings:
            if w not in self.warnings:
                self.warnings.append(w)
        if self.waited:
            self._content_after_wait(st)
        inp = self._inputs(st)
        try:
            head = removal_content.head_sha(inp)
            results = removal_content.tracked_untracked_ignored(inp)
            if self.local_mode:  # what is deleted is the list this re-check saw
                self.ignored_deletions = inp.ignored_deletions
            results["stash"] = removal_content.stash(inp, head)
            nested = removal_content.nested_repos(inp)
            sub_dirty = _submodule_details(nested["details"])
            sub_unpushed = _submodule_details(inp.sub_unpushed)
        except fsafe.FsafeError as exc:
            raise self._unlinked(
                f"{_escape(self.rec['path'])} changed while it was re-checked ({exc.kind})"
            ) from exc
        new = False
        shown = dict(self.checks)
        for name in RECHECKED:
            res = results[name]
            if res["status"] not in ("pass", "fail"):
                raise WtctlError("internal", f"the check {name} could not run at the re-check")
            added = [
                d for d in res["details"] if json.dumps(d, sort_keys=True) not in self.step6[name]
            ]
            if added:
                new = True
                shown[name] = {"status": "fail", "details": added}
        if self.local_mode:  # the whole check, not only its submodule findings
            sub_dirty = nested["details"]
        added = [
            d
            for d in sub_dirty
            if json.dumps(d, sort_keys=True)
            not in (
                self.step6_full["nested_repos"] if self.local_mode else self.step6["nested_repos"]
            )
        ]
        if added:
            new = True
            shown["nested_repos"] = {"status": "fail", "details": added}
        if new:
            self.checks.update(shown)
            raise self._refuse("dirty", f"{self.rid} changed after the checks: new changes found")
        added = [
            d
            for d in sub_unpushed
            if json.dumps(d, sort_keys=True) not in self.step6["unpushed_head"]
        ]
        if added:
            self.checks["unpushed_head"] = {"status": "fail", "details": added}
            raise self._refuse(
                "unpushed", f"a submodule of {self.rid} has commits that are not pushed"
            )
        if head != self.head:
            self.checks["unpushed_head"] = {
                "status": "fail",
                "details": [{"sha": head, "detail": "head_moved"}],
            }
            raise self._refuse("unpushed", f"HEAD of {self.rid} moved after the checks")
        if self.local_mode:
            self._recheck_containment(inp, head)
        return st

    def _recheck_containment(self, inp: removal_content.Inputs, head: str) -> None:
        """Local mode, step 9: the base is read again (``inp`` holds the new reading) and
        ``unpushed_head`` and ``unpushed_branches`` run again; anything step 6 did not report
        refuses, also under ``--force`` (a base reset, deleted, renamed or made symbolic since)."""
        results = {
            "unpushed_head": removal_content.unpushed_head(inp, head),
            "unpushed_branches": removal_content.unpushed_branches(inp, head),
        }
        new: dict[str, dict[str, Any]] = {}
        for name, res in results.items():
            if res["status"] not in ("pass", "fail"):
                raise WtctlError("internal", f"the check {name} could not run at the re-check")
            added = [
                d
                for d in res["details"]
                if json.dumps(d, sort_keys=True) not in self.step6_full[name]
            ]
            if added:
                new[name] = {"status": "fail", "details": added}
        if new:
            self.checks.update(new)
            raise self._refuse(
                "unpushed",
                f"{self.rid} is no longer contained in the local base: it changed after the checks",
            )
        assert inp.local is not None
        self.head_contained = inp.local.contains(head).pushed

    def _content_after_wait(self, st: Status) -> None:
        """A process that was waited for may have written anything, also where step 9 does not
        look: run the step 6 checks again and refuse what was not already overridden."""
        inp = self._inputs(st)
        inp.budget = fsafe_child.Budget()  # the walks of step 9 keep theirs
        inp.warnings = []
        try:
            results = removal_content.run_all(inp)
        except fsafe.FsafeError as exc:
            raise self._unlinked(
                f"{_escape(self.rec['path'])} changed while it was re-checked ({exc.kind})"
            ) from exc
        self.warnings += [w for w in inp.warnings if w not in self.warnings]
        new: dict[str, dict[str, Any]] = {}
        for name in (*DIRTY, *UNPUSHED):
            res = results[name]
            if res["status"] not in ("pass", "fail"):
                raise WtctlError("internal", f"the check {name} could not run at the re-check")
            if res["status"] != "fail":
                continue
            known = self.step6_failed.get(name, set())
            added = [d for d in res["details"] if json.dumps(d, sort_keys=True) not in known]
            if added:
                new[name] = {"status": "fail", "details": added}
        if new:
            self.checks.update(new)
            dirty = any(n in DIRTY for n in new)
            raise self._refuse(
                "dirty" if dirty else "unpushed",
                f"{self.rid} changed while it was waited for: new findings",
            )

    def _fresh_record(self) -> Record:
        rec = self.state.get_record(self.rid)
        if rec is None or rec["state"] not in LIVE_STATES:
            raise WtctlError("busy", f"record {self.rid} changed while it was being removed")
        return rec

    def _delete_normal(self) -> Result:
        rec = self.rec
        # before the clone lease: it is never held waiting
        self.waited = self.idle.wait(rec, self._check_lease)
        with self.state.lease(clone_lease(rec["clone_path"]), wait=self.config.lease_wait_s):
            st9 = self._recheck()
            rec = st9.record
            plan = self._plan_branch(rec)
            prepared = self._prepare_audits(rec, plan)
            admin = removal_delete.admin_check(self.state, rec, self.del_budget)
            if isinstance(admin, fsafe.FsafeError) or not admin.present:
                raise self._unlinked(f"the admin entry of {rec['id']} cannot be opened")
            if admin.gitdir != os.path.join(rec["path"], ".git"):
                raise self._unlinked(f"the admin entry of {rec['id']} names another path")
            if admin.locked or removal_integrity.lock_check(rec)["status"] != "pass":
                raise self._refuse("locked", f"{rec['id']} is locked", details={"lock_reason": ""})
            self._check_lease()
            self._begin(rec)
            outcome = removal_delete.delete_worktree(self.state, rec, self.del_budget)
            self._after_tree(outcome, rec, prepared)
            self._check_lease()
            self._head_still_contained(rec, prepared)
            self._finish_admin(rec, prepared)
            self._check_lease()
            self._late_audit(rec, prepared.ok, "remove")  # before the branch is touched
            branch_deleted, kept = self._branch(rec, plan, prepared)
        return self._finish(rec, branch_deleted, kept)

    # -- the unplaced flow --------------------------------------------------------------------

    def _rebind(self, rec: Record) -> Record | None:
        """A ``partial`` record with no ``dir_id`` (create or reconcile could not verify the
        directory because a mount covered it): when the directory is verifiably the worktree now
        (no mount, the pointers match the admin entry, as reconcile's adoption checks them) its
        identity is recorded and the removal goes on as for any ``partial`` record. ``None``
        otherwise."""
        try:
            links = linkcheck.verify_links(rec, self.state)
        except WtctlError:
            return None
        self.state.transition(rec["id"], "partial", "partial", dir_id=links.dir_id)
        return self._fresh_record()

    def _plan_unplaced(self, rec: Record) -> Plan:
        """The branch is deleted only when this create made it, it is still at the sha it was
        made at (``head_at_create``, compare-and-swap) and no other worktree has it."""
        plan = Plan(branch=rec["branch"])
        if not rec["created_branch"] or not rec["branch"]:
            plan.kept_reason = "not_created"
        elif not self.config.remove.delete_branch:
            plan.kept_reason = "disabled"
        elif self.o.keep_branch:
            plan.kept_reason = "keep_branch"
        else:
            self._plan_unplaced_branch(rec, plan)
        return plan

    def _symbolic_branch(self, common: str, branch: str, plan: Plan) -> bool:
        """A branch that is now a symbolic ref is kept: its tip is another branch's."""
        if not worktrees.is_symbolic_branch(self.git, common, branch):
            return False
        plan.kept_reason = "unpushed"
        self.warnings.append(
            f"the branch {_escape(branch)} {worktrees.SYMBOLIC_OR_UNREADABLE}; it was kept"
        )
        return True

    def _plan_unplaced_branch(self, rec: Record, plan: Plan) -> None:
        common, branch = rec["common_dir"], str(rec["branch"])
        ref = f"refs/heads/{branch}"
        if self._symbolic_branch(common, branch, plan):
            return
        r = self.git.run(
            ["rev-parse", "--verify", "-q", ref], git_dir=common, cwd=common, timeout=60
        )
        tip = r.out.strip()
        if r.returncode != 0 or r.timed_out or len(tip) != SHA_LEN:
            plan.kept_reason = "not_created"
            self.warnings.append(f"the branch {_escape(branch)} no longer exists")
            return
        if tip != rec["head_at_create"]:
            plan.kept_reason = "unpushed"
            self.warnings.append(
                f"the branch {_escape(branch)} moved since the worktree was created; it was kept"
            )
            return
        try:
            entries = worktrees.worktree_entries(self.git, common)
        except WtctlError:
            plan.kept_reason = "checked_out_elsewhere"
            self.warnings.append("the worktrees of the clone could not be listed; branch kept")
            return
        mine = os.path.realpath(rec["path"])
        if any(e.branch == ref and os.path.realpath(e.path) != mine for e in entries):
            plan.kept_reason = "checked_out_elsewhere"
            return
        plan.tip = tip
        if self.local_mode:  # an unplaced record is judged by containment too
            self._plan_contained(rec, plan, tip)
            return
        plan.delete = True

    def _finish_unplaced(self, rec: Record) -> Result:
        """A ``partial`` record whose directory cannot be verified (a mount covers it, or it is
        not the worktree): the directory is never opened for deletion. Only what wtctl can verify
        elsewhere is cleared, the admin entry (through the recorded common dir) and the branch
        (compare-and-swap). The record becomes ``removed`` only when the planned path is then
        absent; otherwise it stays ``partial`` and the directory is left for a human."""
        for name in ("integrity", "locked", "baseline", "fetch", "held"):
            self.checks[name] = removal_content.skipped()
        self.checks.update(removal_content.not_run())
        self._in_use(self.st)
        plan = self._plan_unplaced(rec)
        shown = [_escape(rec["path"])]
        self._confirm(
            "\n".join(
                [
                    f"finish removing {rec['name']}: the admin entry and the branch only; "
                    f"{shown[0]} is not verified and is left untouched",
                    *self.warnings,
                ]
            )
        )
        self._pre_hooks()
        with self.state.lease(clone_lease(rec["clone_path"]), wait=self.config.lease_wait_s):
            rec = self._fresh_record()
            admin = removal_delete.admin_check(self.state, rec, self.del_budget)
            if isinstance(admin, fsafe.FsafeError):
                raise self._unlinked(f"the admin entry of {rec['id']} cannot be opened")
            if admin.locked:
                self._locked_gate(rec, removal_integrity.lock_check(rec))
                raise self._refuse("locked", f"{rec['id']} is locked", details={"lock_reason": ""})
            self.checks["locked"] = {"status": "pass", "details": []}
            prepared = self._prepare_audits(rec, plan)
            self._check_lease()
            self._admin_head_secured(rec, prepared)
            self._finish_admin(rec, prepared)
            self._check_lease()
            branch_deleted, kept = self._branch(rec, plan, prepared)
            self._check_lease()
            kind, _ = reconcile_probe.planted(self.state, rec)
            if kind != "absent":
                self._left_unplaced(rec, prepared, shown, kind)
            self._late_audit(rec, prepared.ok, "remove")
        return self._finish(rec, branch_deleted, kept)

    def _left_unplaced(self, rec: Record, prepared: Prepared, shown: list[str], kind: str) -> None:
        why = "a mount point" if kind == "mount" else "not verifiable as the worktree"
        error = (
            f"{shown[0]} was left untouched ({why}); inspect or unmount it and run `wtctl remove` "
            "again if it then is the worktree; an empty or foreign leftover directory needs "
            "removing by hand, or `wtctl forget` the record"
        )
        self.state.transition(rec["id"], "partial", "partial", last_error=error[:500])
        note = self._audit_failed(prepared)
        raise WtctlError(
            "partial",
            f"removing {rec['id']}: the admin entry and the branch were cleared where they could "
            f"be, but {shown[0]} was left ({why}){note}",
            details={"remaining_path": shown[0], "remaining": shown},
        )

    # -- the partial flow ---------------------------------------------------------------------

    def _finish_partial(self, rec: Record) -> Result:
        """A ``partial`` record whose pointers are gone: no git, no content checks."""
        st = self.st
        st.partial_worktree_unlinked()
        if st.checks.get("integrity", {}).get("status") != "pass":
            raise self._unlinked(f"{_escape(rec['path'])} is not the recorded remaining path")
        self._locked_gate(rec, st.checks["locked"])
        st.skip_git_checks()
        self._in_use(st)
        st.checks["held"] = {"status": "skipped", "details": []}
        entries = self._remaining_listing(rec)
        self._confirm("\n".join([f"finish removing {rec['name']}", *entries, *self.warnings]))
        self._pre_hooks()
        with self.state.lease(clone_lease(rec["clone_path"]), wait=self.config.lease_wait_s):
            again = Status(self.ctx, self._fresh_record())  # the hooks and the prompt took time
            again.budget = self.budget
            again.checks = self.checks
            again.warnings = self.warnings
            self._in_use(again)
            plan = Plan(kept_reason=self._partial_kept_reason(rec))
            prepared = self._prepare_audits(rec, plan)
            admin = removal_delete.admin_check(self.state, rec, self.del_budget)
            if isinstance(admin, fsafe.FsafeError):
                raise self._unlinked(f"the admin entry of {rec['id']} cannot be opened")
            if admin.locked:
                self._locked_gate(rec, removal_integrity.lock_check(rec))
                raise self._refuse("locked", f"{rec['id']} is locked", details={"lock_reason": ""})
            self._check_lease()
            self._begin(rec)
            outcome = removal_delete.delete_worktree(self.state, rec, self.del_budget)
            self._after_tree(outcome, rec, prepared)
            self._check_lease()
            self._admin_head_secured(rec, prepared)
            self._finish_admin(rec, prepared)
            self._check_lease()
            self._late_audit(rec, prepared.ok, "remove")
        return self._finish(rec, False, plan.kept_reason)

    def _locked_gate(self, rec: Record, lock: dict[str, Any]) -> None:
        """Nothing overrides the lock of the admin entry, finishing a partial record included."""
        if lock["status"] == "fail":
            self.checks["locked"] = lock
            reason = lock["details"][0]["lock_reason"]
            raise self._refuse("locked", f"{rec['id']} is locked", details={"lock_reason": reason})

    def _check_lease(self) -> None:
        """The record lease is what keeps another wtctl out: once it is lost, stop (the record
        is as truthful as the last step left it)."""
        if self.rlease.lost:
            raise WtctlError("busy", f"the lease on {self.rid} was lost during the removal")

    def _partial_kept_reason(self, rec: Record) -> str:
        if not rec["created_branch"]:
            return "not_created"
        if not self.config.remove.delete_branch:
            return "disabled"
        if self.o.keep_branch:
            return "keep_branch"
        self.warnings.append(
            "the branch was kept: the pushed state is not checked when finishing a partial removal"
        )
        return "unpushed"

    def _remaining_listing(self, rec: Record) -> list[str]:
        try:
            args = {**removalfs.walk_args(self.state, rec), "list_limit": 100}
            res = removalfs.run("walk", args, self.budget)
        except fsafe.FsafeError:
            return []
        if not res.ok or res.value is None:
            return []
        root = rec["path"].rstrip("/")
        lines = [f"  {_escape(rec['path'])}: {res.value['count']} entries"]
        lines += ["  " + _escape("/".join([root, *e])) for e in res.value.get("entries", [])]
        return lines

    # -- deletion bookkeeping -----------------------------------------------------------------

    def _begin(self, rec: Record) -> None:
        """Mark the record `partial` before anything is deleted (a crash then leaves a truthful
        record)."""
        if rec["state"] == "active":
            self.state.transition(rec["id"], "active", "partial", last_error=IN_PROGRESS)
            self.flipped = True

    def _revert(self, rec: Record) -> None:
        """Nothing was deleted: the record is as it was."""
        if self.flipped:
            self.state.transition(rec["id"], "partial", "active", last_error=None)
            self.flipped = False

    def _after_tree(
        self, outcome: removal_delete.TreeOutcome, rec: Record, prepared: Prepared
    ) -> None:
        if outcome.status == "refused":
            self._revert(rec)
            why = outcome.error.kind if outcome.error else "unknown"
            hint = "; unmount it first" if why == "mount_point" else ""
            raise self._unlinked(
                f"{_escape(rec['path'])} is not the recorded worktree ({why}){hint}"
            )
        if outcome.status == "partial":
            self._partial(rec, rec["path"], outcome.remaining, outcome.remaining_total, prepared)

    def _head_still_contained(self, rec: Record, prepared: Prepared) -> None:
        """Local mode: deleting the tree takes time and the admin entry's ``HEAD`` may be the last
        reference to a detached commit, and the entry's reflog the last one to the abandoned
        commits. So just before the admin entry goes, the base is read again: ``HEAD`` of step 9
        must still be contained (it was, at step 9) and ``unpushed_branches`` must report nothing
        that step 6 did not, or the entry and the branch are kept and the record stays
        ``partial``."""
        if not self.local_mode or self.head is None:
            return
        inp = self._inputs(self.st)  # reads the base again
        cont = self.contain
        assert cont is not None
        head_lost = self.head_contained and not cont.contains(self.head).pushed
        added = [] if head_lost else self._new_unpushed_branches(inp, self.head)
        if not head_lost and not added:
            return
        admin = _escape(str(rec["admin_dir"]))
        if head_lost:
            base = cont.base
            why = f"the base is unavailable ({base.problem})" if base.problem else "the base moved"
            what = f"HEAD {self.head} is no longer contained in it"
        else:
            self.checks["unpushed_branches"] = {"status": "fail", "details": added}
            why = "the base moved"
            what = "commits of the worktree are no longer contained in it or kept by a reference"
        error = (
            f"{why}: {what}; the admin entry and the branch were kept: secure those commits "
            "(tag them or merge them) and run remove again"
        )
        self.state.transition(rec["id"], ("active", "partial"), "partial", last_error=error[:500])
        note = self._audit_failed(prepared)
        raise WtctlError(
            "partial",
            f"removing {rec['id']} stopped before its admin entry: {error}{note}",
            details={"remaining_path": admin, "remaining": [admin]},
        )

    def _new_unpushed_branches(self, inp: removal_content.Inputs, head: str) -> list[Any]:
        """The ``unpushed_branches`` findings now that step 6 did not report."""
        res = removal_content.unpushed_branches(inp, head)
        if res["status"] not in ("pass", "fail"):
            raise WtctlError(
                "internal", "the check unpushed_branches could not run at the re-check"
            )
        known = self.step6_full["unpushed_branches"]
        return [d for d in res["details"] if json.dumps(d, sort_keys=True) not in known]

    def _admin_head_secured(self, rec: Record, prepared: Prepared) -> None:
        """Local mode, a rerun of ``remove`` on a ``partial`` record: the admin entry may hold the
        last reference to a commit (a detached ``HEAD``, left there when the first run stopped
        because the base moved). Its ``HEAD`` must be contained in the base now or be reachable
        from a branch, a tag or a remote-tracking ref; otherwise refuse ``unpushed`` and keep the
        record ``partial``. ``--force`` skips the check."""
        admin = rec["admin_dir"]
        if not self.local_mode or self.o.force or not admin or not os.path.isdir(admin):
            return
        r = self.git.run(
            ["rev-parse", "--verify", "-q", "HEAD^{commit}"], git_dir=admin, cwd=admin, timeout=60
        )
        sha = r.out.strip()
        if r.timed_out or r.returncode not in (0, 1):
            raise WtctlError(
                "internal", f"the HEAD of the admin entry of {rec['id']} cannot be read"
            )
        if len(sha) != SHA_LEN:
            return  # no commit to lose
        if self._containment(rec).contains(sha).pushed:
            return
        if localbase.referenced(self.git, rec["common_dir"], sha) is not False:
            return  # kept by a ref (None: could not be listed, which is not a reason to refuse)
        self.checks["unpushed_head"] = {
            "status": "fail",
            "details": [{"sha": sha, "detail": "not_reachable"}],
        }
        note = self._audit_failed(prepared)
        raise self._refuse(
            "unpushed",
            f"the admin entry of {rec['id']} holds {sha}, which is neither contained in the local "
            "base nor kept by a branch, a tag or a remote-tracking ref; secure that commit (tag "
            f"it or merge it) and run remove again, or use --force{note}",
        )

    def _finish_admin(self, rec: Record, prepared: Prepared) -> None:
        state, remaining = removal_delete.delete_admin(self.state, rec, self.del_budget)
        if state == "foreign":
            self.warnings.append(
                f"the admin entry {_escape(rec['admin_dir'] or '')} names another path and was left"
            )
        elif state in ("partial", "failed"):
            self._partial(rec, rec["admin_dir"], remaining, max(len(remaining), 1), prepared)

    def _partial(
        self, rec: Record, path: str, remaining: list[str], total: int, prepared: Prepared
    ) -> None:
        shown = remaining or [_escape(path)]
        error = f"could not delete {shown[0]}" + (f" and {total - 1} more" if total > 1 else "")
        self.state.transition(rec["id"], ("active", "partial"), "partial", last_error=error)
        note = self._audit_failed(prepared)
        raise WtctlError(
            "partial",
            f"removing {rec['id']} left {total} entr{'y' if total == 1 else 'ies'} behind{note}",
            details={"remaining_path": _escape(path), "remaining": shown[:100]},
        )

    # -- step 10 ------------------------------------------------------------------------------

    def _plan_branch(self, rec: Record) -> Plan:
        plan = Plan(branch=rec["branch"])
        if not rec["created_branch"] or not rec["branch"]:
            plan.kept_reason = "not_created"
        elif not self.config.remove.delete_branch:
            plan.kept_reason = "disabled"
        elif self.o.keep_branch:
            plan.kept_reason = "keep_branch"
        else:
            self._plan_created_branch(rec, plan)
        return plan

    def _plan_created_branch(self, rec: Record, plan: Plan) -> None:
        common = rec["common_dir"]
        branch = str(rec["branch"])
        ref = f"refs/heads/{branch}"
        if self._symbolic_branch(common, branch, plan):
            return
        r = self.git.run(
            ["rev-parse", "--verify", "-q", ref], git_dir=common, cwd=common, timeout=60
        )
        tip = r.out.strip()
        if r.returncode != 0 or r.timed_out or len(tip) != SHA_LEN:
            plan.kept_reason = "not_created"
            self.warnings.append(f"the branch {_escape(branch)} no longer exists")
            return
        plan.tip = tip
        try:
            entries = worktrees.worktree_entries(self.git, common)
        except WtctlError:
            plan.kept_reason = "checked_out_elsewhere"
            self.warnings.append("the worktrees of the clone could not be listed; branch kept")
            return
        mine = os.path.realpath(rec["path"])
        if any(e.branch == ref and os.path.realpath(e.path) != mine for e in entries):
            plan.kept_reason = "checked_out_elsewhere"
            return
        if self.local_mode:
            self._plan_contained(rec, plan, tip)
            return
        pushed = self.mirror is not None and self.mirror.is_pushed(tip, self.tips).pushed
        merged = self.merged_verified and tip == self.o.merged_head
        if pushed or merged:
            plan.delete = True
        else:
            plan.kept_reason = "unpushed"

    def _plan_contained(self, rec: Record, plan: Plan, tip: str) -> None:
        """Local mode: the branch is deleted only when the base is available and contains its tip
        (read now; the deletion transaction verifies the base again)."""
        cont = self._containment(rec)
        if cont.contains(tip).pushed:
            plan.delete, plan.base = True, cont.base
            return
        plan.kept_reason = "unpushed"
        base = cont.base
        why = (
            f"the base is unavailable ({base.problem})"
            if base.problem
            else f"it is not contained in {_escape(str(base.ref))}"
        )
        self.warnings.append(f"the branch {_escape(str(plan.branch))} was kept: {why}")

    def _branch(self, rec: Record, plan: Plan, prepared: Prepared) -> tuple[bool, str | None]:
        if not plan.delete or plan.branch is None or plan.tip is None:
            return False, plan.kept_reason
        common = rec["common_dir"]
        if plan.base is not None:
            if not self._delete_contained(rec, plan, prepared):
                return False, "unpushed"
        elif not worktrees.delete_created_branch(self.git, common, plan.branch, plan.tip):
            self.warnings.append(
                f"the branch {_escape(plan.branch)} changed after it was checked and was kept"
            )
            return False, "unpushed"
        self.git.run(
            ["config", "--local", "--remove-section", f"branch.{plan.branch}"],
            git_dir=common,
            cwd=common,
            timeout=60,
        )
        prepared.branch_deleted = True
        if prepared.branch is not None:
            self._late_audit(rec, prepared.branch, "branch_delete")
        return True, None

    def _delete_contained(self, rec: Record, plan: Plan, prepared: Prepared) -> bool:
        """Local mode: one ``update-ref --stdin`` transaction deletes the branch and verifies the
        base. A symbolic branch is kept. The audit names the base tip the transaction verified."""
        common, branch, tip = rec["common_dir"], str(plan.branch), str(plan.tip)
        assert plan.base is not None
        if worktrees.is_symbolic_branch(self.git, common, branch):
            self.warnings.append(
                f"the branch {_escape(branch)} {worktrees.SYMBOLIC_OR_UNREADABLE}; it was kept"
            )
            return False
        deleted, base = localbase.delete_branch(
            self.git,
            common,
            branch,
            tip,
            plan.base,
            lambda: localbase.read_base(self.git, rec, self.settings),
        )
        if not deleted:
            self.warnings.append(
                f"the branch {_escape(branch)} changed after it was checked, or the base moved "
                "away from it, and was kept"
            )
            return False
        if base.tip != plan.base.tip:  # the base advanced during the deletion: audit what held
            try:
                prepared.branch = self.journal.prepare_audit(
                    "branch_delete",
                    inputs={"branch": branch, "sha": tip, "base": base.ref, "base_sha": base.tip},
                    result="ok",
                    **self.audit_common,
                )
            except audit.JournalIOError as exc:
                self.warnings.append(
                    f"branch_delete: audit record not written: {_escape(exc.message)}"
                )
                prepared.branch = None
        return True

    def _late_audit(self, rec: Record, entry: Any, what: str) -> None:
        """Append an audit record after the deletion happened. A failure cannot undo the change,
        so it is a warning, and (for the ``remove`` record) the record's ``last_error`` stops
        claiming the removal is still in progress."""
        try:
            self.journal.commit_audit(entry)
        except audit.JournalIOError as exc:
            self.warnings.append(
                f"{what}: deleted; audit record not written: {_escape(exc.message)}"
            )
            if what == "remove":
                self._set_last_error(rec, "deleted; audit record not written")

    def _set_last_error(self, rec: Record, message: str) -> None:
        try:
            self.state.transition(rec["id"], ("active", "partial"), "partial", last_error=message)
        except WtctlError:
            pass  # best effort: the caller is already reporting a failure

    # -- audit --------------------------------------------------------------------------------

    def _prepare_audits(self, rec: Record, plan: Plan) -> Prepared:
        """Validate and encode the audit records before anything changes (a failure is exit 1)."""
        common: dict[str, Any] = {
            "actor": self.ctx.actor.value,
            "decision_ids": self.decision_ids,
            "target_id": rec["id"],
            "target_path": rec["path"],
        }
        self.audit_common = common
        inputs: dict[str, Any] = {
            "head": self.head,
            "merged_head": self.o.merged_head,
            "baseline_digest": baselinesvc.recorded_digest(rec),
            "overridden": list(self.overridden),
        }
        if self.local_mode:  # the base that containment was checked against (null when unset)
            seen = self.contain.base if self.contain is not None else None
            inputs["base"] = seen.ref if seen else None
            inputs["base_sha"] = seen.tip if seen else None
            if self.ignored_deletions is not None:
                inputs["ignored_deleted"] = self.ignored_deletions["count"]
        self.journal.check_writable()
        ok = self.journal.prepare_audit("remove", inputs=inputs, result="ok", **common)
        bad = self.journal.prepare_audit("remove", inputs=inputs, result="error", **common)
        branch = None
        if plan.delete and plan.branch is not None and plan.tip is not None:
            branch_inputs: dict[str, Any] = {"branch": plan.branch, "sha": plan.tip}
            if plan.base is not None:
                branch_inputs |= {"base": plan.base.ref, "base_sha": plan.base.tip}
            branch = self.journal.prepare_audit(
                "branch_delete", inputs=branch_inputs, result="ok", **common
            )
        return Prepared(ok, bad, branch)

    def _audit_failed(self, prepared: Prepared) -> str:
        """Append the ``error`` audit record; a failure to write it must not hide the partial
        error (its ``remaining`` is what the human needs), so it only adds a note."""
        try:
            self.journal.commit_audit(prepared.failed)
        except audit.JournalIOError as exc:
            self.warnings.append(f"the audit record could not be written: {exc.message}")
            return f" (the audit record could not be written: {_escape(exc.message)})"
        return ""

    # -- step 11 ------------------------------------------------------------------------------

    def _finish(self, rec: Record, branch_deleted: bool, kept: str | None) -> Result:
        self._check_lease()
        try:
            removed = self.state.transition(
                rec["id"], ("active", "partial"), "removed", last_error=None
            )
        except WtctlError:
            self._set_last_error(rec, "deleted; the record could not be marked removed")
            raise
        out = record_object(removed, self.state.bootstrap_summary(removed["id"]))
        payload = hooks.build_payload(
            "post-remove",
            object_type="worktree",
            object_id=removed["id"],
            repo=removed["repo"],
            labels=removed["labels"],
            record=out,
            branch_deleted=branch_deleted,
            branch_kept_reason=kept,
            overridden=list(self.overridden),
        )
        env = hooks.hook_env(
            self.config, os.environ, hook="post-remove", object_id=removed["id"],
            object_type="worktree", path=removed["path"], repo=removed["repo"],
        )  # fmt: skip
        specs = hooks.configured_hooks(
            self.config, "post-remove", self.o.hook_flags.get("post-remove", [])
        )
        post = hooks.run_post_hooks(
            "post-remove", specs, payload, env=env, decision_ids=self.decision_ids,
            on_tick=self.rlease.renew,
        )  # fmt: skip
        self.warnings += post.warnings
        self._log_hooks(post.runs)
        self._log(
            "remove",
            "warn" if post.warnings else "info",
            {
                "path": removed["path"],
                "branch_deleted": branch_deleted,
                "branch_kept_reason": kept,
                "overridden": list(self.overridden),
            },
            rec=removed,
        )
        data = {
            "record": out,
            "checks": self.ordered(),
            "overridden": list(self.overridden),
            "branch_deleted": branch_deleted,
            "branch_kept_reason": kept,
            "warnings": self.warnings,
        }
        if self.ignored_deletions is not None:
            data["ignored_deletions"] = self.ignored_deletions
        human = f"removed {removed['name']} ({_escape(removed['path'])})"
        return Result(data, human=human)

    # -- log ----------------------------------------------------------------------------------

    def _log(
        self, event: str, level: str, details: dict[str, Any], rec: Record | None = None
    ) -> None:
        r = rec or getattr(self, "rec", None)
        warn = self.journal.log_best_effort(
            event,
            actor=self.ctx.actor.value,
            level=level,
            id=r["id"] if r else self.rid,
            repo=r["repo"] if r else None,
            decision_ids=self.decision_ids,
            details=details,
        )
        if warn:
            self.warnings.append(warn)

    def _log_failure(self, exc: WtctlError, rec: Record | None = None) -> None:
        level = audit.level_for(
            exc.exit_code,
            escalated=exc.code == "escalated",
        )
        self._log(
            "refused" if exc.code == "refused" else "remove",
            level,
            {"code": exc.code, "reason": exc.fields.get("reason"), "message": exc.message},
            rec=rec,
        )


@dataclasses.dataclass
class Prepared:
    ok: audit.PreparedAudit
    failed: audit.PreparedAudit
    branch: audit.PreparedAudit | None
    branch_deleted: bool = False


def parse_options(ctx: Context) -> Options:
    a = ctx.args
    merged = status_cmd.merged_head_arg(a.merged_head)
    hook_flags = hooks.parse_hook_flags(a.hook)
    for name in hook_flags:
        if name not in REMOVE_HOOKS:
            raise UsageError(f"--hook {name}: remove fires only {', '.join(REMOVE_HOOKS)}")
    return Options(
        merged_head=merged,
        keep_branch=a.keep_branch,
        holder=a.holder,
        force=a.force,
        override_escalation=a.override_escalation,
        hook_flags=hook_flags,
    )
