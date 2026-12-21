"""``create`` in local mode: the base is the clone's local branch (docs/interface.md, Create in
local mode), against real git and no network."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW
from tests.helpers import Run
from tests.schemacheck import validate

MISSING = "create or update the local branch"


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    world = CW(tmp_path, private_home).build()
    world.repo_cfg["local_mode"] = True
    return world


def ok(r: Run) -> dict[str, Any]:
    assert r.code == 0, (r.out, r.err)
    data = r.json()
    validate("wtctl/cli/create.json", data)
    return data["record"]


def not_found(w: CW, r: Run, before: dict[str, Any]) -> str:
    """``r`` is exit 12 ``ref_not_found`` and left the clone and the state as they were."""
    assert r.code == 12, (r.out, r.err)
    validate("wtctl/cli/error.json", r.json())
    error = r.json()["error"]
    assert error["code"] == "ref_not_found"
    assert w.count("records") == 0
    assert w.snapshot() == before
    return error["message"]


def local_commit(w: CW, branch: str, name: str) -> str:
    """A commit on the clone's local ``branch`` that is never pushed."""
    w.g(["checkout", "-q", branch])
    sha = w.commit(name, w.clone)
    w.g(["checkout", "-q", "main"])
    return sha


def symbolic(w: CW, branch: str, target: str = "refs/heads/local-b") -> None:
    w.g(["symbolic-ref", f"refs/heads/{branch}", target])


# -- the base is the local branch --------------------------------------------------------------


def test_work_merged_locally_is_in_the_next_worktree(w: CW, capsys) -> None:  # noqa: ANN001
    first = ok(w.create(capsys))
    wt = Path(first["path"])
    merged = w.commit("merged", wt)
    w.g(["merge", "-q", "--no-ff", "-m", "merge", first["branch"]])
    tip = w.g(["rev-parse", "main"])

    second = ok(w.create(capsys))
    assert second["base"] == "refs/heads/main" and second["base_sha"] == tip
    assert second["head_at_create"] == tip
    assert (Path(second["path"]) / "merged.txt").read_text() == "merged"
    w.g(["merge-base", "--is-ancestor", merged, "HEAD"], Path(second["path"]))


@pytest.mark.parametrize("local_mode", [True, False])
def test_local_mode_takes_the_local_tip_over_the_remote_one(
    w: CW, capsys, local_mode: bool
) -> None:  # noqa: ANN001
    w.repo_cfg["local_mode"] = local_mode
    remote_tip = w.advance_remote()
    rec = ok(w.create(capsys))
    assert rec["base_sha"] == (w.shas["c3"] if local_mode else remote_tip)
    assert rec["head_at_create"] == rec["base_sha"]


@pytest.mark.parametrize("flags", [(), ("--detach",)])
def test_the_local_base_wins_when_it_is_ahead(w: CW, capsys, flags) -> None:  # noqa: ANN001
    tip = local_commit(w, "main", "unpushed")
    rec = ok(w.create(capsys, *flags))
    assert (rec["base"], rec["base_sha"], rec["head_at_create"]) == ("refs/heads/main", tip, tip)


def test_base_names_a_branch_that_exists_only_locally(w: CW, capsys) -> None:  # noqa: ANN001
    w.g(["branch", "topic/ünï", "main"])
    tip = local_commit(w, "topic/ünï", "only-here")
    rec = ok(w.create(capsys, "--base", "topic/ünï"))
    assert (rec["base"], rec["base_sha"]) == ("refs/heads/topic/ünï", tip)


def test_a_configured_base_is_local(w: CW, capsys) -> None:  # noqa: ANN001
    w.repo_cfg["base"] = "local-b"
    tip = local_commit(w, "local-b", "b1")
    rec = ok(w.create(capsys))
    assert (rec["base"], rec["base_sha"]) == ("refs/heads/local-b", tip)


def test_the_mirror_is_still_refreshed(w: CW, capsys) -> None:  # noqa: ANN001
    w.repo_cfg["clone_url"] = str(w.remote)
    ok(w.create(capsys))
    w.remote.rename(w.tmp / "gone.git")
    r = w.create(capsys)
    assert r.code == 12, (r.out, r.err)
    assert r.json()["error"]["code"] == "fetch_failed"


# -- a base that cannot be used ----------------------------------------------------------------


@pytest.mark.parametrize("flags", [(), ("--detach",), ("--dry-run",)])
def test_a_missing_local_base_never_falls_back_to_the_remote(w: CW, capsys, flags) -> None:  # noqa: ANN001
    before = w.snapshot()
    r = w.create(capsys, "--base", "feature/remote-only", *flags)
    assert MISSING in not_found(w, r, before)


def test_a_missing_default_branch(w: CW, capsys) -> None:  # noqa: ANN001
    w.g(["checkout", "-q", "local-b"])
    w.g(["branch", "-q", "-D", "main"])
    before = w.snapshot()
    assert MISSING in not_found(w, w.create(capsys), before)


