"""``create`` at the main checkout's ``HEAD`` with a recorded merge target (docs/interface.md,
create-from-head): the recipe ``--here --ref <HEAD> --base <target>``, ``--from-head``, and the
warning for uncommitted work in the main checkout."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.adoptlib import foreign
from tests.createlib import CW
from tests.schemacheck import validate
from tests.test_no_remote import NR

DIRTY = "uncommitted"


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    world = CW(tmp_path, private_home).build()
    world.repo_cfg["local_mode"] = True
    return world


@pytest.fixture
def nr(tmp_path: Path, private_home: Path) -> NR:
    return NR(tmp_path, private_home).build()


def ahead(w: CW) -> str:
    """The clone on ``topic`` with one local commit that is on no other branch."""
    w.g(["checkout", "-q", "-b", "topic"])
    return w.commit("on-topic", w.clone)


def here(w: CW, capsys, monkeypatch, *argv: str):  # noqa: ANN001, ANN202
    monkeypatch.chdir(w.clone)
    return w.cli(capsys, "create", "--here", *argv)


def good(r) -> dict[str, Any]:  # noqa: ANN001
    assert r.code == 0, (r.out, r.err)
    validate("wtctl/cli/create.json", r.json())
    return r.json()


def usage(r, text: str) -> None:  # noqa: ANN001
    assert r.code == 2, (r.out, r.err)
    validate("wtctl/cli/error.json", r.json())
    assert r.json()["error"]["code"] == "usage"
    assert text in r.json()["error"]["message"]


def nothing_made(w: CW) -> None:
    assert w.records() == [] and w.admin_entries() == []


def dirty_warnings(data: dict[str, Any]) -> list[str]:
    return [m for m in data["warnings"] if DIRTY in m]


# -- the recipe through --here -------------------------------------------------------------------


@pytest.mark.parametrize("local_mode", [True, False])
def test_recipe_with_a_remote(w: CW, capsys, monkeypatch, local_mode: bool) -> None:  # noqa: ANN001
    w.repo_cfg["local_mode"] = local_mode
    head = ahead(w)
    main_tip = w.g(["rev-parse", "main"])
    r = here(w, capsys, monkeypatch, "--ref", head, "--base", "main")
    rec = good(r)["record"]
    assert (rec["base"], rec["base_sha"]) == ("refs/heads/main", main_tip)
    assert rec["head_at_create"] == head and rec["ref"] == head
    assert head != rec["base_sha"]
    assert (Path(rec["path"]) / "on-topic.txt").read_text() == "on-topic"


def test_recipe_without_a_remote(nr: NR, monkeypatch) -> None:  # noqa: ANN001
    nr.g(["checkout", "-q", "-b", "topic"], nr.solo)
    head = nr.commit("on-topic", nr.solo)
    monkeypatch.chdir(nr.solo)
    r = nr.run("create", "--here", "--ref", head, "--base", "main")
    rec = good(r)["record"]
    assert (rec["base"], rec["base_sha"]) == ("refs/heads/main", nr.solo_sha)
    assert rec["head_at_create"] == head
    nr.no_network()


def test_recipe_errors(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    head = ahead(w)
    r = here(w, capsys, monkeypatch, "--ref", head, "--base", "no-such")
    assert r.code == 12 and r.json()["error"]["code"] == "ref_not_found"
    r = here(w, capsys, monkeypatch, "--ref", "HEAD", "--base", "main")
    usage(r, "--ref must be a full 40-digit")
    r = here(w, capsys, monkeypatch, "--ref", "1" * 40, "--base", "main")
    assert r.code == 12 and r.json()["error"]["code"] == "ref_not_found"
    nothing_made(w)


# -- --from-head ---------------------------------------------------------------------------------


def test_from_head_on_a_checked_out_branch(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    head = ahead(w)
    data = good(here(w, capsys, monkeypatch, "--from-head"))
    rec = data["record"]
    assert (rec["base"], rec["base_sha"]) == ("refs/heads/topic", head)
    assert rec["head_at_create"] == head and rec["ref"] == head
    assert data["branch_action"] == "new"
    assert (Path(rec["path"]) / "on-topic.txt").exists()


def test_from_head_equals_the_recipe(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    head = ahead(w)
    a = good(here(w, capsys, monkeypatch, "--from-head", "--base", "main", "--name", "a"))
    b = good(here(w, capsys, monkeypatch, "--ref", head, "--base", "main", "--name", "b"))
    for k in ("base", "base_sha", "head_at_create", "ref"):
        assert a["record"][k] == b["record"][k]
    assert a["record"]["base"] == "refs/heads/main"  # an explicit --base wins over the branch


def test_from_head_with_repo(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    head = ahead(w)
    monkeypatch.chdir(w.tmp)
    rec = good(w.create(capsys, "--from-head"))["record"]
    assert (rec["base"], rec["head_at_create"]) == ("refs/heads/topic", head)


def test_from_head_without_a_remote(nr: NR, monkeypatch) -> None:  # noqa: ANN001
    nr.g(["checkout", "-q", "-b", "topic"], nr.solo)
    head = nr.commit("on-topic", nr.solo)
    monkeypatch.chdir(nr.solo)
    rec = good(nr.run("create", "--here", "--from-head"))["record"]
    assert (rec["base"], rec["base_sha"], rec["head_at_create"]) == ("refs/heads/topic", head, head)
    nr.no_network()


def test_from_head_detached(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    head = ahead(w)
    w.g(["checkout", "-q", "--detach"])
    usage(here(w, capsys, monkeypatch, "--from-head"), "--base")
    nothing_made(w)
    rec = good(here(w, capsys, monkeypatch, "--from-head", "--base", "main"))["record"]
    assert (rec["base"], rec["base_sha"]) == ("refs/heads/main", w.g(["rev-parse", "main"]))
    assert rec["head_at_create"] == head


def test_from_head_detached_dry_run_is_the_same_usage_error(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    ahead(w)
    w.g(["checkout", "-q", "--detach"])
    usage(here(w, capsys, monkeypatch, "--from-head", "--dry-run"), "--base")


def test_from_head_with_ref_or_throwaway_is_a_usage_error(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    head = ahead(w)
    usage(here(w, capsys, monkeypatch, "--from-head", "--ref", head), "--from-head")
    r = w.cli(capsys, "create", "--throwaway", "--repo", "x/y", "--ref", head, "--from-head")
    usage(r, "--from-head")
    nothing_made(w)


def test_from_head_from_a_recorded_worktree_stays_exit_2(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    made = good(w.create(capsys))["record"]
    monkeypatch.chdir(made["path"])
    r = w.cli(capsys, "create", "--here", "--from-head")
    assert r.code == 2, (r.out, r.err)
    assert len(w.records()) == 1


def test_from_head_reads_the_clone_not_a_foreign_linked_worktree(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    head = ahead(w)  # the clone is on topic
    f = foreign(w)  # a foreign worktree, on its own branch
    w.commit("elsewhere", f)
    monkeypatch.chdir(f)
    rec = good(w.cli(capsys, "create", "--here", "--from-head"))["record"]
    assert (rec["base"], rec["head_at_create"]) == ("refs/heads/topic", head)


def test_from_head_on_an_unborn_branch(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    w.g(["checkout", "-q", "--orphan", "fresh"])
    r = here(w, capsys, monkeypatch, "--from-head")
    assert r.code == 12 and r.json()["error"]["code"] == "ref_not_found"
    nothing_made(w)


def test_from_head_with_an_existing_branch_is_refused_as_with_ref(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    ahead(w)
    r = here(w, capsys, monkeypatch, "--from-head", "--branch", "local-b")
    assert r.code == 20 and "branch_exists" in r.out
    nothing_made(w)


def test_from_head_does_not_change_the_main_checkout(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    ahead(w)
    (w.clone / "on-topic.txt").write_text("edited")
    (w.clone / "new.txt").write_text("new")
    before = (w.g(["status", "--porcelain=v2"]), (w.clone / ".git" / "index").read_bytes())
    good(here(w, capsys, monkeypatch, "--from-head"))
    after = (w.g(["status", "--porcelain=v2"]), (w.clone / ".git" / "index").read_bytes())
    assert after == before
    assert (w.clone / "on-topic.txt").read_text() == "edited"


# -- the warning for uncommitted work ------------------------------------------------------------


@pytest.mark.parametrize("change", ["tracked", "untracked", "staged"])
@pytest.mark.parametrize("flags", [("--from-head",), ("--ref", "HEADSHA", "--base", "main")])
def test_a_dirty_main_tree_warns(w: CW, capsys, monkeypatch, change: str, flags) -> None:  # noqa: ANN001
    head = ahead(w)
    if change == "tracked":
        (w.clone / "on-topic.txt").write_text("edited")
    elif change == "untracked":
        (w.clone / "wip.txt").write_text("wip")
    else:
        (w.clone / "staged.txt").write_text("s")
        w.g(["add", "staged.txt"])
    argv = [head if f == "HEADSHA" else f for f in flags]
    data = good(here(w, capsys, monkeypatch, *argv))
    assert len(dirty_warnings(data)) == 1
    assert "not" in dirty_warnings(data)[0]
    # nothing was copied
    assert not (Path(data["record"]["path"]) / "wip.txt").exists()
    assert not (Path(data["record"]["path"]) / "staged.txt").exists()
    assert (Path(data["record"]["path"]) / "on-topic.txt").read_text() == "on-topic"


def test_a_dirty_main_tree_warns_in_a_dry_run(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    ahead(w)
    (w.clone / "wip.txt").write_text("wip")
    monkeypatch.chdir(w.clone)
    data = good(w.cli(capsys, "--dry-run", "create", "--here", "--from-head"))
    assert len(dirty_warnings(data)) == 1
    nothing_made(w)


def test_a_clean_or_ignored_only_main_tree_does_not_warn(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    ahead(w)
    assert dirty_warnings(good(here(w, capsys, monkeypatch, "--from-head", "--name", "a"))) == []
    (w.clone / ".gitignore").write_text("junk\n")
    w.g(["add", ".gitignore"])
    w.g(["commit", "-q", "-m", "ignore"])
    (w.clone / "junk").write_text("x")
    assert dirty_warnings(good(here(w, capsys, monkeypatch, "--from-head", "--name", "b"))) == []


def test_without_the_option_there_is_no_check(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    (w.clone / "wip.txt").write_text("wip")
    monkeypatch.chdir(w.clone)
    assert dirty_warnings(good(w.cli(capsys, "create", "--here"))) == []
    assert dirty_warnings(good(w.create(capsys, "--name", "other"))) == []


def test_a_dirty_main_tree_never_refuses_without_a_remote(nr: NR, monkeypatch) -> None:  # noqa: ANN001
    (nr.solo / "wip.txt").write_text("wip")
    monkeypatch.chdir(nr.solo)
    data = good(nr.run("create", "--here", "--from-head"))
    assert len(dirty_warnings(data)) == 1
    nr.no_network()
