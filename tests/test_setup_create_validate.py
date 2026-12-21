"""``create`` and ``validate`` with a setup declaration (issue #127): opt-in, user override, strict
parsing, env files tested against the commit, and nothing left behind by a refused create."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW, REPO
from tests.helpers import Run
from tests.schemacheck import validate as validate_schema
from tests.vectorlib import plain_git

DECL = {
    "version": 1,
    "variables": [{"name": "DB_NAME", "file": ".env.local", "identifier": {}}],
}


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    return CW(tmp_path, private_home).build()


def push_files(w: CW, files: dict[str, str]) -> str:
    """Commit ``files`` to the remote's main (the clone does not get the commit)."""
    for name, text in files.items():
        (w.work / name).parent.mkdir(parents=True, exist_ok=True)
        (w.work / name).write_text(text)
    w.g(["add", "-f", "."], w.work)
    w.g(["commit", "-q", "-m", "setup"], w.work)
    w.g(["push", "-q", str(w.remote), "main"], w.work)
    return w.g(["rev-parse", "HEAD"], w.work)


def opt_in(w: CW, **setup: Any) -> None:
    w.repo_cfg["setup"] = setup or {"enabled": True}


def cause(r: Run) -> str:
    err = r.json()["error"]
    assert err["code"] == "create_failed", err
    return err["details"]["cause"]


def assert_nothing_left(w: CW) -> None:
    assert w.count("records") == 0
    assert w.g(["branch", "--list", "wt/*"]) == ""
    wt = w.g(["worktree", "list", "--porcelain"])
    assert wt.count("worktree ") == 1
    assert not list(w.root.rglob("*.env*"))


# -- create ---------------------------------------------------------------------------------


