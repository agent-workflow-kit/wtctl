"""``wtctl remove <id|path>`` (docs/interface.md, remove).

``--dry-run`` prints the ``status`` object plus ``dry_run: true`` and exits 0 whatever it found.
A worktree is removed by ``wtctl.remover`` (Remove order, Partial records), a throwaway by
``wtctl.throwaway_remove`` (Throwaway removal).
"""

from __future__ import annotations

from .. import remover
from ..context import Context, Result
from ..errors import UsageError
from ..idlewait import wait_idle_arg
from ..state import check_holder
from ..throwaway_remove import RemoveOptions, ThrowawayRemover
from . import status


def run(ctx: Context) -> Result:
    """Run the removal; a completed removal's object names its outcome class (Hook contract).
    Errors get theirs in ``cli`` (also those raised before this handler runs). A ``--dry-run``
    object has none."""
    result = _run(ctx)
    if not ctx.dry_run and isinstance(result.data, dict):
        result.data["outcome"] = "removed"
    return result


def _run(ctx: Context) -> Result:
    wait = wait_idle_arg(ctx.args.wait_idle)  # --dry-run accepts and ignores it
    if ctx.dry_run:
        data = {**status.collect(ctx), "dry_run": True}
        return Result(data, human=status.human(data))
    a = ctx.args
    status.merged_head_arg(a.merged_head)
    if a.holder is not None:
        check_holder(a.holder)
    opts = remover.parse_options(ctx)
    record = ctx.state.resolve(a.target)
    if record["object_type"] == "throwaway":
        if a.merged_head or a.holder or a.force or a.keep_branch:
            raise UsageError("--merged-head, --holder, --force and --keep-branch are for worktrees")
        if a.skip_teardown:
            raise UsageError("--skip-teardown is for worktrees: a throwaway has no setup")
        throwaway = RemoveOptions(opts.hook_flags, opts.override_escalation, wait)
        return ThrowawayRemover(ctx, record["id"], throwaway).run()
    opts.wait_idle = wait
    return remover.Remover(ctx, opts, record["id"]).run()
