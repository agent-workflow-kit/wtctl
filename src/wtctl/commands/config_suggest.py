"""``wtctl config suggest``: print a commented repo entry; never writes or enables anything."""

from __future__ import annotations

from ..confsuggest import suggest
from ..context import Context, Result


def run(ctx: Context) -> Result:
    s = suggest(ctx)
    return Result(
        {"repo": s.repo, "exists": s.exists, "fragment": None if s.exists else s.text},
        human=s.text,
    )