def test_a_repo_that_is_not_opted_in_ignores_its_worktree_file(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_files(w, {".worktree": "garbage: [", ".gitignore": "x\n"})
    r = w.create(capsys, "--name", "plain")
    assert r.code == 0, r.out
    assert (Path(r.json()["record"]["path"]) / ".worktree").read_text() == "garbage: ["
    # setup.enabled: false is the same
    opt_in(w, enabled=False)
    assert w.create(capsys, "--name", "plain2").code == 0


def test_an_enabled_repo_with_a_valid_declaration_creates(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_files(w, {".worktree": json.dumps(DECL), ".gitignore": ".env.local\n"})
    opt_in(w)
    r = w.create(capsys, "--name", "ok")
    assert r.code == 0, r.out
    assert "setup" not in r.json()  # no values yet: TODO(#128)


def test_an_enabled_repo_whose_commit_has_no_file_behaves_as_not_opted_in(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    opt_in(w)
    assert w.create(capsys, "--name", "nofile").code == 0


@pytest.mark.parametrize(
    "text",
    [
        "version: 1\nvariables: [",
        json.dumps({**DECL, "unknown": 1}),
        json.dumps({"version": 1, "variables": [{**DECL["variables"][0], "file": "../x"}]}),
        "version: &a 1\n",
        "version: 1\nversion: 1\n",
    ],
    ids=["syntax", "unknown_key", "escaping_path", "anchor", "duplicate_key"],
)
def test_an_invalid_declaration_refuses_the_create_and_leaves_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    push_files(w, {".worktree": text, ".gitignore": ".env.local\n"})
    opt_in(w)
    r = w.create(capsys, "--name", "bad")
    assert r.code == 12
    assert cause(r) == "setup_declaration"
    assert_nothing_left(w)


def test_an_env_file_that_is_not_ignored_refuses_the_create(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_files(w, {".worktree": json.dumps(DECL), ".gitignore": "other\n"})
    opt_in(w)
    r = w.create(capsys, "--name", "noignore")
    assert r.code == 12 and cause(r) == "env_file"
    assert_nothing_left(w)


def test_a_negated_ignore_refuses_the_create(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    push_files(w, {".worktree": json.dumps(DECL), ".gitignore": ".env*\n!.env.local\n"})
    opt_in(w)
    r = w.create(capsys, "--name", "neg")
    assert r.code == 12 and cause(r) == "env_file"
    assert_nothing_left(w)


def test_the_user_declaration_is_used_whole_and_the_file_is_not_read(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_files(w, {".worktree": "garbage: [", ".gitignore": ".env.local\n"})
    opt_in(w, declaration=DECL)  # no enable needed
    r = w.create(capsys, "--name", "user")
    assert r.code == 0, r.out


def test_the_user_declarations_env_files_are_tested_by_create(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_files(w, {".gitignore": "other\n"})
    opt_in(w, declaration=DECL)
    r = w.create(capsys, "--name", "userbad")
    assert r.code == 12 and cause(r) == "env_file"
    assert_nothing_left(w)


def test_other_commands_do_not_test_the_user_declarations_env_files(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_files(w, {".gitignore": "other\n"})
    opt_in(w, declaration=DECL)
    assert w.cli(capsys, "list").code == 0


def test_a_missing_base_commit_is_transferred_before_the_declaration_is_read(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = push_files(w, {".worktree": json.dumps(DECL), ".gitignore": ".env.local\n"})
    opt_in(w)
    assert w.create(capsys, "--name", "xfer").code == 0
    assert w.g(["cat-file", "-t", sha]) == "commit"


def test_dry_run_transfers_nothing_and_warns_that_the_declaration_was_not_checked(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    sha = push_files(w, {".worktree": "garbage: [", ".gitignore": "x\n"})
    opt_in(w)
    r = w.create(capsys, "--name", "dry", "--dry-run")
    assert r.code == 0, r.out
    assert "declaration was not checked" in r.out + r.err
    missing = plain_git(["cat-file", "-e", sha], cwd=w.clone, home=w.home)
    assert missing.returncode != 0


def test_dry_run_checks_a_commit_the_clone_has(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    w.g(["checkout", "-q", "-b", "local-only"])
    (w.clone / ".worktree").write_text("garbage: [")
    w.g(["add", "-f", "."])
    w.g(["commit", "-q", "-m", "x"])
    opt_in(w)
    r = w.create(capsys, "--name", "drylocal", "--branch", "local-only", "--dry-run")
    # local-only is checked out in the clone: the create refuses before the declaration matters
    assert r.code != 0
    w.g(["checkout", "-q", "main"])
    r = w.create(capsys, "--name", "drylocal", "--branch", "local-only", "--dry-run")
    assert r.code == 12 and cause(r) == "setup_declaration"


# -- validate -------------------------------------------------------------------------------


def validate_cfg(w: CW, capsys: pytest.CaptureFixture[str]) -> Run:
    (w.root).mkdir(exist_ok=True)
    return w.cli(capsys, "validate")


def commit_in_clone(w: CW, files: dict[str, str]) -> None:
    for name, text in files.items():
        (w.clone / name).write_text(text)
    w.g(["add", "-f", "."])
    w.g(["commit", "-q", "-m", "setup"])


def test_validate_checks_the_declaration_against_the_clones_head(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_in_clone(w, {".worktree": json.dumps(DECL), ".gitignore": ".env.local\n"})
    opt_in(w)
    r = validate_cfg(w, capsys)
    assert r.code == 0, r.out
    validate_schema("wtctl/cli/validate.json", r.json())
    assert r.json()["warnings"] == []


@pytest.mark.parametrize(
    ("files", "needle"),
    [
        ({".worktree": "version: 1\nvariables: ["}, "setup"),
        ({".worktree": json.dumps(DECL), ".gitignore": "other\n"}, ".env.local"),
        ({".worktree": json.dumps(DECL)}, ".env.local"),
    ],
    ids=["syntax", "not_ignored", "no_gitignore"],
)
def test_validate_rejects_a_bad_declaration_or_env_file(
    w: CW, capsys: pytest.CaptureFixture[str], files: dict[str, str], needle: str
) -> None:
    commit_in_clone(w, files)
    opt_in(w)
    r = validate_cfg(w, capsys)
    assert r.code == 2
    err = r.json()["error"]
    assert err["code"] == "config_invalid" and needle in err["message"]
    assert not list((w.home / ".local" / "state" / "wtctl" / "tmp").iterdir())


def test_validate_uses_head_not_the_working_tree(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    commit_in_clone(w, {".worktree": json.dumps(DECL), ".gitignore": ".env.local\n"})
    (w.clone / ".gitignore").write_text("other\n")  # uncommitted: does not count
    opt_in(w)
    assert validate_cfg(w, capsys).code == 0


def test_validate_does_not_look_at_a_repo_that_is_not_opted_in(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_in_clone(w, {".worktree": "garbage: ["})
    r = validate_cfg(w, capsys)
    assert r.code == 0 and r.json()["warnings"] == []
    assert not (w.home / ".local" / "state" / "wtctl" / "tmp").exists()


def test_validate_warns_when_an_opted_in_repo_has_no_clone(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    del w.repo_cfg["clone"]
    opt_in(w)
    r = validate_cfg(w, capsys)
    assert r.code == 0, r.out
    [warning] = r.json()["warnings"]
    assert warning["code"] == "setup_not_checked" and REPO in warning["key"]


def test_validate_warns_when_the_clone_cannot_be_read(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    w.repo_cfg["clone"] = str(tmp_path / "missing")
    opt_in(w)
    r = validate_cfg(w, capsys)
    assert r.code == 0, r.out
    assert [x["code"] for x in r.json()["warnings"]] == ["setup_not_checked"]


def test_validate_with_a_user_declaration_ignores_the_file(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    commit_in_clone(w, {".worktree": "garbage: [", ".gitignore": ".env.local\n"})
    opt_in(w, declaration=DECL)
    assert validate_cfg(w, capsys).code == 0