@pytest.mark.parametrize(
    "base",
    ["origin/main", "Main", "refs/heads/main", "main~1", "main^{commit}", "no-such", "x" * 200],
)
def test_only_an_exact_local_branch_name_is_a_base(w: CW, capsys, base: str) -> None:  # noqa: ANN001
    w.repo_cfg["base"] = base
    before = w.snapshot()
    assert MISSING in not_found(w, w.create(capsys), before)


@pytest.mark.parametrize("target", ["refs/heads/main", "refs/heads/local-b", "refs/heads/none"])
@pytest.mark.parametrize("flags", [(), ("--detach",), ("--dry-run",)])
def test_a_symbolic_base_is_refused(w: CW, capsys, target: str, flags) -> None:  # noqa: ANN001
    symbolic(w, "alias", target)
    before = w.snapshot()
    r = w.create(capsys, "--base", "alias", *flags)
    assert MISSING in not_found(w, r, before)


def test_a_symbolic_base_is_not_refused_with_local_mode_off(w: CW, capsys) -> None:  # noqa: ANN001
    w.repo_cfg["local_mode"] = False
    symbolic(w, "alias")
    assert ok(w.create(capsys, "--base", "alias"))["base"] == "refs/heads/alias"


def test_a_base_that_is_not_a_commit(w: CW, capsys) -> None:  # noqa: ANN001
    tree = w.g(["rev-parse", "main^{tree}"])
    (w.clone / ".git" / "refs" / "heads" / "treeish").write_text(tree + "\n")
    r = w.create(capsys, "--base", "treeish")
    assert r.code == 12, (r.out, r.err)
    assert r.json()["error"]["code"] in ("ref_not_found", "create_failed")
    assert w.count("records") == 0


# -- --ref --------------------------------------------------------------------------------------


@pytest.mark.parametrize("flags", [(), ("--detach",)])
def test_ref_without_base_records_the_local_base(w: CW, capsys, flags) -> None:  # noqa: ANN001
    tip = local_commit(w, "main", "unpushed")
    rec = ok(w.create(capsys, "--ref", w.shas["c1"], *flags))
    assert (rec["base"], rec["base_sha"]) == ("refs/heads/main", tip)
    assert rec["head_at_create"] == w.shas["c1"] and rec["ref"] == w.shas["c1"]


@pytest.mark.parametrize("flags", [(), ("--detach",)])
def test_ref_without_base_records_nothing_with_local_mode_off(w: CW, capsys, flags) -> None:  # noqa: ANN001
    w.repo_cfg["local_mode"] = False
    rec = ok(w.create(capsys, "--ref", w.shas["c1"], *flags))
    assert (rec["base"], rec["base_sha"]) == (None, None)


@pytest.mark.parametrize("problem", ["missing", "symbolic"])
@pytest.mark.parametrize("flags", [(), ("--detach",)])
def test_ref_with_no_usable_base_records_null(w: CW, capsys, problem: str, flags) -> None:  # noqa: ANN001
    if problem == "symbolic":
        symbolic(w, "alias")
    w.repo_cfg["base"] = "alias"
    rec = ok(w.create(capsys, "--ref", w.shas["c1"], *flags))
    assert (rec["base"], rec["base_sha"]) == (None, None)
    assert rec["head_at_create"] == w.shas["c1"]


def test_ref_with_no_known_default_branch_records_null(w: CW, capsys) -> None:  # noqa: ANN001
    w.g(["symbolic-ref", "HEAD", "refs/heads/nothing"], w.remote)
    before = w.snapshot()
    assert "no known default branch" in not_found(w, w.create(capsys), before)
    assert ok(w.create(capsys, "--ref", w.shas["c1"]))["base"] is None


def test_ref_with_the_default_branch_missing_locally_records_null(w: CW, capsys) -> None:  # noqa: ANN001
    w.g(["checkout", "-q", "local-b"])
    w.g(["branch", "-q", "-D", "main"])
    assert ok(w.create(capsys, "--ref", w.shas["c1"]))["base"] is None


def test_ref_with_an_explicit_missing_base_fails(w: CW, capsys) -> None:  # noqa: ANN001
    before = w.snapshot()
    r = w.create(capsys, "--ref", w.shas["c1"], "--base", "feature/remote-only")
    assert MISSING in not_found(w, r, before)


# -- existing and track branches ----------------------------------------------------------------


@pytest.mark.parametrize("branch", ["local-b", "feature/remote-only"])
def test_existing_and_track_branches_record_no_base(w: CW, capsys, branch: str) -> None:  # noqa: ANN001
    w.repo_cfg["base"] = "main"
    rec = ok(w.create(capsys, "--branch", branch))
    assert (rec["base"], rec["base_sha"]) == (None, None)


def test_an_existing_branch_needs_no_base(w: CW, capsys) -> None:  # noqa: ANN001
    w.repo_cfg["base"] = "no-such"
    assert ok(w.create(capsys, "--branch", "local-b"))["base"] is None
