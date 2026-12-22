"""The ``setup`` member of a record object (``schemas/defs.json``, ``setup``; docs/interface.md,
Worktree setup, Output).

One place builds it, so ``show``, ``list``, ``status``, ``create`` and the hook payloads agree. The
member exists only for a record that has a reservation (a record made under an opted-in repo): for
every other record it is absent and the output is what it was before setup existed. It is read from
``state.db`` alone: no script runs and nothing is written.

Secrets. The reserved values are shown (a caller needs them to start servers), but never in a hook
payload (``value`` is ``[masked]`` there). The tail of a script's output was masked when it was
captured; it is masked again here with the reserved values, and capped, so a row written by an older
version, or a message that was never captured, cannot show a value either.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from .output import escape_control
from .setupscripts import MIN_MASKED_VALUE, TAIL_BYTES

MASKED = "[masked]"
_RESULT_KEYS = ("event", "exit", "duration_ms", "timed_out", "output_tail", "log")


def _mask_text(text: str, secrets: Sequence[str]) -> str:
    """``text`` with every secret replaced by ``MASKED`` in one pass over the original: the
    alternation tries the longest secret first, and overlapping or adjacent matches are one span
    (so no fragment of a secret that overlaps another is left, and a secret that is a part of
    ``[masked]`` cannot corrupt a mask already made)."""
    wanted = sorted({s for s in secrets if s}, key=len, reverse=True)
    if not wanted:
        return text
    spans: list[list[int]] = []
    # a lookahead finds a match at every start, also one that begins inside an earlier match
    pattern = "(?=(" + "|".join(re.escape(s) for s in wanted) + "))"
    for m in re.finditer(pattern, text):
        start, end = m.start(), m.end(1)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])
    out: list[str] = []
    last = 0
    for start, end in spans:
        out += [text[last:start], MASKED]
        last = end
    out.append(text[last:])
    return "".join(out)


def _tail(text: Any, secrets: Sequence[str]) -> str:
    """``text`` with every secret masked, at most ``TAIL_BYTES`` bytes of UTF-8 (the end is kept)
    and valid UTF-8 (a lone surrogate or a cut character cannot reach JSON or a terminal)."""
    if not isinstance(text, str):
        return ""
    text = _mask_text(text, secrets)
    raw = text.encode("utf-8", "replace")
    if len(raw) > TAIL_BYTES:
        raw = raw[-TAIL_BYTES:]
    return raw.decode("utf-8", "ignore")


def _result(result: Mapping[str, Any], secrets: Sequence[str]) -> dict[str, Any]:
    out = {k: result.get(k) for k in _RESULT_KEYS}
    out["output_tail"] = _tail(out["output_tail"], secrets)
    return out


def member(reservation: Mapping[str, Any] | None, *, hook: bool = False) -> dict[str, Any] | None:
    """The ``setup`` object of a reservation (``State.reservation``); None without one. With
    ``hook`` every value is ``[masked]``, as in a hook payload."""
    if reservation is None:
        return None
    values = reservation["values"]
    secrets = [v["value"] for v in values if len(v["value"]) >= MIN_MASKED_VALUE]
    return {
        "state": reservation["setup_state"],
        "scripts": reservation["scripts"],
        "values": [
            {"name": v["name"], "file": v["file"], "value": MASKED if hook else v["value"]}
            for v in values
        ],
        "commands": {
            event: {"run": list(c["run"]), "timeout": c["timeout"]}
            for event, c in sorted(reservation["commands"].items())
        },
        "teardown": reservation["teardown"],
        "results": [_result(r, secrets) for r in reservation["results"]],
        "last_refusal": reservation["last_refusal"],
    }


def dry_member(
    variables: Sequence[Mapping[str, str]], commands: Mapping[str, Any], scripts: bool
) -> dict[str, Any]:
    """The ``setup`` object of ``create --dry-run``: the variables with ``value: null`` (nothing is
    drawn, listed by name as a real reservation lists them) and the commands that would run."""
    return {
        "state": "pending",
        "scripts": scripts,
        "values": [
            {"name": v["name"], "file": v["file"], "value": None}
            for v in sorted(variables, key=lambda v: v["name"])  # as a reservation lists them
        ],
        "commands": {
            event: {"run": list(c["run"]), "timeout": c["timeout"]}
            for event, c in sorted(commands.items())
        },
        "teardown": "none",
        "results": [],
        "last_refusal": None,
    }


def attach(state: Any, obj: dict[str, Any], *, hook: bool = False) -> dict[str, Any]:
    """``obj`` (a record object) with its ``setup`` member, when the record has a reservation. The
    member is added last; a record without one is returned unchanged. A throwaway has none."""
    if obj.get("object_type") != "worktree":
        return obj
    setup = member(state.reservation(obj["id"]), hook=hook)
    return obj if setup is None else {**obj, "setup": setup}


def human_lines(setup: Mapping[str, Any], indent: str = "") -> list[str]:
    """The ``setup`` member as text lines. Every piece of untrusted text (a value's file, a
    command, a script's output, a log path) is escaped here, so a control character, a terminal
    escape or a bidi override never reaches the terminal, and no line is added by the data."""
    e = escape_control
    scripts = "scripts on" if setup["scripts"] else "scripts off"
    lines = [f"{indent}setup: {setup['state']} ({scripts}), teardown {setup['teardown']}"]
    if setup["last_refusal"]:
        lines.append(f"{indent}  last refusal: {e(str(setup['last_refusal']))}")
    for v in setup["values"]:
        shown = "(not drawn)" if v["value"] is None else e(str(v["value"]))
        lines.append(f"{indent}  value {e(v['name'])} = {shown}  [{e(v['file'])}]")
    for event, c in setup["commands"].items():
        lines.append(f"{indent}  {event}: {e(' '.join(c['run']))} (timeout {c['timeout']}s)")
    for r in setup["results"]:
        if r["timed_out"]:
            how = "timed out"
        else:
            how = "no exit status" if r["exit"] is None else f"exit {r['exit']}"
        log = "" if r["log"] is None else f", log {e(r['log'])}"
        lines.append(f"{indent}  result {r['event']}: {how}, {r['duration_ms']} ms{log}")
        for line in r["output_tail"].split("\n"):
            if line:
                lines.append(f"{indent}    | {e(line)}")
    return lines


__all__ = ["MASKED", "attach", "dry_member", "human_lines", "member"]
