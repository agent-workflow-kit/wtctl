"""A branch that is a symbolic ref never has its target deleted, moved or created (issue #138).

Real git throughout. Every ref wtctl deletes or creates in a clone is covered: ``remove`` (normal
and unplaced records), both create unwinds and create's branch creation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW, Spy, cli_spy
from tests.mirrorlib import GIT
from tests.removelib import RR
from tests.test_create import ok, refused
from tests.test_create_unplaced import covered, fast, made  # noqa: F401 - `fast` is a fixture
from tests.throwlib import TW
from wtctl import unwind, worktrees
from wtctl.gateway import Gateway, GitResult
from wtctl.hardgit import Git

UNSURE = "is a symbolic ref or could not be read"
# the ways ``git symbolic-ref`` can fail to answer: a broken ref, and a timeout
UNREADABLE = [GitResult(128, b"", b"fatal"), GitResult(1, b"", b"", timed_out=True)]


def unreadable(branch: str, result: GitResult) -> Spy:
    def before(sub: str, argv: list[str], kw: dict[str, Any]) -> GitResult | None:
        probe = sub == "symbolic-ref" and argv[-1] == f"refs/heads/{branch}"
        return result if probe else None

    return Spy(before=before)


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> RR:
    return RR(tmp_path, private_home)


def point(w: CW, branch: str, target: str) -> None:
    w.g(["symbolic-ref", f"refs/heads/{branch}", f"refs/heads/{target}"])


def symbolic_target(w: CW, branch: str) -> str:
    return w.g(["symbolic-ref", f"refs/heads/{branch}"])


def assert_kept(w: RR, d: dict[str, Any], target: str) -> None:
    assert d["branch_deleted"] is False and d["branch_kept_reason"] == "unpushed"
    assert any(UNSURE in x for x in d["warnings"]), d["warnings"]
    assert w.refs()[f"refs/heads/{target}"] == w.shas["c3"]
    assert symbolic_target(w, "work") == f"refs/heads/{target}"
    assert w.state_of() == "removed" and not w.wt.exists()


# -- remove ------------------------------------------------------------------------------------


@pytest.mark.parametrize("target", ["main", "local-b"])  # checked out in the clone, and not
def test_remove_keeps_a_symbolic_branch_and_its_target(w: RR, capsys, target: str) -> None:  # noqa: ANN001
    w.start(capsys)
    point(w, "work", target)
    assert_kept(w, w.removed(), target)


def test_remove_keeps_a_symlink_symbolic_branch_and_its_target(w: RR, capsys) -> None:  # noqa: ANN001
    w.start(capsys)
    ref = w.clone / ".git" / "refs" / "heads" / "work"
    ref.unlink()
    os.symlink("refs/heads/local-b", ref)
    d = w.removed()
    assert d["branch_deleted"] is False and ref.is_symlink()
    assert w.refs()["refs/heads/local-b"] == w.shas["c3"]


def test_a_branch_made_symbolic_after_planning_is_kept(w: RR, capsys) -> None:  # noqa: ANN001
    w.start(capsys)
    checks: list[int] = []

    def before(sub: str, argv: list[str], kw: dict[str, Any]) -> None:
        if sub == "symbolic-ref" and argv[-1] == "refs/heads/work":
            checks.append(1)
            if len(checks) == 2:  # the check made at deletion time
                point(w, "work", "local-b")

    w.git_runner = Spy(before=before)
    d = w.removed()
    assert d["branch_deleted"] is False and d["branch_kept_reason"] == "unpushed"
    assert w.refs()["refs/heads/local-b"] == w.shas["c3"]
    assert symbolic_target(w, "work") == "refs/heads/local-b"


def test_a_branch_made_symbolic_just_before_the_delete_never_loses_the_target(
    w: RR,
    capsys,  # noqa: ANN001
) -> None:
    """Past every check, ``--no-deref`` still keeps git off the target."""
    w.start(capsys)

    def before(sub: str, argv: list[str], kw: dict[str, Any]) -> None:
        if sub == "update-ref" and "-d" in argv:
            point(w, "work", "local-b")

    w.git_runner = Spy(before=before)
    w.removed()
    assert w.refs()["refs/heads/local-b"] == w.shas["c3"]


def test_an_ordinary_branch_is_still_deleted(w: RR, capsys) -> None:  # noqa: ANN001
    w.start(capsys)
    d = w.removed()
    assert d["branch_deleted"] is True and d["branch_kept_reason"] is None
    assert "refs/heads/work" not in w.refs()


def test_remove_of_an_unplaced_record_keeps_a_symbolic_branch_and_its_target(
    tmp_path: Path, private_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    t = TW(tmp_path, private_home).build()
    made(t, monkeypatch)
    [rec] = t.records()
    branch = rec["branch"]
    point(t, branch, "local-b")
    covered(monkeypatch)
    r = t.run("remove", rec["id"], "--yes", human=True)
    assert r.json()["error"]["code"] == "partial", (r.out, r.err)
    assert t.admin_entries() == []
    assert t.refs()["refs/heads/local-b"] == t.shas["c3"]
    assert symbolic_target(t, branch) == "refs/heads/local-b"


# -- create ------------------------------------------------------------------------------------


def test_create_unwind_keeps_a_symbolic_branch_and_its_target(w: RR, capsys) -> None:  # noqa: ANN001
    w.build()

    def before(sub: str, argv: list[str], kw: dict[str, Any]) -> Any:
        if sub == "worktree" and "add" in argv:
            point(w, "doomed", "local-b")
            return GitResult(1, b"", b"nope")
        return None

    r = cli_spy(w, Spy(before=before), "--branch", "doomed", "--base", "main", "--no-bootstrap")
    assert r.code == 12, (r.out, r.err)
    assert "doomed was left" in r.out + r.err
    assert w.refs()["refs/heads/local-b"] == w.shas["c3"]
    assert symbolic_target(w, "doomed") == "refs/heads/local-b"


def test_the_partial_create_unwind_keeps_a_symbolic_branch_and_its_target(w: RR) -> None:
    w.build()
    point(w, "doomed", "local-b")
    common = str(w.clone / ".git")
    out = unwind.Outcome(unwind.UNWOUND)
    rec = {"branch": "doomed", "common_dir": common, "created_branch": True}
    unwind._branch(Git(Gateway(), GIT, str(w.home)), rec, w.shas["c3"], {}, out)
    assert not out.branch_deleted and any("doomed was left" in n for n in out.notes)
    assert w.refs()["refs/heads/local-b"] == w.shas["c3"]
    assert symbolic_target(w, "doomed") == "refs/heads/local-b"


@pytest.mark.parametrize(
    "branch", ["dangling", "feature/remote-only"]
)  # a new branch and a remote-only one
def test_create_never_creates_through_a_dangling_symbolic_branch(
    w: RR,
    capsys,
    branch: str,  # noqa: ANN001
) -> None:
    w.build()
    point(w, branch, "not-there")
    err = refused(w.create(capsys, "--branch", branch), 12)
    assert UNSURE in err["message"]
    assert "refs/heads/not-there" not in w.refs()
    assert symbolic_target(w, branch) == "refs/heads/not-there"
    assert w.records() == [] and w.admin_entries() == []


def test_create_still_makes_an_ordinary_branch(w: RR, capsys) -> None:  # noqa: ANN001
    w.build()
    ok(w.create(capsys, "--branch", "plain", "--no-bootstrap"))
    assert w.refs()["refs/heads/plain"] == w.shas["c3"]


@pytest.mark.parametrize("state", ["dangling", "loop", "same_sha", "other_sha"])
def test_delete_created_branch_refuses_every_symbolic_ref(w: RR, state: str) -> None:
    w.build()
    target = {"dangling": "gone", "loop": "sym2", "same_sha": "local-b", "other_sha": "main"}[state]
    point(w, "sym", target)
    if state == "loop":
        point(w, "sym2", "sym")
    before = w.refs()
    sha = w.shas["c1"] if state == "other_sha" else w.shas["c3"]
    git = Git(Gateway(), GIT, str(w.home))
    assert worktrees.delete_created_branch(git, str(w.clone / ".git"), "sym", sha) is False
    assert w.refs() == before
    assert (w.clone / ".git" / "refs" / "heads" / "sym").is_file()


@pytest.mark.parametrize("result", UNREADABLE)
def test_remove_keeps_a_branch_that_cannot_be_read(w: RR, capsys, result: GitResult) -> None:  # noqa: ANN001
    w.start(capsys)
    w.git_runner = unreadable("work", result)
    d = w.removed()
    assert d["branch_deleted"] is False and d["branch_kept_reason"] == "unpushed"
    assert any(UNSURE in x for x in d["warnings"]), d["warnings"]
    assert w.refs()["refs/heads/work"] == w.shas["c3"]


@pytest.mark.parametrize("result", UNREADABLE)
def test_delete_created_branch_keeps_a_branch_that_cannot_be_read(w: RR, result: GitResult) -> None:
    w.build()
    git = Git(Gateway(git_runner=unreadable("local-b", result)), GIT, str(w.home))
    common = str(w.clone / ".git")
    assert worktrees.delete_created_branch(git, common, "local-b", w.shas["c3"]) is False
    assert w.refs()["refs/heads/local-b"] == w.shas["c3"]


# -- create refuses a symbolic branch while planning -------------------------------------------


@pytest.mark.parametrize("dry", [False, True])
@pytest.mark.parametrize(
    ("branch", "target"),
    [
        ("alias", "refs/heads/main"),  # checked out in the clone
        ("alias", "refs/tags/v1"),
        ("alias", "refs/heads/not-there"),  # an existing name's plan, dangling
        ("feature/remote-only", "refs/heads/not-there"),  # a track plan
    ],
)
def test_create_refuses_a_symbolic_branch_before_doing_anything(
    w: RR,
    capsys,  # noqa: ANN001
    branch: str,
    target: str,
    dry: bool,
) -> None:
    w.build()
    w.g(["tag", "v1", "main"])
    w.g(["symbolic-ref", f"refs/heads/{branch}", target])
    before = w.snapshot()
    spy = Spy()
    extra = ["--dry-run"] if dry else []
    r = cli_spy(w, spy, "--branch", branch, "--no-bootstrap", *extra)
    err = refused(r, 12)
    assert err["code"] == "create_failed" and UNSURE in err["message"]
    assert w.snapshot() == before and not w.root.exists()
    assert symbolic_target(w, branch) == target
    assert w.records() == [] and "update-ref" not in spy.subs()


def test_create_refuses_a_branch_that_cannot_be_read(w: RR) -> None:
    w.build()
    r = cli_spy(w, unreadable("local-b", UNREADABLE[0]), "--branch", "local-b", "--dry-run")
    assert UNSURE in refused(r, 12)["message"]


def test_create_checks_again_before_creating_the_ref(w: RR) -> None:
    w.build()
    checks: list[int] = []

    def before(sub: str, argv: list[str], kw: dict[str, Any]) -> None:
        if sub == "symbolic-ref" and argv[-1] == "refs/heads/late":
            checks.append(1)
            if len(checks) == 2:  # past planning, at the ref's creation
                point(w, "late", "not-there")

    r = cli_spy(w, Spy(before=before), "--branch", "late", "--base", "main", "--no-bootstrap")
    assert UNSURE in refused(r, 12)["message"]
    assert "refs/heads/not-there" not in w.refs()
    assert symbolic_target(w, "late") == "refs/heads/not-there"
    assert w.records() == [] and w.admin_entries() == []


def test_a_retry_still_returns_the_record_of_a_branch_made_symbolic(w: RR, capsys) -> None:  # noqa: ANN001
    w.build()
    argv = ("--name", "n", "--branch", "work", "--base", "main", "--holder", "h", "--no-bootstrap")
    first = ok(w.create(capsys, *argv))
    point(w, "work", "local-b")
    again = ok(w.create(capsys, *argv))
    assert again["reused"] is True and again["record"]["id"] == first["record"]["id"]


@pytest.mark.parametrize("target", ["not-there", "loop-back"])
def test_a_symbolic_template_branch_name_is_taken(
    w: RR,
    capsys,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    w.build()

    def fixed(self) -> str:  # noqa: ANN001
        self.reserve_id("wt-aaaaaaaa")
        return "wt-aaaaaaaa"

    monkeypatch.setattr("wtctl.state.State.allocate_id", fixed)
    point(w, "wt/aaaaaaaa", target)
    if target == "loop-back":
        point(w, target, "wt/aaaaaaaa")
    data = ok(w.create(capsys, "--no-bootstrap"))
    assert data["record"]["branch"] == "wt/aaaaaaaa-2"
    ref = w.clone / ".git" / "refs" / "heads" / "wt" / "aaaaaaaa"
    assert ref.read_text() == f"ref: refs/heads/{target}\n"  # untouched


def test_a_probe_timeout_does_not_try_the_next_template_name(w: RR) -> None:
    w.build()
    probes: list[str] = []

    def before(sub: str, argv: list[str], kw: dict[str, Any]) -> GitResult | None:
        if sub != "symbolic-ref" or not argv[-1].startswith("refs/heads/wt/"):
            return None
        probes.append(argv[-1])
        return UNREADABLE[1]

    r = cli_spy(w, Spy(before=before), "--no-bootstrap")
    assert UNSURE in refused(r, 12)["message"]
    assert len(probes) == 1 and w.records() == []
