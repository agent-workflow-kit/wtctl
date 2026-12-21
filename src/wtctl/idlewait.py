"""``remove --wait-idle`` (docs/interface.md, In-use detection, Waiting).

It only repeats the in-use scan and sleeps: it never signals a process and decides nothing. The
in-use check of the removal, run afterwards, gives the verdict. The duration is one budget of
waiting time for the whole command, so what one wait leaves is what the next may spend.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import fsafe, inuse, removalfs
from .config import parse_duration
from .context import Context
from .errors import UsageError

MAX_WAIT = 600  # seconds (10m)
INTERVAL = 1.0  # seconds between scans


def wait_idle_arg(value: str | None) -> int:
    """``--wait-idle DURATION`` in seconds; 0 when the flag is absent."""
    if value is None:
        return 0
    try:
        seconds = parse_duration(value)
    except ValueError:
        raise UsageError("--wait-idle takes a DURATION: a positive integer and s or m") from None
    if seconds > MAX_WAIT:
        raise UsageError("--wait-idle is at most 10m")
    return seconds


def locatable(ctx: Context, record: dict[str, Any]) -> bool:
    """The record's directory opens below its recorded root with its recorded identity."""
    try:
        args = removalfs.walk_args(ctx.state, record, limit=1)
    except fsafe.FsafeError:
        return False
    return bool(removalfs.run("dir_ids", args).ok)


class IdleWait:
    def __init__(self, ctx: Context, seconds: int) -> None:
        self.ctx = ctx
        self.left = float(seconds)

    @property
    def pending(self) -> bool:
        return self.left > 0

    def wait(self, record: dict[str, Any], check_lease: Callable[[], None]) -> bool:
        """Scan about once a second until no process is found, the scan is unavailable (not
        retried) or the budget is spent. ``check_lease`` raises when the record lease is lost.
        Returns True when a process was found, that is when there was anything to wait for.

        Only waiting is charged to the budget: it counts from the first scan that finds a
        process, not the directory walk or that scan."""
        if not self.pending:
            return False
        gateway = self.ctx.gateway
        limit = self.ctx.config.remove.nested_scan_limit
        # once per wait, and outside the removal's walk budget: the checks keep all of theirs
        ids, _ = inuse.collect_dir_ids(self.ctx.state, record, limit=limit)

        def busy() -> bool:
            check_lease()
            return inuse.check_in_use(gateway, record["path"], ids).status == "fail"

        if not busy():
            return False
        start = gateway.clock.monotonic()
        while True:
            remaining = self.left - (gateway.clock.monotonic() - start)
            if remaining <= 0:
                break
            gateway.sleep(min(INTERVAL, remaining))
            if not busy():
                break
        self.left = max(0.0, self.left - (gateway.clock.monotonic() - start))
        return True
