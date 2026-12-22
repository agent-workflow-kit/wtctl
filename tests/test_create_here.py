"""``create --here`` (docs/interface.md, create): the repo is named by the current directory, by
reading files only, and the worktree is only ever made in the clone the caller stands in."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.adoptlib import REPO2, foreign, second_clone
from tests.createlib import CW, REPO
from tests.helpers import run_cli
from tests.schemacheck import validate
from tests.test_no_remote import LOCAL, NR


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    return CW(tmp_path, private_home).build()


def here_create(w: CW, capsys, *argv: str, **kw):  # noqa: ANN001, ANN002, ANN003
    return w.cli(capsys, "create", "--here", *argv, **kw)


def err(r, code: int, kind: str | None = None) -> dict:  # noqa: ANN001
    assert r.code == code, (r.out, r.err)
    validate("wtctl/cli/error.json", r.json())
    e = r.json()["error"]
    if kind:
        assert e["code"] == kind
    return e


def no_worktrees(w: CW) -> None:
    assert w.records() == [] and w.admin_entries() == []


# -- the plain cases ---------------------------------------------------------------------------


def test_from_the_main_checkout(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.chdir(w.clone)
    r = here_create(w, capsys)
    assert r.code == 0, (r.out, r.err)
    validate("wtctl/cli/create.json", r.json())
    assert r.json()["record"]["repo"] == REPO
    assert r.json()["record"]["clone_path"] == str(w.clone.resolve())


def test_from_a_subdirectory(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    sub = w.clone / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    r = here_create(w, capsys)
    assert r.code == 0, (r.out, r.err)
    assert r.json()["record"]["repo"] == REPO


def test_same_result_as_repo(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.chdir(w.clone)
    a = here_create(w, capsys, "--name", "one").json()["record"]
    b = w.create(capsys, "--name", "two").json()["record"]
    for k in ("repo", "clone_path", "common_dir", "common_id", "fetch_url", "remote", "base"):
        assert a[k] == b[k]


def test_dry_run_writes_nothing(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.chdir(w.clone)
    r = w.cli(capsys, "--dry-run", "create", "--here")
    assert r.code == 0, (r.out, r.err)
    no_worktrees(w)


def test_unconfigured_repo_found_by_origin_url(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    # no config entry names this clone: the id comes from its origin remote (as adopt)
    w.g(["remote", "set-url", "origin", "https://example.test/org/repo.git"])
    w.repo_cfg = {"clone_url": "https://example.test/org/repo.git"}
    w.top["search_roots"] = [str(w.tmp)]
    w.top["search_depth"] = 2
    monkeypatch.chdir(w.clone)
    r = here_create(w, capsys, "--no-bootstrap")
    # the id was found (not "no usable origin"); the configured clone is another one: exit 12
    err(r, 12, "fetch_failed")
    assert not (w.tmp / "clone2").exists()


def test_recorded_clone_gives_the_id(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    # discovery records the clone in state.db; a config without the clone path still finds it
    w.repo_cfg = {"clone_url": str(w.remote)}
    w.top["search_roots"] = [str(w.tmp)]
    w.top["search_depth"] = 2
    assert w.create(capsys).code == 0
    monkeypatch.chdir(w.clone)
    r = here_create(w, capsys, "--name", "again")
    assert r.code == 0, (r.out, r.err)
    assert r.json()["record"]["repo"] == REPO


def test_foreign_linked_worktree_of_the_clone_is_fine(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    f = foreign(w)
    monkeypatch.chdir(f)
    r = here_create(w, capsys)
    assert r.code == 0, (r.out, r.err)
    assert r.json()["record"]["clone_path"] == str(w.clone.resolve())


def test_symlinked_cwd_is_resolved(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    link = tmp_path / "link"
    link.symlink_to(w.clone)
    monkeypatch.chdir(link)
    r = here_create(w, capsys)
    assert r.code == 0, (r.out, r.err)
    assert r.json()["record"]["clone_path"] == str(w.clone.resolve())


# -- usage -------------------------------------------------------------------------------------


def test_here_with_repo_or_throwaway_is_usage(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    monkeypatch.chdir(w.clone)
    for extra in (["--repo", REPO], ["--throwaway", "--ref", "0" * 40], ["--throwaway"]):
        err(here_create(w, capsys, *extra), 2, "usage")
    no_worktrees(w)


def test_neither_repo_nor_here_is_usage(w: CW, capsys) -> None:  # noqa: ANN001
    err(w.cli(capsys, "create"), 2, "usage")
    err(w.cli(capsys, "create", "--throwaway", "--ref", "0" * 40), 2, "usage")


def test_inside_a_wtctl_worktree_is_usage(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    rec = w.create(capsys).json()["record"]
    for sub in ("", "sub"):
        d = Path(rec["path"]) / sub
        d.mkdir(exist_ok=True)
        monkeypatch.chdir(d)
        err(here_create(w, capsys, "--name", "x"), 2, "usage")
    assert len(w.records()) == 1


def test_inside_an_adopted_worktree_is_usage(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    f = foreign(w)
    assert w.cli(capsys, "adopt", str(f), "--repo", REPO).code == 0
    monkeypatch.chdir(f)
    err(here_create(w, capsys), 2, "usage")


def test_inside_the_throwaway_root_is_usage(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    t = Path(w.root) / "throwaway" / "x" / "y"
    t.mkdir(parents=True)
    monkeypatch.chdir(t)
    err(here_create(w, capsys), 2, "usage")


# -- no repo, another clone, several ids ---------------------------------------------------------


def test_no_repo_is_not_found(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    d = tmp_path / "plain"
    d.mkdir()
    monkeypatch.chdir(d)
    err(here_create(w, capsys), 10, "not_found")


def test_unknown_clone_without_origin_is_not_found(
    w: CW, capsys, monkeypatch, tmp_path: Path
) -> None:  # noqa: ANN001
    d = tmp_path / "other"
    d.mkdir()
    w.g(["init", "-q", "-b", "main"], d)
    monkeypatch.chdir(d)
    err(here_create(w, capsys), 10, "not_found")
    no_worktrees(w)


def test_another_clone_of_the_same_id_is_remote_mismatch(
    w: CW, capsys, monkeypatch, tmp_path: Path
) -> None:  # noqa: ANN001
    # a second clone of the same remote, not the configured one: its id derives from origin, and
    # normal resolution picks the configured clone, so nothing is created anywhere
    other = tmp_path / "other"
    w.g(["clone", "-q", str(w.remote), str(other)], tmp_path)
    w.g(["remote", "set-url", "origin", "https://example.test/org/repo.git"], other)
    w.repo_cfg = {**w.repo_cfg, "clone_url": "https://example.test/org/repo.git"}
    monkeypatch.chdir(other)
    e = err(here_create(w, capsys), 12, "remote_mismatch")
    assert "never substitutes" in e["message"] or "clone" in e["message"]
    no_worktrees(w)
    assert not (other / ".git" / "worktrees").exists()


def test_two_configured_ids_for_one_clone_is_ambiguous(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    cfg = {**w.top, "repos": {REPO: w.repo_cfg, "example.test/org/alias": dict(w.repo_cfg)}}
    path = w.tmp / "two.yaml"
    path.write_text(json.dumps(cfg))
    monkeypatch.chdir(w.clone)
    r = run_cli(capsys, "--config", str(path), "--json", "--actor", "auto:t", "create", "--here")
    e = err(r, 21, "ambiguous")
    assert [c["path"] for c in e["candidates"]] == [str(w.clone)] * 2
    assert REPO in e["message"] and "example.test/org/alias" in e["message"]
    no_worktrees(w)


def test_second_configured_clone_is_chosen_by_directory(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    clone2, cfg = second_clone(w)
    monkeypatch.chdir(clone2)
    r = run_cli(capsys, "--config", cfg, "--json", "--actor", "auto:t", "create", "--here")
    assert r.code == 0, (r.out, r.err)
    assert r.json()["record"]["repo"] == REPO2
    assert r.json()["record"]["clone_path"] == str(clone2.resolve())


# -- hostile layouts -----------------------------------------------------------------------------


def test_nested_repo_uses_the_nearest_git(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    inner = w.clone / "vendor" / "inner"
    inner.mkdir(parents=True)
    w.g(["init", "-q", "-b", "main"], inner)
    monkeypatch.chdir(inner)
    # the inner repository is not the configured clone and has no id: the outer one never stands in
    err(here_create(w, capsys), 10, "not_found")
    no_worktrees(w)


def test_dotgit_symlink_stops_the_search(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    d = w.clone / "trick"
    d.mkdir()
    (d / ".git").symlink_to(w.clone / ".git")
    monkeypatch.chdir(d)
    err(here_create(w, capsys), 10, "not_found")
    no_worktrees(w)


def test_dotgit_file_pointing_at_the_clone_without_back_pointer(
    w: CW, capsys, monkeypatch, tmp_path: Path
) -> None:  # noqa: ANN001
    # a planted worktree whose admin entry does not point back (here: a made-up entry)
    f = foreign(w, "real")
    before = w.admin_entries()
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / ".git").write_text(f"gitdir: {w.clone.resolve()}/.git/worktrees/real\n")
    monkeypatch.chdir(fake)
    err(here_create(w, capsys), 10, "not_found")
    assert f.exists() and w.records() == [] and w.admin_entries() == before


def test_dotgit_file_with_garbage(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    for body in (
        b"",
        b"gitdir: /nonexistent\n",
        b"x" * 10000,
        b"gitdir: \xff\xfe\n",
        b"gitdir: a\nb\n",
    ):
        d = w.clone / f"g{len(body)}"
        d.mkdir(exist_ok=True)
        (d / ".git").write_bytes(body)
        monkeypatch.chdir(d)
        err(here_create(w, capsys), 10, "not_found")
    no_worktrees(w)
    assert not (w.clone / ".git" / "worktrees").exists()


def test_dotgit_directory_that_is_not_a_repo(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    d = w.clone / "trick"
    (d / ".git").mkdir(parents=True)
    monkeypatch.chdir(d)
    err(here_create(w, capsys), 10, "not_found")
    no_worktrees(w)
    assert not (w.clone / ".git" / "worktrees").exists()


def test_moved_clone_is_not_substituted(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    moved = tmp_path / "moved"
    os.rename(w.clone, moved)
    # the config still names the old path (gone) and a fresh clone stands there
    w.g(["clone", "-q", str(w.remote), str(w.clone)], tmp_path)
    monkeypatch.chdir(moved)
    r = here_create(w, capsys)
    err(r, 12, "remote_mismatch")
    assert not (w.clone / ".git" / "worktrees").exists()
    assert not (moved / ".git" / "worktrees").exists()


@pytest.mark.skipif(not os.path.exists("/proc"), reason="needs a case-insensitive probe")
def test_identity_not_spelling_decides(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    # a bind-free stand-in for a case-insensitive file system: a hard-to-spell path through links
    a = tmp_path / "a"
    a.symlink_to(w.clone)
    b = tmp_path / "b"
    b.symlink_to(a)
    monkeypatch.chdir(b)
    r = here_create(w, capsys)
    assert r.code == 0, (r.out, r.err)


# -- no remote -----------------------------------------------------------------------------------


@pytest.fixture
def nr(tmp_path: Path, private_home: Path) -> NR:
    return NR(tmp_path, private_home).build()


def test_no_remote_repo_from_main_and_subdirectory(nr: NR, monkeypatch) -> None:  # noqa: ANN001
    sub = nr.solo / "deep"
    sub.mkdir()
    for d in (nr.solo, sub):
        monkeypatch.chdir(d)
        r = nr.run("create", "--here", "--name", f"n{d.name}")
        assert r.code == 0, (r.out, r.err)
        assert r.json()["record"]["repo"] == LOCAL
        assert r.json()["record"]["fetch_url"] is None
    nr.no_network()


# -- round 1 fixes -------------------------------------------------------------------------------


def test_auto_clone_never_clones_for_here(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    other = tmp_path / "other"
    w.g(["clone", "-q", str(w.remote), str(other)], tmp_path)
    w.g(["remote", "set-url", "origin", "https://example.test/org/repo.git"], other)
    missing = tmp_path / "missing"
    w.repo_cfg = {"clone": str(missing), "clone_url": str(w.remote), "auto_clone": True}
    monkeypatch.chdir(other)
    for argv in (["create", "--here"], ["--dry-run", "create", "--here"]):
        r = w.cli(capsys, *argv)
        assert r.code in (10, 12), (r.out, r.err)
    assert not missing.exists()
    no_worktrees(w)


def test_forged_gitdir_without_commondir_is_refused(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    d = w.tmp / "elsewhere"
    d.mkdir()
    (d / ".git").write_text(f"gitdir: {w.clone.resolve()}/.git\n")
    monkeypatch.chdir(d)
    err(here_create(w, capsys), 10, "not_found")
    no_worktrees(w)
    assert not (w.clone / ".git" / "worktrees").exists()


def test_separate_git_dir_clone_is_identified(w: CW, capsys, monkeypatch, tmp_path: Path) -> None:  # noqa: ANN001
    from wtctl import here

    sep = tmp_path / "sep"
    gd = tmp_path / "sep.git"
    w.g(["clone", "-q", "--separate-git-dir", str(gd), str(w.remote), str(sep)], tmp_path)
    assert (sep / ".git").is_file()
    # the clone's common dir is resolved through the `.git` file, for the configured-clone
    # comparison as for the current directory
    assert here.clone_common(str(sep)) == str(gd.resolve())
    assert here._find(str(sep.resolve())).common == str(gd.resolve())
    # clone resolution itself only uses a clone with a `.git` directory: nothing is created
    w.repo_cfg = {**w.repo_cfg, "clone": str(sep)}
    monkeypatch.chdir(sep)
    err(here_create(w, capsys), 12, "remote_mismatch")
    no_worktrees(w)


def test_submodule_and_separate_git_dir_are_found(w: CW, tmp_path: Path) -> None:
    from wtctl import here

    parent = tmp_path / "parent"
    parent.mkdir()
    w.g(["init", "-q", "-b", "main"], parent)
    add = ["-c", "protocol.file.allow=always", "submodule", "add", "-q", str(w.remote), "sub"]
    w.g(add, parent)
    found = here._find(str((parent / "sub").resolve()))
    assert found.top == str((parent / "sub").resolve())
    assert found.common == str((parent / ".git" / "modules" / "sub").resolve())


def test_bare_repo_nested_under_a_clone_is_refused(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    bare = w.clone / "nested.git"
    w.g(["init", "-q", "--bare", str(bare)], w.tmp)
    for d in (bare, bare / "refs"):
        monkeypatch.chdir(d)
        err(here_create(w, capsys), 10, "not_found")
    no_worktrees(w)


def test_inside_the_dotgit_directory_is_refused(w: CW, capsys, monkeypatch) -> None:  # noqa: ANN001
    for d in (w.clone / ".git", w.clone / ".git" / "refs"):
        monkeypatch.chdir(d)
        err(here_create(w, capsys), 10, "not_found")
    no_worktrees(w)


def test_working_tree_with_git_directory_lookalike_files_is_found(w: CW) -> None:
    # a tracked `HEAD` file with `objects/` and `refs/` directories at the root of a working tree
    # (it has a `.git` entry) is not a git directory
    (w.clone / "HEAD").write_text("ref: refs/heads/main\n")
    (w.clone / "objects").mkdir()
    (w.clone / "refs").mkdir()
    from wtctl import here

    found = here._find(str(w.clone.resolve()))
    assert found.top == str(w.clone.resolve())
