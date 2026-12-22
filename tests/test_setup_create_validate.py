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
    world = CW(tmp_path, private_home).build()
    # the main checkout states every listed name (#128): values come from outside this file's
    # declarations' ranges
    (world.clone / ".env.local").write_text("DB_NAME=app\n")
    with (world.clone / ".git" / "info" / "exclude").open("a") as f:  # `git add .` skips it
        f.write(".env.local\n")
    return world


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
    w.g(["add", "-f", *files])  # not the main checkout's own (untracked) env file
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


# -- a check-ignore failure, local mode with the declaration, a moved branch --------------------


def _break_check_ignore(monkeypatch: pytest.MonkeyPatch) -> None:
    from wtctl.gateway import GitResult
    from wtctl.hardgit import Git

    real = Git.run

    def run(self: Git, args: Any, **kw: Any) -> Any:
        if args[0] == "check-ignore":
            return GitResult(128, b"", b"fatal: broken")
        return real(self, args, **kw)

    monkeypatch.setattr(Git, "run", run)


def test_a_check_ignore_failure_refuses_the_create_with_the_env_file_cause(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    push_files(w, {".worktree": json.dumps(DECL), ".gitignore": ".env.local\n"})
    opt_in(w)
    _break_check_ignore(monkeypatch)
    r = w.create(capsys, "--name", "brokenignore")
    assert r.code == 12 and cause(r) == "env_file"
    assert_nothing_left(w)


def test_a_check_ignore_failure_is_a_validate_error_not_a_warning(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    commit_in_clone(w, {".worktree": json.dumps(DECL), ".gitignore": ".env.local\n"})
    opt_in(w)
    _break_check_ignore(monkeypatch)
    r = validate_cfg(w, capsys)
    assert r.code == 2
    assert r.json()["error"]["code"] == "config_invalid"


def test_local_mode_reads_the_declaration_of_a_local_only_base_commit(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    """The declaration comes from the commit the worktree starts at: with local mode that is a
    commit the remote never had, and a bad ``.gitignore`` in it refuses the create."""
    w.repo_cfg["local_mode"] = True
    opt_in(w)
    commit_in_clone(w, {".worktree": json.dumps(DECL), ".gitignore": "other\n"})
    r = w.create(capsys, "--name", "localbad")
    assert r.code == 12 and cause(r) == "env_file", r.out
    assert_nothing_left(w)
    commit_in_clone(w, {".gitignore": ".env.local\n"})
    r = w.create(capsys, "--name", "localgood")
    assert r.code == 0, r.out


def test_a_branch_that_moved_after_the_declaration_was_read_fails_the_create_and_unwinds(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl.commands.create import Creator

    real = Creator._load_setup
    moved_to = w.g(["rev-parse", "local-b~1"])
    assert moved_to != w.g(["rev-parse", "local-b"])

    def load_then_move(self: Creator, plan: Any, lease: Any) -> None:
        real(self, plan, lease)
        w.g(["update-ref", "refs/heads/local-b", moved_to])

    monkeypatch.setattr(Creator, "_load_setup", load_then_move)
    opt_in(w, declaration={"version": 1, "scripts": {"post-create": {"run": ["true"]}}})
    r = w.create(capsys, "--name", "moved", "--branch", "local-b")
    assert r.code == 12 and cause(r) == "setup_declaration", r.out
    assert w.count("records") == 0
    assert w.g(["worktree", "list", "--porcelain"]).count("worktree ") == 1
    assert w.g(["rev-parse", "local-b"]) == moved_to  # the branch is not ours to move back


def test_a_branch_that_did_not_move_creates(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    opt_in(w, declaration={"version": 1, "scripts": {"post-create": {"run": ["true"]}}})
    r = w.create(capsys, "--name", "stays", "--branch", "local-b")
    assert r.code == 0, r.out
