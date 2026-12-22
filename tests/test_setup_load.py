"""Loading a declaration from a commit and testing its env files (issue #127).

Real git in temp dirs. The hostile cases are the point: .gitignore negation, ignored parent
directories, symlinks, names that collide, ignore sources that do not count.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from tests.vectorlib import GIT, plain_git
from wtctl.config import RepoSettings, load_config
from wtctl.gateway import Gateway
from wtctl.hardgit import Git
from wtctl.setupload import (
    CommitTree,
    SetupError,
    check_env_files,
    clone_git_dir,
    create_failed,
    load_setup,
    resolve_head,
)

pytestmark = pytest.mark.skipif(not os.path.exists(GIT), reason="needs /usr/bin/git")

REPO = "example.test/org/repo"
VARS = {"version": 1, "variables": [{"name": "A", "file": ".env.local", "identifier": {}}]}


class World:
    def __init__(self, tmp: Path, home: Path) -> None:
        self.tmp, self.home = tmp, home
        self.repo = tmp / "clone"
        self.repo.mkdir()
        self.g("init", "-q", "-b", "main")
        self.git = Git(Gateway(), GIT, str(home))

    def g(self, *args: str) -> str:
        r = plain_git(list(args), cwd=self.repo, home=self.home)
        assert r.returncode == 0, (args, r.stderr.decode())
        return r.stdout.decode().strip()

    def commit(self, files: Mapping[str, str | bytes | tuple[str, str]]) -> str:
        """Replace the work tree by ``files`` (a ``("link", target)`` tuple is a symlink) and
        commit all of it."""
        for p in self.repo.iterdir():
            if p.name != ".git":
                if p.is_dir() and not p.is_symlink():
                    import shutil

                    shutil.rmtree(p)
                else:
                    p.unlink()
        for name, content in files.items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            if isinstance(content, tuple):
                path.symlink_to(content[1])
            else:
                path.write_bytes(content.encode() if isinstance(content, str) else content)
        self.g("add", "-A", "-f")
        self.g(
            "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c", "--allow-empty"
        )
        return self.g("rev-parse", "HEAD")

    def tree(self, sha: str) -> CommitTree:
        return CommitTree(self.git, str(self.repo / ".git"), sha)

    def settings(self, repo: dict[str, Any]) -> RepoSettings:
        cfg = self.tmp / "config.yaml"
        cfg.write_text(json.dumps({"root": str(self.tmp / "wt"), "repos": {REPO: repo}}))
        return load_config(str(cfg)).repo(REPO)

    def load(self, sha: str, repo: dict[str, Any] | None = None, **kw: Any) -> Any:
        s = self.settings({"setup": {"enabled": True}} if repo is None else repo)
        return load_setup(
            self.git,
            str(self.repo / ".git"),
            sha,
            s,
            token_envs=kw.get("token_envs", []),
            lease_wait_s=kw.get("lease_wait_s", 600),
        )


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> World:
    return World(tmp_path, private_home)


def decl(**over: Any) -> str:
    return json.dumps({**VARS, **over})


def refused(w: World, sha: str, files: list[str]) -> SetupError:
    with pytest.raises(SetupError) as exc:
        check_env_files(w.tree(sha), files)
    return exc.value


# -- ignored, tracked, parents --------------------------------------------------------------


def test_a_file_ignored_by_the_commits_gitignore_passes(w: World) -> None:
    sha = w.commit({".gitignore": ".env.local\n", "a.txt": "x"})
    check_env_files(w.tree(sha), [".env.local"])


def test_a_nested_gitignore_and_nested_path_pass(w: World) -> None:
    sha = w.commit({"sub/.gitignore": ".env\n", "sub/x": "x"})
    check_env_files(w.tree(sha), ["sub/.env"])
    sha = w.commit({".gitignore": "*.local\n", "sub/x": "x"})
    check_env_files(w.tree(sha), ["sub/deeper/still/.env.local"])  # directories need not exist


def test_not_ignored_is_refused_with_the_env_file_cause(w: World) -> None:
    sha = w.commit({".gitignore": "other\n"})
    err = refused(w, sha, [".env.local"])
    assert err.cause == "env_file" and ".env.local" in err.message
    wt_err = create_failed(err)
    assert wt_err.code == "create_failed" and wt_err.fields["details"]["cause"] == "env_file"


def test_a_commit_without_any_gitignore_is_refused(w: World) -> None:
    refused(w, w.commit({"a": "x"}), [".env.local"])


def test_a_tracked_env_file_is_refused_even_when_ignored(w: World) -> None:
    sha = w.commit({".gitignore": ".env.local\n", ".env.local": "PORT=1\n"})
    assert "tracked" in refused(w, sha, [".env.local"]).message


def test_a_tracked_name_that_differs_only_by_case_or_normalization_is_refused(w: World) -> None:
    sha = w.commit({".gitignore": ".env.local\n.ENV.LOCAL\n", ".ENV.LOCAL": "x"})
    refused(w, sha, [".env.local"])
    sha = w.commit({".gitignore": "*\n", "caf\u00e9": "x"})  # NFC e-acute tracked
    refused(w, sha, ["cafe\u0301"])  # asked for as NFD


def test_a_tracked_directory_of_that_name_is_refused(w: World) -> None:
    sha = w.commit({".gitignore": ".env.local\n", ".env.local/x": "x"})
    refused(w, sha, [".env.local"])


@pytest.mark.parametrize("kind", ["file", "symlink"])
def test_a_parent_that_is_not_a_directory_is_refused(w: World, kind: str) -> None:
    parent: str | tuple[str, str] = "x" if kind == "file" else ("link", "elsewhere")
    sha = w.commit({".gitignore": ".env\n", "conf": parent})
    assert "not a directory" in refused(w, sha, ["conf/.env"]).message


def test_a_submodule_parent_is_refused(w: World) -> None:
    w.g("update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},mod")
    (w.repo / ".gitignore").write_text(".env\n")
    w.g("add", ".gitignore")
    w.g("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "sub")
    refused(w, w.g("rev-parse", "HEAD"), ["mod/.env"])


# -- what does not count as ignoring ---------------------------------------------------------


def test_a_negated_pattern_does_not_count(w: World) -> None:
    sha = w.commit({".gitignore": ".env*\n!.env.local\n"})
    refused(w, sha, [".env.local"])
    sha = w.commit({".gitignore": "*\n!.env.local\n"})
    refused(w, sha, [".env.local"])


def test_a_re_include_after_the_ignore_in_a_deeper_gitignore_does_not_count(w: World) -> None:
    sha = w.commit({".gitignore": ".env.local\n", "sub/.gitignore": "!.env.local\n", "sub/x": "x"})
    check_env_files(w.tree(sha), [".env.local"])
    refused(w, sha, ["sub/.env.local"])


def test_an_ignored_parent_directory_is_refused(w: World) -> None:
    sha = w.commit({".gitignore": "secrets/\n", "secrets/.gitignore": ".env\n", "a": "x"})
    msg = refused(w, sha, ["secrets/.env"]).message
    assert "directory" in msg and "secrets" in msg


def test_a_deep_ignored_parent_directory_is_refused(w: World) -> None:
    sha = w.commit({".gitignore": "build\n", "a/.gitignore": ".env\n"})
    refused(w, sha, ["a/build/x/.env"])
    refused(w, sha, ["a/build/.env"])


def test_a_directory_only_pattern_does_not_ignore_a_file(w: World) -> None:
    refused(w, w.commit({".gitignore": ".env.local/\n"}), [".env.local"])


def test_a_pattern_that_ignores_a_parent_but_is_re_included_passes(w: World) -> None:
    sha = w.commit({".gitignore": "out/*\n!out/keep/\nout/keep/.env\n"})
    # out/keep is re-included and the file is ignored inside it
    check_env_files(w.tree(sha), ["out/keep/.env"])


def test_a_symlinked_gitignore_is_never_read(w: World) -> None:
    sha = w.commit({"real": ".env.local\n", ".gitignore": ("link", "real")})
    refused(w, sha, [".env.local"])


def test_the_clones_exclude_file_and_the_global_one_do_not_count(
    w: World, private_home: Path
) -> None:
    sha = w.commit({"a": "x"})
    (w.repo / ".git" / "info").mkdir(exist_ok=True)
    (w.repo / ".git" / "info" / "exclude").write_text(".env.local\n")
    glob = private_home / "global-ignore"
    glob.write_text(".env.local\n")
    w.g("config", "core.excludesFile", str(glob))
    (private_home / ".config" / "git").mkdir(parents=True, exist_ok=True)
    (private_home / ".config" / "git" / "ignore").write_text(".env.local\n")
    (private_home / ".gitconfig").write_text(f"[core]\n\texcludesFile = {glob}\n")
    refused(w, sha, [".env.local"])


def test_a_gitignore_in_the_working_tree_but_not_the_commit_does_not_count(w: World) -> None:
    sha = w.commit({"a": "x"})
    (w.repo / ".gitignore").write_text(".env.local\n")
    refused(w, sha, [".env.local"])


def test_an_oversized_gitignore_is_refused(w: World) -> None:
    sha = w.commit({".gitignore": "#" * (1024 * 1024 + 1) + "\n.env.local\n"})
    assert refused(w, sha, [".env.local"]).cause == "env_file"


def test_a_gitignore_with_pathological_patterns_is_just_text(w: World) -> None:
    body = "\n".join(["[", "\\", "!", "#", " ", "a" * 5000, "\u202e.env.local"])
    refused(w, w.commit({".gitignore": body + "\n"}), [".env.local"])


def test_every_file_must_pass_not_just_the_first(w: World) -> None:
    sha = w.commit({".gitignore": ".env.local\n"})
    refused(w, sha, [".env.local", ".env.other"])
    check_env_files(w.tree(sha), [".env.local"])


def test_no_private_directory_is_left_behind(w: World, private_home: Path) -> None:
    sha = w.commit({".gitignore": ".env.local\n"})
    check_env_files(w.tree(sha), [".env.local"])
    refused(w, sha, [".env.other"])
    tmp = private_home / ".local" / "state" / "wtctl" / "tmp"
    assert [p.name for p in tmp.iterdir()] == []


def test_check_ignore_is_hardened(w: World) -> None:
    """The planted clone config never reaches the check: it runs in the private repository."""
    marker = w.tmp / "marker"
    sha = w.commit({".gitignore": ".env.local\n"})
    w.g("config", "core.fsmonitor", f"touch {marker}")
    w.g("config", "core.hooksPath", str(w.tmp / "hooks"))
    w.g("config", "core.excludesFile", "/nonexistent")
    check_env_files(w.tree(sha), [".env.local"])
    assert not marker.exists()


MAGIC = [":(top)x", ":/x", ":!x", ":(glob)x", ":secret.env", "::x", "sub/:x", "a/:(top)x"]


@pytest.mark.parametrize("file", MAGIC)
def test_pathspec_magic_in_an_env_file_is_refused_with_the_env_file_cause(
    w: World, file: str
) -> None:
    # a .gitignore that would ignore anything: only the refusal of the magic itself can stop it
    sha = w.commit({".gitignore": "*\n!.gitignore\n", "sub/.gitignore": "*\n"})
    err = refused(w, sha, [file])
    assert err.cause == "env_file"
    assert create_failed(err).fields["details"]["cause"] == "env_file"


def test_check_ignore_cannot_take_literal_pathspecs_so_magic_is_refused_up_front(
    w: World,
) -> None:
    """git's check-ignore refuses ``GIT_LITERAL_PATHSPECS`` (and ``--literal-pathspecs``) for
    every path, so the only defense is refusing a ``:`` component before git sees it."""
    wt = w.tmp / "lit"
    wt.mkdir()
    plain_git(["init", "-q", str(wt)], cwd=w.tmp, home=w.home)
    git = Git(Gateway(), GIT, str(w.home))
    cmd = git.build(
        ["check-ignore", "--no-index", "--stdin"], git_dir=str(wt / ".git"), cwd=str(wt)
    )
    literal = plain_git(
        ["check-ignore", "--no-index", "x"], cwd=wt, home=w.home, env={"GIT_LITERAL_PATHSPECS": "1"}
    )
    assert literal.returncode == 128
    assert "GIT_LITERAL_PATHSPECS" not in cmd.env


class _FailingCheckIgnore:
    """A Git whose ``check-ignore`` exits with a status git uses for a fatal error."""

    def __init__(self, real: Git, returncode: int = 128, timed_out: bool = False) -> None:
        self.real, self.returncode, self.timed_out = real, returncode, timed_out

    def run(self, args: Any, **kw: Any) -> Any:
        if args[0] == "check-ignore":
            from wtctl.gateway import GitResult

            return GitResult(self.returncode, b"", b"fatal", timed_out=self.timed_out)
        return self.real.run(args, **kw)


@pytest.mark.parametrize("timed_out", [False, True])
def test_a_check_ignore_failure_is_an_env_file_error_not_unreadable(
    w: World, timed_out: bool
) -> None:
    sha = w.commit({".gitignore": ".env.local\n"})
    tree = CommitTree(_FailingCheckIgnore(w.git, 128, timed_out), str(w.repo / ".git"), sha)  # type: ignore[arg-type]
    with pytest.raises(SetupError) as exc:
        check_env_files(tree, [".env.local"])
    assert exc.value.cause == "env_file"


def test_a_missing_commit_is_unreadable_not_a_pass(w: World) -> None:
    w.commit({"a": "x"})
    with pytest.raises(SetupError) as exc:
        check_env_files(w.tree("0" * 40), [".env.local"])
    assert exc.value.cause == "unreadable"


def test_a_commit_argument_that_is_not_a_sha_is_refused(w: World) -> None:
    for bad in ("HEAD", "--help", "-x", "a" * 39, "A" * 40, "main:.worktree"):
        with pytest.raises(SetupError):
            w.tree(bad)


# -- load_setup: opt-in, the committed file, the user's declaration --------------------------


class ExplodingGit:
    """A git that fails the test when anything is run: not opted in must run nothing."""

    def run(self, *a: object, **k: object) -> None:
        raise AssertionError("git was run for a repo that is not opted in")

    build = run


def test_a_repo_that_is_not_opted_in_never_reads_its_worktree_file(w: World) -> None:
    sha = w.commit({".worktree": "version: 1\nGARBAGE: [", ".gitignore": ".env.local\n"})
    for repo in ({}, {"setup": {}}, {"setup": {"enabled": False}}):
        s = w.settings(repo)
        assert (
            load_setup(
                ExplodingGit(),  # type: ignore[arg-type]
                str(w.repo / ".git"),
                sha,
                s,
                token_envs=[],
                lease_wait_s=600,
            )
            is None
        )


def test_an_enabled_repo_reads_the_committed_file(w: World) -> None:
    sha = w.commit({".worktree": decl(), ".gitignore": ".env.local\n"})
    loaded = w.load(sha)
    assert loaded is not None and loaded.source == ".worktree"
    assert loaded.declaration.env_files() == [".env.local"]


def test_the_file_is_read_from_the_commit_not_the_working_tree(w: World) -> None:
    sha = w.commit({".worktree": decl(), ".gitignore": ".env.local\n"})
    (w.repo / ".worktree").write_text("not: [valid")
    assert w.load(sha) is not None


def test_a_commit_without_the_file_behaves_as_not_opted_in(w: World) -> None:
    assert w.load(w.commit({"a": "x"})) is None


@pytest.mark.parametrize("kind", ["symlink", "directory", "oversize", "invalid", "unknown_key"])
def test_a_bad_committed_file_is_refused(w: World, kind: str) -> None:
    files: dict[str, Any] = {".gitignore": ".env.local\n"}
    if kind == "symlink":
        files |= {"real": decl(), ".worktree": ("link", "real")}
    elif kind == "directory":
        files |= {".worktree/x": decl()}
    elif kind == "oversize":
        files |= {".worktree": decl() + "#" * (256 * 1024)}
    elif kind == "invalid":
        files |= {".worktree": "version: 1\nvariables: ["}
    else:
        files |= {".worktree": decl(extra=1)}
    with pytest.raises(SetupError) as exc:
        w.load(w.commit(files))
    assert exc.value.cause == "setup_declaration"


def test_the_users_declaration_wins_and_the_file_is_not_read(w: World) -> None:
    sha = w.commit({".worktree": "garbage: [", ".gitignore": ".env.local\n"})
    repo = {"setup": {"declaration": VARS}}  # no enable needed
    loaded = w.load(sha, repo)
    assert loaded is not None and loaded.source.endswith("setup.declaration")
    # even with the file absent, the user's declaration applies
    assert w.load(w.commit({".gitignore": ".env.local\n"}), repo) is not None


def test_the_users_env_files_are_still_tested_against_the_commit(w: World) -> None:
    sha = w.commit({"a": "x"})
    with pytest.raises(SetupError) as exc:
        w.load(sha, {"setup": {"declaration": VARS}})
    assert exc.value.cause == "env_file"


def test_a_committed_declaration_may_not_use_a_token_variable_name(w: World) -> None:
    sha = w.commit({".worktree": decl(), ".gitignore": ".env.local\n"})
    with pytest.raises(SetupError, match="token_env"):
        w.load(sha, token_envs=["A"])


def test_a_pre_create_timeout_beyond_half_of_lease_wait_is_refused(w: World) -> None:
    d = {"version": 1, "scripts": {"pre-create": {"run": ["x"], "timeout": 60}}}
    sha = w.commit({".worktree": json.dumps(d)})
    assert w.load(sha, lease_wait_s=120) is not None
    with pytest.raises(SetupError, match="lease_wait"):
        w.load(sha, lease_wait_s=119)


def test_pre_create_and_post_remove_scripts_must_be_regular_blobs_of_the_commit(w: World) -> None:
    d = json.dumps(
        {
            "version": 1,
            "scripts": {
                "pre-create": {"run": ["./bin/pre.sh"]},
                "post-remove": {"run": ["bin/post.sh", "arg"]},
                "post-create": {"run": ["./not/checked.sh"]},  # the worktree's, read later
            },
        }
    )
    ok = w.commit({".worktree": d, "bin/pre.sh": "#!/bin/sh\n", "bin/post.sh": "#!/bin/sh\n"})
    loaded = w.load(ok)
    assert {e: f.path for e, f in loaded.script_files.items()} == {
        "pre-create": "bin/pre.sh",
        "post-remove": "bin/post.sh",
    }
    # the blob's id and its bytes (the pre-create copy and the saved post-remove copy)
    assert loaded.script_files["pre-create"].blob == w.g("rev-parse", f"{ok}:bin/pre.sh")
    assert loaded.script_files["pre-create"].data == b"#!/bin/sh\n"
    for files in (
        {".worktree": d, "bin/post.sh": "x"},  # pre-create missing
        {".worktree": d, "bin/pre.sh": ("link", "post.sh"), "bin/post.sh": "x"},  # symlink
        {".worktree": d, "bin": "file"},  # a parent is a file
        {".worktree": d, "bin/pre.sh/x": "x", "bin/post.sh": "x"},  # a directory
        {".worktree": d, "bin/pre.sh": "x" * (1024 * 1024 + 1), "bin/post.sh": "x"},  # huge
    ):
        with pytest.raises(SetupError) as exc:
            w.load(w.commit(files))
        assert exc.value.cause == "setup_declaration"


def test_an_oversized_pre_remove_script_is_not_copied_and_not_refused(w: World) -> None:
    d = {
        "version": 1,
        "scripts": {
            "pre-create": {"run": ["bin/pre.sh"]},
            "pre-remove": {"run": ["bin/big.sh"]},
        },
    }
    ok = w.commit(
        {".worktree": json.dumps(d), "bin/pre.sh": "#!/bin/sh\n", "bin/big.sh": "x" * (1 << 20 | 1)}
    )
    loaded = w.load(ok)
    assert sorted(loaded.script_files) == ["pre-create"]


def test_absolute_and_bare_script_commands_need_no_blob(w: World) -> None:
    d = {
        "version": 1,
        "scripts": {"pre-create": {"run": ["make"]}, "post-remove": {"run": ["/bin/true"]}},
    }
    loaded = w.load(w.commit({".worktree": json.dumps(d)}))
    assert loaded.script_files == {}


def test_a_hostile_file_name_in_the_commit_does_not_confuse_the_listing(w: World) -> None:
    weird = "we ird\ttab\u202e\u0301name"
    sha = w.commit({weird: "x", ".worktree": decl(), ".gitignore": ".env.local\n", "a b/c": "x"})
    assert w.load(sha) is not None


# -- the clone and HEAD (validate) -------------------------------------------------------------


def test_clone_git_dir_and_head(w: World) -> None:
    sha = w.commit({"a": "x"})
    gd = clone_git_dir(str(w.repo))
    assert gd == str(w.repo.resolve() / ".git")
    assert resolve_head(w.git, gd) == sha


def test_clone_git_dir_refuses_what_locate_refuses(w: World, tmp_path: Path) -> None:
    w.commit({"a": "x"})
    (w.repo / ".git" / "commondir").write_text("../elsewhere\n")
    with pytest.raises(SetupError) as exc:
        clone_git_dir(str(w.repo))
    assert exc.value.cause == "unreadable"
    with pytest.raises(SetupError):
        clone_git_dir(str(tmp_path / "missing"))
    link = tmp_path / "gitfile"
    link.mkdir()
    (link / ".git").write_text("gitdir: /x\n")
    with pytest.raises(SetupError):
        clone_git_dir(str(link))


def test_an_unborn_head_is_unreadable(tmp_path: Path, private_home: Path) -> None:
    w = World(tmp_path, private_home)
    with pytest.raises(SetupError) as exc:
        resolve_head(w.git, clone_git_dir(str(w.repo)))
    assert exc.value.cause == "unreadable"
