"""``list --all`` and the limit of its ``git worktree list`` next to a fifo lock (#153)."""

from __future__ import annotations

import contextlib
import io
import os
from pathlib import Path
from typing import Any

import pytest

from tests.helpers import Run
from tests.removallib import RW
from wtctl import worktrees
from wtctl.cli import main
from wtctl.context import Runtime
from wtctl.gateway import Gateway, GitResult, run_git


@pytest.fixture
def w(tmp_path: Path, private_home: Path, inproc) -> RW:  # noqa: ANN001
    return RW(tmp_path, private_home)


class ListSpy:
    """Records the ``timeout`` of each ``worktree list``; answers it with ``canned`` when given
    (so a test never waits for the real limit), else runs real git."""

    def __init__(self, canned: GitResult | None = None) -> None:
        self.timeouts: list[float] = []
        self.canned = canned

    def __call__(self, argv: list[str], **kw: Any) -> GitResult:
        if "worktree" in argv and "list" in argv:
            self.timeouts.append(kw["timeout"])
            if self.canned is not None:
                return self.canned
        return run_git(argv, **kw)


def list_all(w: RW, spy: ListSpy) -> dict[str, Any]:
    out, err = io.StringIO(), io.StringIO()
    rt = Runtime(stdin_isatty=False, me_name="alice", gateway=Gateway(git_runner=spy))
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = main(["--config", w.config(), "--json", "--actor", "auto:tester", "list", "--all"],
                    runtime=rt)  # fmt: skip
    r = Run(code, out.getvalue(), err.getvalue())
    assert r.code == 0, (r.out, r.err)
    return r.json()


def with_foreign_worktree(w: RW, capsys) -> tuple[Path, Path]:  # noqa: ANN001
    """The created (recorded) worktree plus one added behind wtctl's back: (tree, admin dir)."""
    w.start(capsys)
    tree = w.wt.parent / "foreign-tree"
    w.g(["worktree", "add", "-q", "--detach", str(tree)])
    return tree, w.clone / ".git" / "worktrees" / "foreign-tree"


def test_list_gives_a_fifo_lock_the_short_limit_and_skips_the_clone(w: RW, capsys) -> None:  # noqa: ANN001
    _, admin = with_foreign_worktree(w, capsys)
    os.mkfifo(admin / "locked")  # never opened: the hook answers instead of git
    spy = ListSpy(GitResult(returncode=-9, stdout=b"", stderr=b"", timed_out=True))
    d = list_all(w, spy)
    assert spy.timeouts == [worktrees.LOCK_FIFO_LIST_TIMEOUT] == [5.0]
    assert d["foreign"] == []  # the timed-out listing skips the clone


def test_list_keeps_the_usual_limit_for_a_regular_lock_file(w: RW, capsys) -> None:  # noqa: ANN001
    tree, admin = with_foreign_worktree(w, capsys)
    (admin / "locked").write_text("reason\n")
    spy = ListSpy()
    d = list_all(w, spy)
    assert spy.timeouts == [worktrees.LIST_TIMEOUT] == [60.0]
    assert str(tree) in [f["path"] for f in d["foreign"]]  # listed, not skipped
