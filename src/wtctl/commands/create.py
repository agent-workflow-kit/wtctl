"""``wtctl create``: a worktree (docs/interface.md, Create order).

``create --throwaway`` is ``wtctl.throwaway`` (Throwaway create order).
TODO(#5): log ``create``, ``fetch``, ``hook`` and ``refused`` events (create is logged, not
audited).
"""

from __future__ import annotations

import contextlib
import dataclasses
import os
import sqlite3
import stat
from collections.abc import Callable, Mapping
from typing import Any

from .. import (
    baselinesvc,
    bootdetect,
    bootstrapper,
    fsafe,
    gateway,
    here,
    hooks,
    naming,
    repobaseline,
    setup_view,
    setupcreate,
    setupenv,
    setupload,
    setupscripts,
    setupvalues,
    unwind,
    worktrees,
)
from .. import labels as labelmod
from .. import sparse as sparsemod
from ..config import BootstrapStep
from ..context import Context, Result
from ..errors import UsageError, WtctlError, bootstrap_failed_details
from ..gitsetup import open_git, with_filters
from ..hardgit import Git, PorcelainError, parse_status_v2
from ..locate import Resolver, describe_mount, identity_str
from ..mirror import Mirror, Tips
from ..packs import clone_has_commit, transfer_base
from ..state import (
    Conflict,
    Lease,
    Record,
    ReservationRequest,
    State,
    check_holder,
    clone_lease,
    record_lease,
    state_path,
)
from ..worktrees import SHA, AddSpec

NAME_RE = naming.NAME_RE
CREATE_HOOKS = ("pre-create", "post-create")  # the hooks that can fire on create
EMPTY_BOOTSTRAP = {"state": "none", "steps": [], "created_paths_count": 0}

# Fields of the record object, in the order docs/interface.md lists them.
# TODO(#7): replace with wtctl.record_view.record_object once list/show land.
FIELDS = (
    "id object_type owned state repo clone_path common_dir common_id admin_dir dir_id base_dir "
    "root_id path name branch created_branch base base_sha head_at_create ref source depth "
    "fetch_url remote labels holders sparse baseline_digest bootstrap created updated "
    "missing_since removed_at last_error"
).split()


def record_object(record: Record, bootstrap: dict[str, Any] | None = None) -> dict[str, Any]:
    """The record object. ``bootstrap`` is ``State.bootstrap_summary``; without it (a record that
    is not stored) the bootstrap is the empty one."""
    full = dict(record)
    full["bootstrap"] = bootstrap or {
        "state": record.get("bootstrap_state", "none"),
        "steps": [],
        "created_paths_count": 0,
    }
    return {k: full.get(k) for k in FIELDS}


# -- usage ------------------------------------------------------------------------------------


@dataclasses.dataclass
class Options:
    repo: str
    branch: str | None
    detach: bool
    base: str | None
    ref: str | None
    name: str | None
    holder: str | None
    labels: list[str]
    hook_flags: dict[str, list[str]]
    no_bootstrap: bool
    copy_env: bool
    override_escalation: bool
    sparse: list[str]  # normalized cone directories; empty: a full checkout
    from_head: bool = False  # start at the clone's HEAD (--from-head)
    standing_in: here.Found | None = None  # --here: the clone the caller stands in


def _no_option_like(value: str, what: str) -> None:
    if value.startswith("-"):
        raise UsageError(f"{what} {value!r} starts with '-'")


def parse_options(ctx: Context) -> Options:
    """Stage 1 of the check order that needs no git (exit 2)."""
    a = ctx.args
    if a.here:
        if a.repo is not None:
            raise UsageError("--here and --repo are mutually exclusive")
    elif a.repo is None:
        raise UsageError("create needs --repo <repo-id> or --here")
    if a.source is not None or a.depth is not None:
        raise UsageError("--source and --depth are only for --throwaway")
    if a.fetch_ref is not None or a.from_url is not None:
        raise UsageError("--fetch-ref and --from-url are only for --throwaway")
    if a.name is not None and not NAME_RE.fullmatch(a.name):
        raise UsageError(f"invalid name {a.name!r}: expected ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$")
    if a.holder is not None:
        check_holder(a.holder)
    if a.from_head and a.ref is not None:
        raise UsageError("--from-head cannot be combined with --ref")
    if a.ref is not None and not SHA.fullmatch(a.ref):
        raise UsageError("--ref must be a full 40-digit lowercase hex commit id")
    if a.base is not None:
        _no_option_like(a.base, "--base")
        if a.base.startswith("refs/"):
            raise UsageError("--base is a branch name, not a ref: drop the refs/ prefix")
    if a.branch is not None:
        _no_option_like(a.branch, "--branch")
    labelmod.merge_labels((), a.label)
    sparse_dirs = sparsemod.normalize(a.sparse) if a.sparse else []
    hook_flags = hooks.parse_hook_flags(a.hook)
    for name in hook_flags:
        if name not in CREATE_HOOKS:
            raise UsageError(f"--hook {name}: create fires only {', '.join(CREATE_HOOKS)}")
    return Options(
        repo=a.repo or "",  # --here: the id is derived in run()
        branch=a.branch,
        detach=a.detach,
        base=a.base,
        ref=a.ref,
        name=a.name,
        holder=a.holder,
        labels=list(a.label),
        hook_flags=hook_flags,
        no_bootstrap=a.no_bootstrap,
        copy_env=a.copy_env,
        override_escalation=a.override_escalation,
        sparse=sparse_dirs,
        from_head=a.from_head,
    )


# -- the plan ---------------------------------------------------------------------------------


@dataclasses.dataclass
class Plan:
    action: str  # existing | track | new | detached
    branch: str | None
    start: str | None  # the commit the worktree starts at (the branch tip for `existing`)
    base: str | None
    base_sha: str | None
    created_branch: bool


class Reused(Exception):
    """The retry rule applied: ``record`` is returned unchanged."""

    def __init__(self, record: Record) -> None:
        super().__init__(record["id"])
        self.record = record


class _WaitForCreator(Exception):
    """A live creator holds the lease of a ``creating`` record this holder's retry collides with:
    unwind (releasing the per-clone lease), wait for the record's lease, then plan again."""

    def __init__(self, record_id: str) -> None:
        super().__init__(record_id)
        self.record_id = record_id


