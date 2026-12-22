"""``wtctl release <full id>``: drop the reserved setup values of a record that is not live
(docs/interface.md, Worktree setup, ``release``).

The CLI's actor gate has already run (``release`` is human-only, see the registry). It runs no
script: a human has removed whatever the values name. The reservation is dropped only while no live
record holds it, in one transaction (:meth:`State.release_unlive`), under the record lease, so a
``remove`` or a ``create`` of the same id cannot interleave. The saved script copies and the logs
go with it. Values are never audited or logged, only the variable names.
"""

from __future__ import annotations

import re

from .. import audit
from ..context import Context, Result
from ..errors import UsageError, WtctlError
from ..output import escape_control
from ..setupscripts import CopyStore, remove_logs
from ..state import LIVE_STATES, record_lease

_ID = re.compile(r"wt-[a-z2-7]{8}")


def run(ctx: Context) -> Result:
    a, config, state = ctx.args, ctx.config, ctx.state
    rid: str = a.target
    if not _ID.fullmatch(rid):
        raise UsageError("release takes the full record id (wt-xxxxxxxx), not a prefix or a path")
    journal = audit.journal_for(ctx)
    with state.lease(record_lease(rid), wait=config.lease_wait_s):
        held = state.reservation(rid)
        record = state.get_record(rid)
        if record is not None and record["state"] in LIVE_STATES:
            raise _live(rid, record["state"])
        if held is None:
            raise WtctlError("not_found", f"{rid} has no reserved values (already released?)")
        names = [v["name"] for v in held["values"]]
        if ctx.dry_run:
            return _result(rid, names, dry=True)
        journal.check_writable()
        prepared = journal.prepare_audit(
            "release_values",
            actor=ctx.actor.value,
            decision_ids=ctx.decision_ids,
            target_id=rid,
            target_path=held["path"],
            inputs={"repo": held["repo"], "variables": names},
        )
        status, dropped = state.release_unlive(rid)  # re-checks liveness in its transaction
        if status == "live":
            raise _live(rid, "live")
        if status == "none":
            raise WtctlError("not_found", f"{rid} has no reserved values (already released?)")
        audit_failed: audit.JournalIOError | None = None
        try:
            journal.commit_audit(prepared)
        except audit.JournalIOError as exc:
            audit_failed = exc  # the values are released already: finish the cleanup, then fail
        warnings = _clean(rid)
        warn = journal.log_best_effort(
            "release",
            actor=ctx.actor.value,
            id=rid,
            repo=held["repo"],
            decision_ids=ctx.decision_ids,
            details={"variables": names},
        )
        if warn:
            warnings.append(warn)
        if audit_failed is not None:
            raise audit.JournalIOError(
                f"{audit_failed.message}; the reserved values of {rid} are already released "
                "(its copies and logs were removed), so a second release finds nothing"
            ) from audit_failed
    return _result(rid, names, dry=False, warnings=warnings)


def _live(rid: str, state: str) -> WtctlError:
    return WtctlError(
        "refused",
        f"{rid} is a live record ({state}) and its values are in use: remove or forget it first",
        reason="teardown",
        details={"cause": "record_live"},
    )


def _clean(rid: str) -> list[str]:
    """The saved script copies and the logs of the released reservation; a failure only warns
    (what is left holds no value and nothing removes it later: a second release exits 10)."""
    out: list[str] = []
    for what, fn in (("script copies", CopyStore().remove), ("logs", remove_logs)):
        try:
            fn(rid)
        except Exception as exc:  # noqa: BLE001 - the values are released already
            out.append(f"the saved {what} of {rid} could not be removed ({type(exc).__name__})")
    return out


def _result(rid: str, names: list[str], *, dry: bool, warnings: list[str] | None = None) -> Result:
    verb = "would release" if dry else "released"
    shown = ", ".join(names) or "no variables"
    return Result(
        {"id": rid, "released": names, "dry_run": dry},
        human=escape_control(f"{verb} the reserved values of {rid} ({shown})"),
        stderr="\n".join(escape_control(f"warning: {w}") for w in warnings or []),
    )