def _within(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


class Creator:
    def __init__(self, ctx: Context, opts: Options) -> None:
        self.ctx = ctx
        self.o = opts
        self.config = ctx.config
        self.state: State = ctx.state
        self.dry = ctx.dry_run
        self.warnings: list[str] = []
        self.settings = self.config.repo(opts.repo)
        self.port_probe: Callable[[int], bool] = setupvalues.port_free  # tests substitute it
        self._created: list[str] = []
        self._written: dict[str, worktrees.UpstreamKey] = {}
        self._waited: set[str] = set()  # creating records whose creator was already waited for

    # -- entry ---------------------------------------------------------------------------

    def run(self) -> Result:
        o = self.o
        self.git: Git = open_git(self.config, self.ctx.gateway)  # git_too_old (exit 12)
        for value, what in ((o.branch, "--branch"), (o.base, "--base")):
            if value is not None:
                worktrees.check_ref_name(self.git, value, what=what)
        resolver = Resolver(self.config, self.state, self.git)
        # --here never clones: the clone is the one the caller stands in
        no_clone = self.dry or o.standing_in is not None
        res = resolver.locate(o.repo, auto_clone=False if no_clone else None)
        if o.standing_in is not None and not here.same_clone(o.standing_in, res.clone_path):
            raise WtctlError(
                "remote_mismatch",
                f"--here: {o.repo} resolves to the clone {res.clone_path}, not to the clone the "
                "current directory belongs to; create never substitutes another clone",
            )
        res.require_sha1()
        res.require_anchor()
        self.res = res
        self.warnings += res.warnings
        self.wgit = self._git_with_filters()
        while True:
            try:
                with self.state.lease(
                    clone_lease(res.clone_path), wait=self.config.lease_wait_s
                ) as lease:
                    return self._locked(resolver, lease)
            except Reused as r:
                return self._result_reused(r.record)
            except _WaitForCreator as w:
                self._wait_for_creator(w.record_id)  # without the per-clone lease; then replan

    def _wait_for_creator(self, record_id: str) -> None:
        """Wait for a creator's record lease to be released. A timeout is not an error here: the
        record is looked at again and, if it is not ``active``, the documented refusal follows."""
        self._waited.add(record_id)
        try:
            with self.state.lease(record_lease(record_id), wait=self.config.lease_wait_s):
                pass
        except WtctlError as exc:
            if exc.code != "busy":
                raise

    def _git_with_filters(self) -> Git:
        return with_filters(
            self.git, self.settings.allow_filters, self.ctx.gateway, self.warnings.append
        )

    # -- under the per-clone lease (steps 5 to 13) -------------------------------------------

    def _locked(self, resolver: Resolver, lease: Lease) -> Result:
        res, o = self.res, self.o
        # 6. the recorded URL, verified again under the lease
        again, _ = resolver.find(o.repo)
        if again is None or (again.common_dir, again.fetch_url) != (res.common_dir, res.fetch_url):
            raise WtctlError(
                "remote_mismatch", f"the clone of {o.repo} changed while create was starting"
            )
        again.require_anchor()
        self._from_head()  # before the id is taken: a usage error burns none
        o = self.o
        # 4. the record id (a vetoed create burns it)
        self.rid = self.state.preview_id() if self.dry else self.state.allocate_id()
        # a repo with no remote has no mirror and no network git (Local mode > No remote)
        mirror = (
            None
            if self.settings.remote is None
            else Mirror(
                git=self.git,
                cfg=self.config,
                state=self.state,
                gateway=self.ctx.gateway,
                repo=o.repo,
                clone_path=res.clone_path,
                common_dir=res.common_dir,
                fetch_url=str(res.fetch_url),
                environ=os.environ,
                warn=self.warnings.append,
            )
        )
        self.mirror: Mirror | None = mirror
        heads = worktrees.local_heads(self.git, res.common_dir)
        live = self.state.live_records_for_repo(o.repo)
        self.name, self.branch, self.path = self._resolve_names(heads, live)
        # 8. refresh the mirror unless the branch exists locally and no base is needed
        tips: Tips | None = None
        needs_base = o.base is not None or o.ref is not None
        if mirror is not None and not (
            o.branch is not None and f"refs/heads/{o.branch}" in heads and not needs_base
        ):
            tips = mirror.refresh(lease).tips
            if self.settings.local_mode:  # the base is read after the refresh, not before it
                heads = worktrees.local_heads(self.git, res.common_dir)
        # 9. classify the branch
        plan = self._classify(heads, tips, live)
        # 10. the path
        self._check_path(live)
        root = self._prepare_root(write=False)
        self._driver_config_check(plan, early=True)
        record_fields = self._record_fields(plan, root)
        if self.dry:
            self._load_setup(plan, lease)
            return self._result_dry(record_fields, plan)
        # 11. pre-create hooks: nothing outside the mirror has been written yet
        decision_ids = self._pre_create(plan)
        # after step 11: the declaration of an opted-in repo (Create with setup)
        self._load_setup(plan, lease)
        self._prepare_root(write=True)
        # 12. the record and its lease, in one transaction
        try:
            record, rlease = self.state.insert_record_leased(
                record_fields,
                labels=o.labels,
                holders=[o.holder] if o.holder else [],
                guard=self._check_record_overlap,
                reserve=self._reservation(),
            )
        except Conflict as exc:  # another actor took the name or path since step 7 and 10
            raise WtctlError(
                "refused", f"{self.path} was taken meanwhile ({exc.column})", reason="path_exists"
            ) from None
        try:
            self._save_script_copies(record, plan)  # with the reservation (step 12)
            self._pre_create_script(record, plan, rlease, lease)  # step 12a
            self._add(plan, record, lease, rlease)
        except BaseException as exc:
            self._abort_state(record["id"], exc, rlease)
            rlease.release()
            raise
        lease.release()
        with rlease:
            try:
                return self._finish(record, plan, decision_ids, rlease)
            except BaseException as exc:
                self._abort_state(record["id"], exc, rlease)
                raise

    # -- the main checkout's HEAD (--from-head) ------------------------------------------------

    def _from_head(self) -> None:
        """``--from-head``: ``--ref`` becomes the commit the clone's ``HEAD`` points at and, unless
        ``--base`` was given, ``--base`` the local branch it has checked out. Reads only. A dirty
        working tree is a warning (also with ``--here`` and ``--ref``): the worktree is built from
        a commit, so uncommitted work is not in it."""
        o = self.o
        if not (o.from_head or (o.standing_in is not None and o.ref is not None)):
            return
        if o.from_head:
            sha, branch = self._read_head()
            base = o.base
            if base is None:
                if branch is None:
                    raise UsageError(
                        "--from-head: HEAD of the main checkout is detached (or not on a local "
                        "branch); pass --base <branch> or check out a branch"
                    )
                base = branch
                worktrees.check_ref_name(self.git, base, what="the checked-out branch")
            self.o = dataclasses.replace(o, ref=sha, base=base)
        self._warn_if_dirty()

    def _read_head(self) -> tuple[str, str | None]:
        """``(commit, branch)`` of the clone's ``HEAD``; the branch is None when detached or when
        ``HEAD`` is a symref outside ``refs/heads/``."""
        common = self.res.common_dir
        sym = self.git.run(
            ["symbolic-ref", "-q", "HEAD"], git_dir=common, cwd=self.res.clone_path, timeout=60
        )
        branch: str | None = None
        if sym.timed_out or sym.returncode not in (0, 1):
            raise worktrees.create_failed("cannot read HEAD of the main checkout")
        if sym.returncode == 0:
            ref = sym.stdout.decode("utf-8", "surrogateescape").strip()
            if ref.startswith("refs/heads/"):
                branch = ref.removeprefix("refs/heads/")
            # else: a symref outside refs/heads (a remote-tracking ref, a tag) counts as detached
        r = self.git.run(
            ["rev-parse", "--verify", "-q", "HEAD^{commit}"],
            git_dir=common,
            cwd=self.res.clone_path,
            timeout=60,
        )
        sha = r.stdout.decode("ascii", "replace").strip()
        if r.timed_out or r.returncode != 0 or not SHA.fullmatch(sha):
            if branch is not None and not r.timed_out:
                raise WtctlError(
                    "ref_not_found",
                    f"--from-head: the branch {branch!r} checked out in the main checkout has "
                    "no commits yet",
                )
            raise worktrees.create_failed("cannot read the commit of HEAD of the main checkout")
        return sha, branch

    def _warn_if_dirty(self) -> None:
        """One warning when the clone's working tree has uncommitted changes or untracked files
        that are not ignored. One read-only ``git status`` (no optional index write); a failure is
        a warning too, never an error."""
        clone = self.res.clone_path
        if not os.path.isdir(os.path.join(clone, ".git")) and not os.path.isfile(
            os.path.join(clone, ".git")
        ):
            return  # a bare clone has no working tree
        r = self.git.run(
            ["status", "--porcelain=v2", "-z", "--untracked-files=normal", "--ignored=no"],
            git_dir=self.res.common_dir,
            work_tree=clone,
            cwd=clone,
            honor_filters=True,
            optional_locks=False,
            timeout=60,
        )
        could_not = (
            "could not check the main checkout for uncommitted changes; the new worktree "
            "does not contain any"
        )
        dirty: bool | None = None
        if not (r.timed_out or r.returncode != 0):
            try:
                dirty = bool(parse_status_v2(r.stdout))
            except PorcelainError:
                dirty = None
        if dirty is None:
            warning = could_not
        elif dirty:
            warning = (
                f"the main checkout {clone} has uncommitted changes (or untracked files): the "
                "new worktree is built from a commit and does not contain them; nothing was "
                "copied"
            )
        else:
            return
        if warning not in self.warnings:  # a replan after waiting for a creator runs this again
            self.warnings.append(warning)

    # -- names (step 7) ----------------------------------------------------------------------

    def _by_name(self, live: list[Record], name: str) -> Record | None:
        folded = name.casefold()
        for r in live:
            if r["name"] is not None and r["name"].casefold() == folded:
                return r
        return None

    @staticmethod
    def _case_variant(heads: dict[str, str], ref: str) -> str | None:
        """The tip of a local branch whose name differs from ``ref`` only by case (a collision on
        a case-insensitive file system, and confusing on any)."""
        folded = ref.casefold()
        for name, sha in heads.items():
            if name != ref and name.casefold() == folded:
                return sha
        return None

    def _by_path(self, live: list[Record], path: str) -> Record | None:
        for r in live:
            if r["path"] == path:
                return r
        return None

    def _maybe_reuse(self, rec: Record | None) -> None:
        """The retry rule: an active record that lists this holder is returned unchanged."""
        if rec is None or not self.o.holder or self.o.holder not in rec["holders"]:
            return
        if rec["state"] == "creating" and not self.dry and rec["id"] not in self._waited:
            # a live creator holds the record's lease for the whole `creating` window (the
            # baseline step makes it long enough for a concurrent retry): leave, without the
            # per-clone lease, wait for it, and plan again. Not in a dry run (it takes no lease).
            raise _WaitForCreator(rec["id"])
        if rec["state"] == "active":
            reservation = self.state.reservation(rec["id"])
            if reservation is not None and (
                reservation["setup_state"] != "ok" or reservation["teardown"] != "none"
            ):
                # setup failed, was interrupted or never finished, or a teardown has run: never
                # `reused`; the caller's refusal names the record (Create with setup, Retry)
                return
            raise Reused(self.state.get_record(rec["id"]) or rec)

    def _worktree_base_dir(self) -> str:
        return os.path.realpath(self.settings.worktree_root)

    def _render_path(self, name: str) -> str:
        host = self.res.repo.partition("/")[0]
        project = self.res.repo.partition("/")[2]
        try:
            return naming.render_path(
                self.settings.worktree_path,
                root=self._worktree_base_dir(),
                host=host,
                path=project,
                name=name,
                record_id=self.rid,
            )
        except naming.PathNewlineError as exc:
            raise WtctlError("create_failed", f"worktree_path cannot be used: {exc}") from None
        except ValueError as exc:
            raise UsageError(f"worktree_path cannot be used: {exc}") from None

    def _render_branch(self, name: str) -> str:
        date = self.ctx.gateway.clock.now().astimezone().strftime("%Y%m%d")
        branch = naming.render_branch(
            self.config.branch_prefix,
            self.settings.branch_template,
            name=name,
            record_id=self.rid,
            date=date,
        )
        worktrees.check_ref_name(self.git, branch, what="the rendered branch")
        return branch

    def _resolve_names(
        self, heads: dict[str, str], live: list[Record]
    ) -> tuple[str, str | None, str]:
        o = self.o
        explicit = o.name is not None
        if explicit:
            bases = [o.name]
        else:
            seed = naming.name_from_branch(o.branch) if o.branch is not None else ""
            bases = naming.candidates(seed or naming.name_from_id(self.rid))
        template_built = o.branch is None and not o.detach
        for name in bases:
            assert name is not None
            holder = self._by_name(live, name)
            if holder is not None:
                if explicit:
                    self._maybe_reuse(holder)
                    raise WtctlError(
                        "refused",
                        f"a worktree named {name!r} already exists for {o.repo}",
                        reason="path_exists",
                        holder_id=holder["id"],
                    )
                continue
            path = self._render_path(name)
            if not explicit and os.path.lexists(path):
                self.warnings.append(f"{path} already exists; the name {name!r} was skipped")
                continue
            if template_built:
                branch = self._render_branch(name)
                ref = f"refs/heads/{branch}"
                tip = heads.get(ref) or self._case_variant(heads, ref)
                if tip is not None:
                    if explicit:
                        raise WtctlError(
                            "refused",
                            f"branch {branch} already exists",
                            reason="branch_exists",
                            details={"tip": tip},
                        )
                    continue
                if not explicit and self._symbolic_name(branch):
                    continue
                return name, branch, path
            return name, o.branch, path
        raise WtctlError(
            "create_failed", f"no free name for {o.repo} among {naming.MAX_SUFFIX} candidates"
        )

    def _symbolic_name(self, branch: str) -> bool:
        """Whether a template-built branch is taken by a ref ``for-each-ref`` does not list (a
        dangling or looping symbolic ref). A timeout ends the command: trying the next of up to
        ``MAX_SUFFIX`` names would wait that long again for each."""
        r = worktrees.probe_symbolic_branch(self.git, self.res.common_dir, branch)
        if r.timed_out:
            raise worktrees.create_failed(
                f"cannot use the branch {branch}: refs/heads/{branch} "
                f"{worktrees.SYMBOLIC_OR_UNREADABLE}"
            )
        return r.returncode != 1

    # -- classification (step 9) -------------------------------------------------------------

    def _default_base(self) -> str:
        o = self.o
        name = o.base or self.settings.base
        if name is None:
            row = self.state.get_clone(o.repo) or {}
            name = row.get("default_branch")
        if not name:
            raise WtctlError(
                "ref_not_found",
                f"{o.repo} has no known default branch: pass --base or set repos.<id>.base",
            )
        return str(name)

    def _resolve_base(self, heads: dict[str, str], tips: Tips | None) -> tuple[str, str]:
        name = self._default_base()
        ref = f"refs/heads/{name}"
        if self.settings.local_mode:
            return ref, self._local_base(heads, name, ref)
        if tips is not None and ref in tips.refs:
            return ref, tips.refs[ref]
        if ref in heads:
            return ref, heads[ref]
        raise WtctlError("ref_not_found", f"base branch {name!r} was not found for {self.o.repo}")

    def _local_base(self, heads: dict[str, str], name: str, ref: str) -> str:
        """The base in local mode (Create in local mode): the tip of the clone's local branch of
        exactly that name, never the mirror's and never ``refs/remotes/``. A symbolic ref is no
        base: git would read another branch through it."""
        sha = heads.get(ref)
        if sha is None:
            cause = "is missing"
        else:
            probe = worktrees.probe_symbolic_branch(self.git, self.res.common_dir, name)
            if probe.timed_out:  # unknown, not "not found": never swallowed into a null base
                raise worktrees.create_failed(
                    f"cannot read whether {ref} is a symbolic ref: the probe timed out"
                )
            if probe.returncode != 1:  # git's plain "not a symbolic ref" is 1
                cause = "is a symbolic ref"
            elif not clone_has_commit(self.git, self.res.common_dir, sha):
                cause = "does not name a commit"
            else:
                return sha
        raise WtctlError(
            "ref_not_found",
            f"{self.o.repo} is in local mode and its local branch {name!r} {cause}: "
            f"create or update the local branch {name!r}",
        )

    def _record_base(
        self, heads: dict[str, str], tips: Tips | None
    ) -> tuple[str | None, str | None]:
        """``(base, base_sha)`` for a new or detached worktree. With ``--ref`` and no ``--base``
        no base is needed; local mode still records the one that resolves, for removal."""
        if self.o.ref is None or self.o.base is not None:
            return self._resolve_base(heads, tips)
        if self.settings.local_mode:
            try:
                return self._resolve_base(heads, tips)
            except WtctlError as exc:
                if exc.code != "ref_not_found":
                    raise
        return None, None

    def _check_ref_commit(self, sha: str, tips: Tips | None) -> None:
        """A ``--ref`` must be a commit in the clone or in the mirror."""
        if clone_has_commit(self.git, self.res.common_dir, sha):
            return
        if (
            tips is not None
            and self.mirror is not None
            and clone_has_commit(self.git, self.mirror.path, sha)
        ):
            return
        if self.mirror is None:
            raise WtctlError("ref_not_found", f"commit {sha} is not in the clone")
        raise WtctlError("ref_not_found", f"commit {sha} is neither in the clone nor in the mirror")

    def _classify(self, heads: dict[str, str], tips: Tips | None, live: list[Record]) -> Plan:
        o = self.o
        branch = self.branch
        if o.ref is not None:
            self._check_ref_commit(o.ref, tips)
        if branch is None:  # --detach
            base, base_sha = self._record_base(heads, tips)
            return Plan("detached", None, o.ref or base_sha, base, base_sha, False)
        self._check_in_use(branch, live)
        # after the in-use check, so an idempotent retry still gets its record back
        if worktrees.is_symbolic_branch(self.git, self.res.common_dir, branch):
            raise worktrees.create_failed(
                f"cannot use the branch {branch}: refs/heads/{branch} "
                f"{worktrees.SYMBOLIC_OR_UNREADABLE}"
            )
        local = heads.get(f"refs/heads/{branch}")
        remote = None if tips is None else tips.refs.get(f"refs/heads/{branch}")
        if local is not None or (o.branch is not None and remote is not None):
            tip = local if local is not None else remote
            assert tip is not None
            if o.base is not None or (o.ref is not None and o.ref != tip):
                raise WtctlError(
                    "refused",
                    f"branch {branch} already exists; it cannot be combined with --base or "
                    "another --ref",
                    reason="branch_exists",
                    details={"tip": tip},
                )
            if local is not None:
                return Plan("existing", branch, tip, None, None, False)
            return Plan("track", branch, tip, None, None, True)
        variant = self._case_variant(heads, f"refs/heads/{branch}")
        if variant is not None:
            raise WtctlError(
                "refused",
                f"branch {branch} already exists under a name that differs only by case",
                reason="branch_exists",
                details={"tip": variant},
            )
        base, base_sha = self._record_base(heads, tips)
        start = o.ref or base_sha
        return Plan("new", branch, start, base, base_sha, True)

    def _check_in_use(self, branch: str, live: list[Record]) -> None:
        ref = f"refs/heads/{branch}"
        for entry in worktrees.worktree_entries(self.git, self.res.common_dir):
            if entry.branch == ref:
                holder = self._by_path(live, os.path.realpath(entry.path)) or self._by_path(
                    live, entry.path
                )
                self._maybe_reuse(holder)
                raise WtctlError(
                    "refused",
                    f"branch {branch} is checked out in {entry.path}",
                    reason="branch_in_use",
                    holder_path=entry.path,
                    holder_id=None if holder is None else holder["id"],
                )
        for r in live:
            if r["state"] == "creating" and r["branch"] == branch:
                raise WtctlError(
                    "refused",
                    f"branch {branch} is planned by the record {r['id']}",
                    reason="branch_in_use",
                    holder_path=r["path"],
                    holder_id=r["id"],
                )

    # -- the path (step 10) ------------------------------------------------------------------

    def _known_dirs(self) -> list[str]:
        """Every directory a new worktree must not lie in or around: the clones, and the worktrees
        of every repo (live records of all repos, and the worktree list of each known clone)."""
        dirs = [self.res.clone_path]
        dirs += [c.clone for c in map(self.config.repo, self.config.repos) if c.clone]
        try:
            rows = self._clone_rows()
        except sqlite3.Error as exc:
            raise WtctlError("internal", f"cannot read the known clones: {exc}") from exc
        own = os.path.realpath(self.res.common_dir)
        for row in rows:
            dirs.append(row["path"])
            common = row.get("common_dir")
            if common and os.path.realpath(common) != own and os.path.isdir(common):
                dirs += self._other_clone_worktrees(row["path"], common)
        dirs += [e.path for e in worktrees.worktree_entries(self.git, self.res.common_dir)]
        dirs += [r["path"] for r in self.state.records()]
        return [os.path.realpath(d) for d in dirs if d]

    @staticmethod
    def _other_clone_worktrees(clone: str, common: str) -> list[str]:
        """The worktree paths of a clone other than the target's, from its admin entries alone (no
        git call runs against it); fails closed, naming the clone, when they cannot be read."""
        try:
            gitdirs = worktrees.admin_gitdirs(common)
        except OSError as exc:
            raise WtctlError(
                "internal", f"cannot read the worktrees of the known clone {clone}: {exc.strerror}"
            ) from exc
        return [g.removesuffix("/.git") for g in gitdirs]

    def _clone_rows(self) -> list[dict[str, Any]]:
        rows = self.state._conn.execute("SELECT path, common_dir FROM clones").fetchall()  # noqa: SLF001
        return [dict(r) for r in rows]

    def _check_path(self, live: list[Record]) -> None:
        path = self.path
        holder = self._by_path(live, path)
        if holder is not None:
            self._maybe_reuse(holder)
            raise WtctlError(
                "refused",
                f"{path} is the path of the record {holder['id']}",
                reason="path_exists",
                holder_id=holder["id"],
            )
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            pass
        except (NotADirectoryError, OSError) as exc:
            if isinstance(exc, PermissionError):
                raise WtctlError(
                    "create_failed", f"cannot examine {path}: {exc.strerror}"
                ) from None
            raise WtctlError("refused", f"{path} cannot be used", reason="path_exists") from None
        else:
            try:
                occupied = not stat.S_ISDIR(st.st_mode) or bool(os.listdir(path))
            except OSError as exc:
                raise WtctlError(
                    "create_failed", f"cannot examine {path}: {exc.strerror}"
                ) from None
            if occupied:
                raise WtctlError("refused", f"{path} already exists", reason="path_exists")
            if self._is_mount_point(path, st):
                raise WtctlError(
                    "refused",
                    f"{path} is a mount point; a worktree root must not be one (unmount it or "
                    "choose another path)",
                    reason="path_exists",
                )
        for known in self._known_dirs():
            self._check_nesting(path, known)
        private = [str(state_path().parent), self.config.effective_throwaway_root]
        for d in private:
            if _within(path, os.path.realpath(d)):
                raise UsageError(f"{path} lies inside {d}")

    @staticmethod
    def _is_mount_point(path: str, st: os.stat_result) -> bool:
        """Whether the existing empty directory ``path`` is a mount point: listed in the mount
        table, or on another device than its parent. Such a root would be the walk anchor with a
        ``dir_id`` no walk may open, so a ``partial`` record could never be finished."""
        try:
            table = fsafe.DEFAULT_FS.mount_table()
        except gateway.MountTableUnavailable:
            table = None
        if table and any(m.mount_point == path for m in table):
            return True
        try:
            return os.lstat(os.path.dirname(path)).st_dev != st.st_dev
        except OSError:
            return False

    @staticmethod
    def _check_nesting(path: str, known: str) -> None:
        """The one nesting rule of step 10: ``path`` may not lie inside or around ``known``
        (equal included). Create has no main/linked exemption (that is adopt's)."""
        if _within(path, known):
            raise UsageError(f"{path} lies inside the existing worktree {known}")
        if _within(known, path):
            raise UsageError(f"{path} contains the existing worktree {known}")

    def _check_record_overlap(self, rows: list[Record]) -> None:
        """Step 10's nesting rule against the live records of every repo and throwaways, run
        inside the record-insert transaction so a racing create or adopt in another clone (which
        the per-clone lease does not serialize) cannot slip in between check and insert. An equal
        path is left to the insert's unique constraint (``path_exists``)."""
        for r in rows:
            known = os.path.realpath(r["path"])
            if known != self.path:
                self._check_nesting(self.path, known)

    def _prepare_root(self, *, write: bool) -> str:
        """The worktree root as an anchor (create order step 10); returns its realpath.

        Without ``write`` (step 10, and every dry run) an existing root is only checked against its
        recorded identity. With it, right after ``pre-create`` (which must see nothing written
        outside the mirror), a missing root is created, recorded on first use and the directories
        down to the worktree are made through the anchor fd.
        """
        root = self._worktree_base_dir()
        if not write and not os.path.isdir(root):
            return root
        if write:
            try:
                os.makedirs(root, mode=0o755, exist_ok=True)
            except OSError as exc:
                raise WtctlError("create_failed", f"cannot create {root}: {exc.strerror}") from None
        recorded = self.state.anchor_identity(root)
        expected = None
        if recorded is not None:
            dev, _, ino = recorded.partition(":")
            expected = fsafe.Identity(int(dev), int(ino))
        try:
            anchor = fsafe.open_anchor(root, expected=expected)
        except fsafe.FsafeError as exc:
            raise self._root_error(root, recorded, exc) from None
        with anchor:
            current = f"{anchor.identity.dev}:{anchor.identity.ino}"
            if recorded is None and write:
                recorded = self.state.record_anchor(root, current)
            if recorded is not None and recorded != current:
                raise self._root_error(root, recorded, None)
            if write:
                self._make_parents(anchor, root)
        return root

    def _root_error(
        self,
        root: str,
        recorded: str | None,
        exc: fsafe.FsafeError | None,
        *,
        message: str | None = None,
        changed: bool = True,
    ) -> WtctlError:
        if exc is not None and exc.kind not in ("identity", "mount_point"):
            return WtctlError(
                "create_failed", f"cannot open the worktree root {root}: {exc.message}"
            )
        current = "0:0"
        info = {"fs_type": "unknown", "mount_source": "", "mount_point": "/"}
        with contextlib.suppress(OSError):
            st = os.stat(root)
            current = identity_str(st)
            info = describe_mount(root, st)
        entry = {
            "anchor": "worktree_root",
            "path": fsafe.escape_for_details(root),
            "recorded": recorded or current,
            "current": current,
            "changed": changed,
            **info,
        }
        if recorded is None:
            entry["recorded"] = "0:0" if current != "0:0" else "0:1"
        return WtctlError(
            "create_failed",
            message or f"the worktree root {root} is not the directory wtctl recorded for it",
            details={"cause": "anchor_changed", "anchors": [entry]},
        )

    def _make_parents(self, anchor: fsafe.Anchor, root: str) -> None:
        """Create the directories between the root and the worktree through the anchor fd
        (no-follow), so a planted symlink below the root is never walked."""
        rel = os.path.relpath(os.path.dirname(self.path), root)
        parts = [] if rel == "." else rel.split(os.sep)
        fd = os.dup(anchor.fd)
        try:
            for part in parts:
                try:
                    nfd, _ = fsafe.ensure_dir(anchor, fd, part)
                except fsafe.FsafeError as exc:
                    raise WtctlError(
                        "create_failed", f"cannot create {part!r} below {root}: {exc.message}"
                    ) from None
                os.close(fd)
                fd = nfd
        finally:
            os.close(fd)

    def _driver_config_check(self, plan: Plan, *, early: bool) -> None:
        if not self.wgit.filters.drivers:
            return
        start = None if early else plan.start
        keys = worktrees.unsafe_driver_keys(self.wgit, self.res.common_dir, start)
        if keys:
            raise WtctlError(
                "unsafe_repo_config",
                "the clone's config would make an honored filter driver contact or run "
                "something the repository chose; drop the driver from create.allow_filters",
                details={"keys": keys},
            )

    # -- hooks (step 11) ---------------------------------------------------------------------

    def _pre_create(self, plan: Plan) -> list[str]:
        o = self.o
        specs = hooks.configured_hooks(
            self.config, "pre-create", o.hook_flags.get("pre-create", [])
        )
        payload = hooks.build_payload(
            "pre-create",
            object_type="worktree",
            object_id=self.rid,
            repo=o.repo,
            labels=labelmod.render(labelmod.merge_labels((), o.labels)),
            clone_path=self.res.clone_path,
            path=self.path,
            branch=plan.branch,
            branch_action=plan.action,
            base=plan.base,
            ref=o.ref,
            source=None,
            actor=self.ctx.actor.value,
            decision_ids=list(self.ctx.decision_ids),
        )
        env = hooks.hook_env(
            self.config,
            os.environ,
            hook="pre-create",
            object_id=self.rid,
            object_type="worktree",
            path=self.path,
            repo=o.repo,
        )
        # TODO(#5): log the hook runs (also those carried by a veto: err.hook_runs).
        out = hooks.run_pre_hooks(
            "pre-create",
            specs,
            payload,
            env=env,
            actor=self.ctx.actor,
            override_escalation=o.override_escalation,
            decision_ids=self.ctx.decision_ids,
        )
        self.warnings += out.warnings
        return list(out.decision_ids)

    # -- the setup declaration (after step 11) -----------------------------------------------

    def _load_setup(self, plan: Plan, lease: Lease) -> None:
        """Load and check the declaration of an opted-in repo from the commit the worktree is
        created from. A repo that is not opted in is not looked at: no git command runs and its
        ``.worktree`` is never read. A failure is ``create_failed`` (``details.cause``
        ``setup_declaration`` or ``env_file``) before any record, reservation or directory.
        A base commit the clone lacks is transferred first (not under ``--dry-run``, which
        warns that the declaration was not checked)."""
        self.setup: setupload.LoadedSetup | None = None
        self.main_env: setupenv.MainEnv | None = None
        self.scripts: setupcreate.CreateScripts | None = None
        settings = self.settings
        if not settings.setup_opted_in or plan.start is None:
            return
        common = self.res.common_dir
        if not clone_has_commit(self.git, common, plan.start):
            if self.dry:
                self.warnings.append(
                    "the setup declaration was not checked: the commit is not in the clone yet"
                )
                return
            self._transfer(lease, plan.start)
        try:
            self.setup = setupload.load_setup(
                self.git,
                common,
                plan.start,
                settings,
                token_envs=self.config.token_envs,
                lease_wait_s=self.config.declared_lease_wait_s,
            )
        except setupload.SetupError as exc:
            raise setupload.create_failed(exc) from None
        if self.setup is None:  # an opted-in repo whose commit has no declaration
            return
        try:
            self.main_env = setupenv.read_declared(self.res.clone_path, self.setup.declaration)
        except setupload.SetupError as exc:
            raise setupload.create_failed(exc) from None
        for file, variable in setupenv.embedded(self.setup.declaration, self.main_env):
            self.warnings.append(setupenv.embedded_message(file, variable))
        # the env files are written in step 13a (_write_setup_env), the scripts run in steps 12a
        # and 14 (self.scripts)
        self.scripts = setupcreate.CreateScripts(
            config=self.config,
            settings=settings,
            state=self.state,
            setup=self.setup,
            main_env=self.main_env,
            repo=self.o.repo,
            clone_path=self.res.clone_path,
            path=self.path,
            warn=self.warnings.append,
            on_result=setupscripts.log_script_result(
                self.ctx, self.rid, self.o.repo, self.warnings.append
            ),
        )

    # -- the record (step 12) ----------------------------------------------------------------

    def _reservation(self) -> ReservationRequest | None:
        """The values of an opted-in create, drawn inside the transaction that inserts the record
        (step 12): never a value the main checkout has for a listed name, never one reserved by
        any record of any repo, a port never one that cannot be bound now. No free value in 1000
        candidates is ``create_failed``, ``details.cause: values_exhausted``; the transaction
        rolls back, so no record or reservation exists."""
        if self.setup is None:
            return None
        assert self.main_env is not None
        decl = self.setup.declaration
        main_values = list(self.main_env.values.values())

        def draw(is_reserved: Callable[[str], bool]) -> list[setupvalues.ReservedValue]:
            try:
                return setupvalues.draw(decl, main_values, is_reserved, port_probe=self.port_probe)
            except setupvalues.ValuesExhausted as exc:
                raise setupvalues.exhausted_error(exc.variable) from None

        return ReservationRequest(
            repo=self.o.repo,
            path=self.path,
            commands={
                event: {"run": list(s.run), "timeout": s.timeout}
                for event, s in decl.scripts_by_event().items()
            },
            main_names=setupenv.assigned_names(self.main_env.texts.values()),
            scripts=not self.o.no_bootstrap,
            draw=draw,
        )

    def _record_fields(self, plan: Plan, root: str) -> dict[str, Any]:
        res = self.res
        fields: dict[str, Any] = {
            "id": self.rid,
            "object_type": "worktree",
            "owned": True,
            "state": "creating",
            "repo": self.o.repo,
            "clone_path": res.clone_path,
            "common_dir": res.common_dir,
            "common_id": res.recorded_id,
            "base_dir": root,
            "path": self.path,
            "name": self.name,
            "branch": plan.branch,
            "created_branch": plan.created_branch,
            "base": plan.base,
            "base_sha": plan.base_sha,
            "ref": self.o.ref,
            "fetch_url": res.fetch_url,
            "remote": self.settings.remote,
        }
        return fields

    # -- the scripts of create (steps 12, 12a) ------------------------------------------------

    def _script_tick(self, rlease: Lease, clone_lease_: Lease | None) -> Callable[[], bool]:
        """The ``on_tick`` of a script run: renew the record's lease (and the per-clone lease while
        ``pre-create`` holds it) and stop the script once either is lost."""
        beat = bootstrapper.lease_ticker(rlease)

        def tick() -> bool:
            lost = beat()
            if clone_lease_ is not None:
                try:
                    clone_lease_.renew()
                except Exception:  # noqa: BLE001 - a lost lease shows in ``lost``
                    pass
                lost = lost or clone_lease_.lost
            return lost

        return tick

    def _drop_script_copies(self, record_id: str) -> None:
        """After a delete that may have released the reservation: its saved script copies go too."""
        if self.scripts is not None:
            try:
                self.scripts.drop_copies(record_id)
            except Exception:  # noqa: BLE001 - leftovers are harmless and removed with the record
                pass

    def _save_script_copies(self, record: Record, plan: Plan) -> None:
        """Step 12: the commit's script files are saved beside the reservation. A failure (nothing
        is on disk but the record) unwinds the record; the reservation is released with it, as
        setup never started."""
        if self.scripts is None:
            return
        try:
            self.scripts.save_copies(record["id"])
        except (setupscripts.ScriptRefused, OSError) as exc:
            why = getattr(exc, "message", None) or getattr(exc, "strerror", None) or str(exc)
            notes = self._unwind(record, plan, None, {})
            err = WtctlError(
                "create_failed",
                f"the setup scripts could not be saved ({why}); nothing was created",
                details={"cause": "setup_failed", "stage": "pre-create", "unwound": True},
            )
            self._annotate(err, notes)
            raise err from None

    def _pre_create_script(
        self, record: Record, plan: Plan, rlease: Lease, clone_lease_: Lease
    ) -> None:
        """Step 12a: ``pre-create`` runs under the per-clone lease and the record's. Nothing is on
        disk yet, so a failure unwinds the record. The teardown runs for what the script may have
        made (a failed script, not an interrupt or a crash: those keep the reservation, started,
        for a human or reconcile); its success releases the reservation, its failure keeps it."""
        if self.scripts is None:
            return
        try:
            result = self.scripts.pre_create(record, self._script_tick(rlease, clone_lease_))
        except BaseException:
            if not rlease.lost:
                self._unwind(record, plan, None, {})
            raise
        if result is None or result.ok:
            return
        if rlease.lost:  # teardown only while the record's lease is held
            raise WtctlError(
                "busy",
                f"the lease on {record['id']} was lost during pre-create; nothing unwound",
            )
        try:
            td = self._teardown(record, rlease, clone_lease_, worktree=None)
        except BaseException:  # an interrupt: the unwind still runs, the reservation is kept
            self._unwind(record, plan, None, {}, None, rlease)
            raise
        notes = self._unwind(record, plan, None, {}, td, rlease)
        raise self._script_failed(result, "pre-create", notes, unwound=True, teardown=td)

    def _script_failed(
        self,
        result: setupscripts.ScriptResult,
        stage: str,
        notes: list[str],
        *,
        unwound: bool,
        record: dict[str, Any] | None = None,
        teardown: setupcreate.TeardownOutcome | None = None,
    ) -> WtctlError:
        """``create_failed`` (``setup_failed``) for a script that failed. Its output is untrusted
        and travels only in ``details.script``."""
        where = f"; log: {result.log}" if result.log else ""
        what = "nothing was created" if unwound else f"the worktree {self.path} was kept"
        details: dict[str, Any] = {
            "cause": "setup_failed",
            "stage": stage,
            "script": result.as_dict(),
        }
        if unwound:
            details["unwound"] = True
            if teardown is not None and teardown.state != "none":
                details["teardown"] = teardown.details()
        else:
            td = teardown or setupcreate.TeardownOutcome()
            details.update({"record": record, "teardown": td.details()})
        err = WtctlError(
            "create_failed",
            f"the {result.event} script failed ({result.reason()}); {what}{where}"
            f"{self._teardown_note(teardown)}",
            details=details,
        )
        self._annotate(err, notes)
        return err

    # -- the teardown of a failed create, and the setup state ---------------------------------

    def _teardown(
        self,
        record: Mapping[str, Any],
        rlease: Lease,
        clone_lease_: Lease | None,
        *,
        worktree: Mapping[str, Any] | None,
        events: tuple[str, ...] = ("pre-remove", "post-remove"),
        out: setupcreate.TeardownOutcome | None = None,
        final: bool = True,
    ) -> setupcreate.TeardownOutcome | None:
        """Run the teardown of a failed create while the record's lease is held (after a lost lease
        another invocation owns the record: nothing runs, ``out`` is returned as it is). Nothing
        runs for a repo that is not opted in, a record with scripts disabled or setup that never
        started. A failure of wtctl itself while doing so is a failed teardown, never an error that
        hides the original one; an interrupt is not caught."""
        if self.scripts is None or rlease.lost:
            return out
        try:
            return self.scripts.teardown(
                record,
                worktree=worktree,
                on_tick=self._script_tick(rlease, clone_lease_),
                events=events,
                out=out,
                final=final,
            )
        except Exception as exc:  # noqa: BLE001 - the create's own error is what the caller needs
            failed = out or setupcreate.TeardownOutcome()
            failed.state = "failed"
            failed.problem = f"the teardown could not run ({type(exc).__name__})"
            with contextlib.suppress(Exception):
                held = self.state.reservation(record["id"])
                self.state.set_teardown(
                    record["id"],
                    "failed",
                    setupcreate.CreateScripts.merged_results(
                        held["results"] if held else [], failed.results
                    ),
                )
            return failed

    @staticmethod
    def _teardown_note(td: setupcreate.TeardownOutcome | None) -> str:
        """The part of a message that reports a failed teardown (it never replaces the error)."""
        if td is None or td.state != "failed":
            return ""
        return f"; the teardown failed: {td.problem}; the reservation is kept"

    def _post_remove_declared(self, record_id: str) -> bool:
        return self.scripts is not None and "post-remove" in (
            self.scripts.teardown_events(record_id) or []
        )

    def _keep_failed_teardown(self, record_id: str, td: setupcreate.TeardownOutcome) -> None:
        """Store a failed teardown, keeping the stored results of events."""
        held = self.state.reservation(record_id)
        self.state.set_teardown(
            record_id,
            "failed",
            setupcreate.CreateScripts.merged_results(held["results"] if held else [], td.results),
        )

    def _release_after_unwind(
        self, record_id: str, td: setupcreate.TeardownOutcome | None, rlease: Lease | None
    ) -> None:
        """The record was deleted by a failed create: its reservation is released only when
        nothing can still be using the values, that is the scripts are disabled or the teardown
        succeeded and the record lease is still held. A started one whose teardown failed, was
        refused or never ran (an interrupt, a lost lease) stays until a human releases it
        (a human ``release`` frees it; ``reconcile`` reports it)."""
        try:
            held = self.state.reservation(record_id)
            if (
                held is not None
                and not (rlease is not None and rlease.lost)
                and (not held["scripts"] or (td is not None and td.state == "done"))
            ):
                self.state.release_reservation(record_id)
            self._drop_script_copies(record_id)
        except Exception:  # noqa: BLE001 - what is left is reported by reconcile
            pass

    def _abort_state(self, record_id: str, exc: BaseException, rlease: Lease) -> None:
        """A create that ends in an error before ``setup.state`` was settled: ``interrupted`` for
        an interrupt, ``failed`` for any other error (never turned back, never over ``ok``). After
        a lost lease another invocation owns the record and nothing is written."""
        if self.setup is None or rlease.lost:
            return
        state = "failed" if isinstance(exc, Exception) else "interrupted"
        with contextlib.suppress(Exception):
            self.state.set_setup_state(record_id, state, only_from=("pending",))

    def _teardown_error(
        self, err: BaseException, td: setupcreate.TeardownOutcome | None, stage: str | None
    ) -> None:
        """Put the teardown on an error that is about to be raised: in ``details`` for a
        ``create_failed`` (with the stage), always in the message when it failed."""
        if not isinstance(err, WtctlError):
            return
        if td is not None and td.state != "none" and err.code in ("create_failed", "internal"):
            details = err.fields.setdefault("details", {})
            details.setdefault("teardown", td.details())
            if stage is not None:
                details.setdefault("stage", stage)
        note = self._teardown_note(td)
        if note:
            err.message += note
            err.args = (err.message,)

    # -- adding the worktree (step 13) -------------------------------------------------------

    def _add(self, plan: Plan, record: Record, lease: Lease, rlease: Lease) -> None:
        git, common = self.wgit, self.res.common_dir
        created: list[str] = []  # [start] once the branch ref is known to be ours
        written: dict[str, worktrees.UpstreamKey] = {}
        self._created, self._written = created, written  # kept for the baseline step's unwind
        added = False
        try:
            start = plan.start
            assert start is not None
            if plan.action != "existing" and not clone_has_commit(self.git, common, start):
                if self.mirror is None:  # no remote: nothing can supply a missing commit
                    raise WtctlError("ref_not_found", f"commit {start} is not in the clone")
                self._transfer(lease, start)
            self._driver_config_check(plan, early=False)
            if plan.created_branch:
                # The ref is created create-only, so a branch this call owns was never anybody
                # else's and the unwind may delete it; one that exists is a refusal.
                assert plan.branch is not None
                worktrees.create_branch_ref(
                    self.git, common, plan.branch, start, lambda: created.append(start)
                )
            if plan.action == "track":
                assert plan.branch is not None and self.settings.remote is not None
                worktrees.write_upstream(
                    self.git, common, plan.branch, self.settings.remote, written
                )
            spec = AddSpec(
                self.path,
                plan.branch,
                None if plan.branch else start,
                no_checkout=bool(self.o.sparse),
            )
            try:
                worktrees.worktree_add(git, common, spec)
            finally:
                # git is dead here (the gateway kills its group on any exception)
                added = self._added_on_disk()
            if not added:
                raise WtctlError("create_failed", "git worktree add did not create the worktree")
            try:
                dir_id = self._verify_placement()
            except WtctlError as exc:
                if (exc.fields.get("details") or {}).get("cause") == "anchor_changed":
                    self._settle_unplaced(record, plan, created[0] if created else None, exc)
                raise
            info = worktrees.inspect_added(self.git, common, self.path)
            self.state.transition(
                record["id"],
                "creating",
                "creating",
                admin_dir=info.admin_dir,
                dir_id=dir_id,
                head_at_create=info.head,
                reflog_start_ts=self.state.timestamp(),
                reflog_start_sha=info.reflog_start_sha,
            )
            self.state.set_stash_ids(record["id"], info.stash_ids)
            if self.o.sparse:
                # recorded before the files are written, so a create that dies half-way leaves
                # the cone for the content checks of the `creating` record's cleanup
                self.state.set_sparse(record["id"], self.o.sparse)
                worktrees.sparse_checkout(git, info.admin_dir, self.path, self.o.sparse)
                try:
                    worktrees.verify_cone(git, info.admin_dir, self.path, self.o.sparse)
                except BaseException:
                    # the checkout disagrees with the cone: a cone that is not trusted must not
                    # be left for reconcile to adopt (the S tags then report hidden changes)
                    self.state.set_sparse(record["id"], [])
                    raise
        except BaseException as exc:
            if added:
                # The worktree exists: branch, directory and the `creating` record stay for
                # reconcile to settle (a record that says `active` or vanishes would lie).
                kept = self._kept(exc, record, plan)
                if kept is exc:
                    raise
                raise kept from exc
            # nothing is on disk: an interrupt or a crash runs no teardown and keeps the
            # reservation; any other failure tears down what the pre-create script may have made
            td = None
            try:
                if isinstance(exc, Exception):
                    td = self._teardown(record, rlease, lease, worktree=None)
            except BaseException:  # an interrupt in the teardown: the unwind still runs
                self._unwind(record, plan, created[0] if created else None, written, None, rlease)
                raise
            notes = self._unwind(record, plan, created[0] if created else None, written, td, rlease)
            self._teardown_error(exc, td, "worktree-add")
            self._annotate(exc, notes)
            raise

    def _kept(self, exc: BaseException, record: Record, plan: Plan) -> BaseException:
        """The error for a failure after git created the worktree: ``create_failed`` naming the
        record that was kept (an interrupt is passed through)."""
        if not isinstance(exc, Exception):
            return exc
        if isinstance(exc, WtctlError) and exc.code == "create_failed" and "details" in exc.fields:
            exc.fields["details"].setdefault("record", record["id"])
            exc.fields["details"].setdefault("branch", plan.branch)
            exc.fields["details"].setdefault("path", self.path)
            return exc
        what = worktrees.scrub_urls(
            exc.message if isinstance(exc, WtctlError) else f"{type(exc).__name__}: {exc}"
        )
        return WtctlError(
            "create_failed",
            f"{what} (the worktree was added; record {record['id']} stays `creating`)",
            details={"record": record["id"], "branch": plan.branch, "path": self.path},
        )

    def _added_on_disk(self) -> bool:
        """git created the worktree: its `.git` pointer exists, or an admin entry names the
        path (the entry is written first, so it also covers a pointer that is gone again)."""
        try:
            st = os.lstat(os.path.join(self.path, ".git"))
        except OSError:
            pass
        else:
            if stat.S_ISREG(st.st_mode):
                return True
        mine = os.path.join(self.path, ".git")
        try:
            return any(g == mine for g in worktrees.admin_gitdirs(self.res.common_dir))
        except OSError:
            return True  # cannot tell: keep the record and the branch for reconcile

    def _verify_placement(self) -> str:
        """After the add: walk from the root anchor to the worktree without following a symlink
        and return the worktree directory's identity (``dir_id``). git created the parents by
        path, so a parent swapped between our checks and its ``mkdir`` shows up here as
        ``anchor_changed``; the record stays ``creating`` (the worktree exists)."""
        root = self._worktree_base_dir()
        recorded = self.state.anchor_identity(root)
        expected = None
        if recorded is not None:
            dev, _, ino = recorded.partition(":")
            expected = fsafe.Identity(int(dev), int(ino))
        try:
            anchor = fsafe.open_anchor(root, expected=expected)
        except fsafe.FsafeError as exc:
            raise self._root_error(root, recorded, exc) from None
        with anchor:
            fd = os.dup(anchor.fd)
            try:
                for part in os.path.relpath(self.path, root).split(os.sep):
                    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
                    try:
                        nfd = os.open(part, flags, dir_fd=fd)
                    except OSError:
                        raise self._root_error(
                            root,
                            recorded,
                            None,
                            message=f"a parent of {self.path} was replaced while git created it",
                            changed=False,
                        ) from None
                    mounted = self._on_another_mount(fd, nfd)
                    os.close(fd)
                    fd = nfd
                    if mounted:
                        raise self._root_error(
                            root,
                            recorded,
                            None,
                            message=f"{self.path} became a mount point while it was created",
                            changed=False,
                        )
                try:
                    dotgit = os.stat(".git", dir_fd=fd, follow_symlinks=False)
                except OSError:
                    dotgit = None
                if dotgit is None or not stat.S_ISREG(dotgit.st_mode):
                    raise WtctlError("create_failed", f"{self.path} has no .git file after the add")
                return identity_str(os.fstat(fd))
            finally:
                os.close(fd)

    def _settle_unplaced(
        self, record: Record, plan: Plan, created_sha: str | None, exc: WtctlError
    ) -> None:
        """The worktree directory cannot be verified after the add (a mount or a swapped parent
        got in the way): no ``dir_id`` is recorded and nothing in it is touched. The record
        becomes ``partial`` with the admin entry git made (found from the common dir only) and the
        sha the branch was created at, so ``remove`` can clear the admin entry and the branch and
        never the directory; ``details.remaining`` names what is left. Any failure here keeps the
        record ``creating`` (reconcile settles it)."""
        common = self.res.common_dir
        try:
            admin = worktrees.admin_for_path(common, self.path)
            if admin is None:
                return
            info = worktrees.inspect_existing(self.git, common, admin)
            made = created_sha if plan.created_branch else None
            last = (
                f"{self.path} could not be verified after the add: it is not the directory "
                "created; nothing in it was touched. `wtctl remove` clears the admin entry and "
                "the branch, `wtctl forget` the record"
            )
            self.state.transition(
                record["id"], "creating", "partial",
                admin_dir=admin, head_at_create=made or info.head,
                reflog_start_ts=self.state.timestamp(), reflog_start_sha=info.reflog_start_sha,
                stash_ids=info.stash_ids, last_error=last[:500],
            )  # fmt: skip
        except Exception as inner:  # noqa: BLE001 - the original error is what the caller needs
            self._annotate(exc, [f"record {record['id']} could not be made `partial` ({inner})"])
            return
        left = [admin]
        if plan.created_branch and plan.branch:
            left.append(f"refs/heads/{plan.branch}")
        left.append(self.path)
        details = exc.fields["details"]
        details["remaining"] = [fsafe.escape_for_details(x) for x in left]
        exc.message += (
            f" (record {record['id']} is `partial`; the directory was not touched; "
            f"finish it with `wtctl remove {record['id']}`, which deletes only the admin entry "
            "and the branch)"
        )
        exc.args = (exc.message,)

    @staticmethod
    def _on_another_mount(parent_fd: int, child_fd: int) -> bool:
        """Whether the directory ``child_fd`` is on another device or mount than its parent."""
        if os.fstat(parent_fd).st_dev != os.fstat(child_fd).st_dev:
            return True
        try:
            a, b = gateway.fd_mount_id(parent_fd), gateway.fd_mount_id(child_fd)
        except gateway.MountTableUnavailable:
            return False  # the device compare above is all there is
        return a is not None and b is not None and a != b

    def _transfer(self, lease: Lease, start: str) -> None:
        cid = self.res.recorded_id
        assert cid is not None and self.mirror is not None
        dev, _, ino = cid.partition(":")
        transfer_base(self.mirror, lease, common_id=fsafe.Identity(int(dev), int(ino)), start=start)

    def _unwind(
        self,
        record: Record,
        plan: Plan,
        created_sha: str | None,
        written: dict[str, worktrees.UpstreamKey],
        td: setupcreate.TeardownOutcome | None = None,
        rlease: Lease | None = None,
    ) -> list[str]:
        """A failed create (nothing was added to disk) leaves no branch this call created, no
        upstream key it wrote and no record. Returns what could not be undone. ``td`` is the
        teardown that ran (it decides whether the reservation is released)."""
        common = self.res.common_dir
        notes: list[str] = []
        if plan.created_branch and plan.branch and created_sha:
            try:
                if not worktrees.delete_created_branch(self.git, common, plan.branch, created_sha):
                    notes.append(
                        f"branch {plan.branch} was left (it moved, is symbolic or "
                        "could not be deleted)"
                    )
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the original error
                notes.append(f"branch {plan.branch} was left ({exc})")
        if written and plan.branch:
            try:
                notes += worktrees.remove_upstream(self.git, common, plan.branch, written)
            except Exception as exc:  # noqa: BLE001
                notes.append(f"the upstream of {plan.branch} was left ({exc})")
        if rlease is not None and rlease.lost:
            # another invocation may own the record now: leave it `creating` for reconcile
            return notes
        try:
            # a reservation of a setup that never started is released in the delete's transaction;
            # a started one only after a successful teardown (_release_after_unwind)
            if self.state.delete_record(
                record["id"], expected="creating", release_unstarted=bool(self.setup)
            ):
                self._release_after_unwind(record["id"], td, rlease)
        except Exception as exc:  # noqa: BLE001
            notes.append(f"record {record['id']} was left `creating` ({exc})")
        return notes

    def _annotate(self, exc: BaseException, notes: list[str]) -> None:
        """Make an incomplete cleanup visible: in the error's message, and as warnings."""
        if not notes:
            return
        self.warnings += notes
        if isinstance(exc, WtctlError):
            exc.message += "; cleanup incomplete: " + "; ".join(notes)
            exc.args = (exc.message,)

    # -- activation and output (step 14 to 16) ----------------------------------------------

    def _bootstrap(
        self,
        record: Record,
        plan: Plan,
        rlease: Lease,
        run_the_steps: bool,
        steps: list[BootstrapStep] | None = None,
    ) -> bootstrapper.Outcome:
        """Create order step 14: bootstrap steps 1 to 5 under the record lease, stored in one
        transaction. A failure of wtctl itself (not of a step) keeps the `creating` record and
        the worktree, like any failure after git created the worktree."""
        current = self.state.get_record(record["id"])
        assert current is not None
        try:
            outcome = bootstrapper.run_bootstrap(
                git=self.wgit,
                config=self.config,
                settings=self.settings,
                record=current,
                copy_env=self.o.copy_env,
                run_the_steps=run_the_steps,
                rerun=False,
                warn=self.warnings.append,
                on_tick=bootstrapper.lease_ticker(rlease),
                setup_values=(self.state.reservation(record["id"]) or {}).get("values", []),
                after_steps=self._post_create_script(record, rlease),
                steps=steps,
            )
            if rlease.lost:
                raise WtctlError(
                    "busy", f"the lease on {record['id']} was lost during bootstrap; nothing stored"
                )
            self.state.record_bootstrap(
                record["id"],
                expected="creating",
                state=outcome.state,
                steps=outcome.steps,
                paths=outcome.paths,
                nested=outcome.nested,
            )
        except BaseException as exc:
            if not rlease.lost:
                with contextlib.suppress(Exception):
                    self.state.set_bootstrap_state(record["id"], "interrupted", expected="creating")
            kept = self._kept(exc, record, plan)
            if kept is exc:
                raise
            raise kept from exc
        return outcome

    def _post_create_script(
        self, record: Record, rlease: Lease
    ) -> Callable[[bootstrapper.Worktree], setupscripts.ScriptResult | None] | None:
        """The ``post-create`` script as a bootstrap callback (step 14: after the steps, skipped
        when one failed, inside the snapshots so its ignored output counts as bootstrap-created),
        or None when nothing is declared for this record."""
        scripts = self.scripts
        if scripts is None or not scripts.will_run(record["id"], "post-create"):
            return None
        tick = self._script_tick(rlease, None)
        return lambda wt: scripts.post_create(record, wt, tick)

    def _will_run_post_create(self, record: Record) -> bool:
        return self.scripts is not None and self.scripts.will_run(record["id"], "post-create")

    def _baseline(self, record: Record, plan: Plan, rlease: Lease) -> repobaseline.Baseline:
        """Create order step 15: the repo-config baseline, after bootstrap. One that could not be
        computed in full (a refused position or a bound) is never recorded: the create unwinds
        what it made, or leaves a `partial` record when a guard refuses (`_unwind_baseline`). A
        failure of wtctl itself while computing it keeps the `creating` record and the worktree,
        like any failure after git created the worktree."""
        current = self.state.get_record(record["id"])
        assert current is not None
        try:
            baseline = baselinesvc.record_current(self.config, current, git=self.git)
        except BaseException as exc:
            kept = self._kept(exc, record, plan)
            if kept is exc:
                raise
            raise kept from exc
        if baseline.has_detail():
            raise self._unwind_baseline(record, baseline, rlease)
        return baseline

    def _unwind_baseline(
        self, record: Record, baseline: repobaseline.Baseline, rlease: Lease
    ) -> WtctlError:
        """Create order step 15, a baseline that cannot be recorded in full: the same refusal would
        repeat on every retry and on reconcile, so what THIS create made is removed (the worktree
        by its recorded identity, its admin entry, the branch only if this create made it, by
        compare-and-swap) and the record is deleted, the id burned. If a guard refuses or a
        deletion stops, the record becomes ``partial`` (the existing finishing path) instead of
        staying ``creating``."""
        shown = unwind.positions(baseline.items)
        total = sum(1 for i in baseline.items if i.detail)
        notes = unwind.bound_notes(baseline.items)
        return self._unwind_added(
            record,
            rlease,
            what="the repo-config baseline could not be computed in full",
            details={"cause": "baseline_incomplete", "positions": shown, "stage": "baseline"},
            message=lambda text: unwind.incomplete_message(text, shown, total=total, notes=notes),
            step="the baseline step",
        )

    def _check_setup_start(self, record: Record, plan: Plan, rlease: Lease) -> None:
        """A declaration was read from ``plan.start``. A new branch starts there by construction;
        an existing or tracked branch could have moved between the read and ``worktree add``, and
        the worktree would then hold a commit whose declaration nobody checked. If HEAD is not the
        commit that was read, the create fails (``setup_declaration``) and unwinds."""
        if self.setup is None or plan.action not in ("existing", "track"):
            return
        current = self.state.get_record(record["id"])
        assert current is not None
        if current["head_at_create"] == plan.start:
            return
        raise self._unwind_added(
            record,
            rlease,
            what="the branch moved after its setup declaration was read: the worktree does not "
            "start at the commit that was checked",
            details={"cause": setupload.CAUSE_DECLARATION, "stage": "worktree-add"},
            message=lambda text: text,
            step="the setup check",
        )

    def _write_setup_env(self, record: Record, rlease: Lease) -> str | None:
        """Create order step 13a: write the worktree's env files with the reserved values. Setup is
        marked started immediately before the first write, and env-ready once every file is
        written. A failure does not unwind: the worktree is kept with ``setup.state: failed`` (the
        failure table), the teardown runs and the create reports ``setup_failed``; this returns
        what went wrong (no value, no path of the main checkout beyond the setup messages), or
        None. A lost lease raises ``busy`` and settles nothing."""
        if self.setup is None:
            return None
        reservation = self.state.reservation(record["id"])
        assert reservation is not None and self.main_env is not None
        current = self.state.get_record(record["id"])
        assert current is not None
        try:
            if rlease.lost:
                raise WtctlError("busy", f"the lease on {record['id']} was lost before env files")
            with bootstrapper.open_worktree(
                current["path"], current["admin_dir"], current["dir_id"]
            ) as wt:
                setupenv.write_env_files(
                    self.res.clone_path,
                    wt.anchor,
                    reservation["values"],
                    main_values=self.main_env.values,
                    mark_started=lambda: self.state.mark_setup_started(record["id"]),
                )
            self.state.mark_env_ready(record["id"])
            return None
        except setupload.SetupError as exc:
            why = exc.message
        except (fsafe.FsafeError, OSError) as exc:
            why = f"an env file could not be written ({getattr(exc, 'kind', None) or exc})"
        self.state.set_setup_state(record["id"], "failed", only_from=("pending",))
        return why

    def _unwind_added(
        self,
        record: Record,
        rlease: Lease,
        *,
        what: str,
        details: dict[str, Any],
        message: Callable[[str], str],
        step: str,
    ) -> WtctlError:
        """Remove what this create made after ``worktree add`` (see ``_unwind_baseline``) and
        return the ``create_failed`` error; ``message`` shapes the prefix text."""
        if rlease.lost:
            raise WtctlError(
                "busy",
                f"the lease on {record['id']} was lost before {step}; nothing unwound",
            )
        current = self.state.get_record(record["id"])
        assert current is not None
        # the teardown runs around the unwind: pre-remove while the worktree still exists (a
        # failure keeps it: what the script failed to stop may be using it), post-remove once it
        # is gone (never while it is kept)
        td = self._teardown(
            current, rlease, None, worktree=current, events=("pre-remove",), final=False
        )
        if td is not None and td.state == "failed":
            out = unwind.Outcome(unwind.REFUSED, "the teardown failed")
        else:
            out = unwind.unwind_worktree(
                self.ctx,
                self.git,
                dict(current),
                lease_wait=self.config.lease_wait_s,
                branch_sha=self._created[0] if self._created else None,
                written=self._written,
            )
            if td is not None and td.state != "none":
                if out.done and rlease.lost and self._post_remove_declared(record["id"]):
                    # the lease was lost while the worktree was unwound: post-remove must not run
                    # now, and the teardown is not done (the reservation is kept)
                    td.state = "failed"
                    td.problem = "post-remove was not run: the record lease was lost"
                    self._keep_failed_teardown(record["id"], td)
                elif out.done:
                    td = self._teardown(
                        current, rlease, None, worktree=None, events=("post-remove",), out=td
                    )
                else:
                    td.state = "failed"
                    td.problem = "post-remove was not run: the worktree could not be removed"
                    self._keep_failed_teardown(record["id"], td)
        details = {**details, "unwound": out.done}
        if td is not None and td.state != "none":
            details["teardown"] = td.details()
        notes = list(out.notes)
        if out.done and rlease.lost:
            # another invocation may own the record now: leave it `creating` for reconcile
            notes.append(f"record {record['id']} was left `creating` (the record lease was lost)")
            msg = message(f"{what}; the worktree and what this create made were removed")
        elif out.done:
            try:
                if self.state.delete_record(
                    record["id"], expected="creating", release_unstarted=bool(self.setup)
                ):
                    self._release_after_unwind(record["id"], td, rlease)
                else:
                    notes.append(f"record {record['id']} was not `creating` any more")
            except Exception as exc:  # noqa: BLE001
                notes.append(f"record {record['id']} was left `creating` ({exc})")
            msg = message(f"{what}; the worktree and what this create made were removed")
        else:
            left = out.remaining[:1] or [self.path]
            last = f"{what}; could not remove {left[0]} ({out.reason})"
            try:
                self.state.transition(record["id"], "creating", "partial", last_error=last[:500])
                settled = f"record {record['id']} is `partial`"
            except Exception as exc:  # noqa: BLE001 - reported with the original error
                notes.append(f"record {record['id']} could not be made `partial` ({exc})")
                settled = f"record {record['id']} is still `creating`"
            details.update({"record": record["id"], "branch": current["branch"], "path": self.path})
            if out.remaining:
                details["remaining"] = out.remaining[:100]
            if out.status == unwind.REFUSED:
                kept = f"the worktree was kept ({out.reason})"
            elif out.tree_deleted:
                kept = f"the directory was removed but its admin entry was left ({out.reason})"
            else:
                kept = f"the worktree was only partly removed ({out.reason})"
            finish = f"finish it with `wtctl remove {record['id']}`"
            if out.status == unwind.PARTIAL:
                finish += (
                    " (a human may need `--force` if its content check reports changes "
                    "this unwind caused)"
                )
            msg = message(f"{what}; {kept} and {settled}; {finish}")
        msg += self._teardown_note(td)
        err = WtctlError("create_failed", msg, details=details)
        self._annotate(err, notes)
        return err

    def _finish(self, record: Record, plan: Plan, decision_ids: list[str], rlease: Lease) -> Result:
        o = self.o
        run_the_steps = bool(
            self.settings.bootstrap.steps and self.settings.bootstrap.auto and not o.no_bootstrap
        )
        detected: list[BootstrapStep] | None = None  # read once here, handed to the run
        if (
            self.settings.bootstrap.detect
            and not self.settings.bootstrap.steps
            and self.settings.bootstrap.auto
            and not o.no_bootstrap
        ):  # nothing detected: no bootstrap at all (state none), as with no steps
            cur = self.state.get_record(record["id"]) or record
            files = bootdetect.read_root_files(
                self.wgit, "HEAD", git_dir=cur["admin_dir"], work_tree=cur["path"]
            )
            if files is None:
                self.warnings.append(
                    "bootstrap.detect: the lockfiles of the worktree could not be read"
                )
            detected, _ = bootdetect.effective_steps([], True, files)
            run_the_steps = bool(detected)
        self._check_setup_start(record, plan, rlease)
        env_failure = self._write_setup_env(record, rlease)
        outcome: bootstrapper.Outcome | None = None
        # a failed env write skips the bootstrap steps and post-create (the worktree is kept)
        if env_failure is None and (
            o.copy_env or run_the_steps or self._will_run_post_create(record)
        ):
            outcome = self._bootstrap(record, plan, rlease, run_the_steps, detected)
        baseline = self._baseline(record, plan, rlease)
        try:
            active = self.state.transition(
                record["id"],
                "creating",
                "active",
                baseline_digest=baseline.digest,
                baseline_items=baselinesvc.item_rows(baseline),
            )
        except WtctlError as exc:
            if exc.code != "busy":
                raise
            # no other actor changes a record whose lease is held: a lost compare-and-set is a bug.
            # Activation failed: setup.state failed, and the teardown runs unless the lease is lost
            if not rlease.lost:
                self.state.set_setup_state(record["id"], "failed", only_from=("pending",))
            current = self.state.get_record(record["id"])
            td = self._teardown(current, rlease, None, worktree=current) if current else None
            details: dict[str, Any] = {"stage": "activation"}
            if current is not None:
                details["record"] = setup_view.attach(
                    self.state,
                    record_object(current, self.state.bootstrap_summary(record["id"])),
                )
            err = WtctlError(
                "internal",
                f"record {record['id']} changed while create held its lease",
                details=details,
            )
            self._teardown_error(err, td, "activation")
            raise err from None
        stage: str | None = None
        if env_failure is not None:
            stage = "env-files"
        elif outcome is not None and outcome.script is not None and not outcome.script.ok:
            stage = "post-create"
        elif outcome is not None and outcome.failed_step is not None:
            stage = "bootstrap"
        td: setupcreate.TeardownOutcome | None = None
        if self.setup is not None:
            if stage is None:
                self.state.set_setup_state(active["id"], "ok", only_from=("pending",))
            else:
                self.state.set_setup_state(active["id"], "failed", only_from=("pending",))
                td = self._teardown(active, rlease, None, worktree=active)
        summary = self.state.bootstrap_summary(active["id"])
        boot = {**summary, "tracked_changes": outcome.tracked_changes if outcome else []}
        base = record_object(active, summary)
        out = setup_view.attach(self.state, base)  # the output holds the values
        payload = hooks.build_payload(
            "post-create",
            object_type="worktree",
            object_id=active["id"],
            repo=o.repo,
            labels=active["labels"],
            record=setup_view.attach(self.state, base, hook=True),  # a hook gets [masked]
            bootstrap=boot,
        )
        env = hooks.hook_env(
            self.config,
            os.environ,
            hook="post-create",
            object_id=active["id"],
            object_type="worktree",
            path=active["path"],
            repo=o.repo,
        )
        specs = hooks.configured_hooks(
            self.config, "post-create", o.hook_flags.get("post-create", [])
        )
        post = hooks.run_post_hooks(
            "post-create", specs, payload, env=env, decision_ids=decision_ids
        )
        self.warnings += post.warnings
        result = self._result(
            out,
            plan.action,
            boot,
            reused=False,
            human=f"created {active['name']} on {active['branch'] or 'a detached HEAD'}",
        )
        # the worktree is kept and the record is `active`; the global post-create hooks have run
        if env_failure is not None:
            failed = WtctlError(
                "create_failed",
                f"the worktree's env files could not be written: {env_failure}; the worktree "
                f"{active['path']} was kept",
                details={
                    "cause": "setup_failed",
                    "stage": "env-files",
                    "record": out,
                    "teardown": (td or setupcreate.TeardownOutcome()).details(),
                },
            )
            self._teardown_error(failed, td, None)
            failed.stdout_text = active["path"]
            raise failed
        if stage == "post-create":
            assert outcome is not None and outcome.script is not None
            failed = self._script_failed(
                outcome.script, "post-create", [], unwound=False, record=out, teardown=td
            )
            failed.stdout_text = active["path"]
            raise failed
        if stage == "bootstrap":
            assert outcome is not None
            n = len(outcome.steps)
            err = WtctlError(
                "bootstrap_failed",
                f"bootstrap step {n} failed; the worktree {active['path']} was kept",
                details=bootstrap_failed_details(out, outcome.failed_step, self.warnings),
            )
            self._teardown_error(err, td, None)
            if td is not None:
                err.fields["details"]["stage"] = "bootstrap"
                err.fields["details"]["teardown"] = td.details()
            err.stdout_text = active["path"]
            raise err
        return result

    def _result(
        self,
        record: dict[str, Any],
        action: str | None,
        bootstrap: Any,
        *,
        reused: bool,
        human: str,
    ) -> Result:
        data = {
            "record": record,
            "branch_action": action,
            "bootstrap": bootstrap,
            "reused": reused,
            "warnings": list(self.warnings),
            "dry_run": self.dry,
        }
        # the stdout is the path alone; the values and commands go to the summary on stderr
        shown = setup_view.human_lines(record["setup"]) if "setup" in record else []
        return Result(data, human=record["path"], stderr="\n".join([human, *shown, *self.warnings]))

    def _result_reused(self, record: Record) -> Result:
        # schemas/cli/create.json: a reused result reports dry_run false, since the answer is
        # the same with or without --dry-run (nothing is changed either way).
        self.dry = False
        return self._result(
            setup_view.attach(
                self.state, record_object(record, self.state.bootstrap_summary(record["id"]))
            ),
            None, None, reused=True,
            human=f"reused {record['name']} (a retry)",
        )  # fmt: skip

    def _result_dry(self, fields: dict[str, Any], plan: Plan) -> Result:
        now = self.state.timestamp()
        rec: Record = {
            **{k: None for k in FIELDS},
            **fields,
            "labels": labelmod.render(labelmod.merge_labels((), self.o.labels)),
            "holders": [self.o.holder] if self.o.holder else [],
            "sparse": list(self.o.sparse) or None,
            "bootstrap_state": "none",
            "created": now,
            "updated": now,
        }
        obj = record_object(rec)
        if self.setup is not None:  # nothing is drawn: the variables with value null
            obj["setup"] = setup_view.dry_member(
                [v.model_dump() for v in self.setup.declaration.variables or []],
                {
                    event: {"run": list(sc.run), "timeout": sc.timeout}
                    for event, sc in self.setup.declaration.scripts_by_event().items()
                },
                scripts=not self.o.no_bootstrap,
            )
        boot: dict[str, Any] = {**EMPTY_BOOTSTRAP, "tracked_changes": []}
        if self.settings.bootstrap.detect:  # additive member, only for a repo that opted in
            boot["planned_steps"] = self._planned_steps(plan)
        return self._result(
            obj, plan.action, boot,
            reused=False, human=f"would create {fields['name']} ({plan.action})",
        )  # fmt: skip

    def _planned_steps(self, plan: Plan) -> list[dict[str, Any]]:
        """The steps a real create would run, for a repo with ``bootstrap.detect``: explicit steps
        win; else the lockfiles at the root of the start commit (read from the clone, which
        ``--dry-run`` never changes). Empty when no step would run."""
        cfg = self.settings.bootstrap
        if not cfg.auto or self.o.no_bootstrap:
            return []
        files: set[str] | None = None
        if not cfg.steps:
            start = plan.start
            if start is not None and clone_has_commit(self.git, self.res.common_dir, start):
                files = bootdetect.read_root_files(
                    self.git, start, git_dir=self.res.common_dir, cwd=self.res.clone_path
                )
            if files is None:
                self.warnings.append(
                    "bootstrap.detect: the lockfiles of the start commit could not be read here; "
                    "no steps are shown"
                )
        steps, found = bootdetect.effective_steps(cfg.steps, True, files)
        lock = {id(d.step): d.lockfile for d in found}
        out: list[dict[str, Any]] = []
        for st in steps:
            row: dict[str, Any] = {"argv": list(st.argv), "timeout": st.timeout}
            if st.sh:
                row["sh"] = True
            if id(st) in lock:
                row.update(source="detect", lockfile=lock[id(st)])
            else:
                row["source"] = "config"
            out.append(row)
        return out


def run(ctx: Context) -> Result:
    if ctx.args.here and ctx.args.throwaway:
        raise UsageError("--here and --throwaway are mutually exclusive")
    if ctx.args.throwaway:
        if ctx.args.from_head:
            raise UsageError("--from-head is not for --throwaway")
        if ctx.args.repo is None:
            raise UsageError("create --throwaway needs --repo <repo-id>")
        from .. import throwaway  # noqa: PLC0415 - throwaway imports record helpers from here

        return throwaway.run(ctx)
    opts = parse_options(ctx)
    if ctx.args.here:
        found = here.identify(ctx)
        opts = dataclasses.replace(opts, repo=found.repo, standing_in=found)
    return Creator(ctx, opts).run()


__all__ = ["Reused", "record_object", "run"]
