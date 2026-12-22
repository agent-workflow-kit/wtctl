"""The per-run cache of ``git config --list`` (issue #161): hits only while no config file moved."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from tests.vectorlib import GIT, plain_git
from wtctl.gateway import Gateway, GitResult, run_git
from wtctl.hardgit import Git

AGE_S = 0.15  # the cache refuses files changed in the last 50 ms (timestamp granularity)


class Counting:
    """A git runner that counts the ``config --list`` children it starts."""

    def __init__(self) -> None:
        self.lists = 0
        self.all = 0

    def __call__(self, argv: list[str], **kw: object) -> GitResult:
        self.all += 1
        if "config" in argv and "--list" in argv:
            self.lists += 1
        return run_git(argv, **kw)  # type: ignore[arg-type]


@pytest.fixture
def counter() -> Counting:
    return Counting()


@pytest.fixture
def git(private_home: Path, counter: Counting) -> Git:
    return Git(Gateway(git_runner=counter), GIT, str(private_home))


@pytest.fixture
def repo(tmp_path: Path, private_home: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    plain_git(["init", "-q", "-b", "main"], cwd=r, home=private_home)
    time.sleep(AGE_S)
    return r


def _overrides(git: Git, repo: Path, **kw: object) -> dict[str, str]:
    cmd = git.build(["status"], git_dir=repo / ".git", work_tree=repo, **kw)  # type: ignore[arg-type]
    return {k: v for k, v in cmd.env.items() if k.startswith("GIT_CONFIG_KEY_")}


def _keys(git: Git, repo: Path, **kw: object) -> set[str]:
    return set(_overrides(git, repo, **kw).values())


def _append(repo: Path, text: str) -> None:
    with open(repo / ".git" / "config", "a") as f:
        f.write(text)
    time.sleep(AGE_S)


def test_a_second_build_reuses_the_listing(git: Git, repo: Path, counter: Counting) -> None:
    first = git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    second = git.build(["log"], git_dir=repo / ".git", work_tree=repo)
    assert counter.lists == 1
    assert first.env == second.env


def test_an_edit_between_two_uses_is_observed(git: Git, repo: Path, counter: Counting) -> None:
    """The confirmation gap: the config changes after the first use and before the re-check."""
    assert "filter.evil.clean" not in _keys(git, repo)
    _append(repo, '[filter "evil"]\n\tclean = touch /marker\n')
    assert "filter.evil.clean" in _keys(git, repo)
    assert counter.lists == 2


def test_a_planted_extraheader_is_observed(git: Git, repo: Path) -> None:
    _keys(git, repo)
    _append(repo, '[http "https://x.example/"]\n\textraHeader = Authorization: x\n')
    assert "http.https://x.example/.extraheader" in _keys(git, repo)


def test_a_same_size_edit_with_the_old_mtime_is_observed(
    git: Git, repo: Path, counter: Counting
) -> None:
    cfg = repo / ".git" / "config"
    cfg.write_text(cfg.read_text() + '[filter "a"]\n\tclean = x\n')
    time.sleep(AGE_S)
    assert "filter.a.clean" in _keys(git, repo)
    st = cfg.stat()
    # same length, same mtime and inode: only the ctime moves
    cfg.write_text(cfg.read_text().replace('"a"', '"b"'))
    os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns))
    time.sleep(AGE_S)
    assert cfg.stat().st_size == st.st_size and cfg.stat().st_ino == st.st_ino
    keys = _keys(git, repo)
    assert "filter.b.clean" in keys and "filter.a.clean" not in keys


def test_a_file_changed_a_moment_ago_is_never_trusted(
    git: Git, repo: Path, counter: Counting
) -> None:
    with open(repo / ".git" / "config", "a") as f:
        f.write('[filter "a"]\n\tclean = x\n')
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 2  # too fresh to tell an edit in the same clock tick
    time.sleep(AGE_S)
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 3


def test_a_different_cwd_or_work_tree_is_not_served_another_entry(
    git: Git, repo: Path, counter: Counting, tmp_path: Path
) -> None:
    sub = repo / "sub"
    sub.mkdir()
    git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    git.build(["status"], git_dir=repo / ".git", work_tree=repo, cwd=sub)
    assert counter.lists == 2
    other = tmp_path / "elsewhere"
    other.mkdir()
    git.build(["status"], git_dir=repo / ".git", work_tree=other)
    assert counter.lists == 3
    git.build(["status"], git_dir=repo / ".git", work_tree=repo, cwd=sub)
    assert counter.lists == 3


def test_honor_filters_is_applied_after_the_cache(git: Git, repo: Path, counter: Counting) -> None:
    _append(repo, '[filter "lfs"]\n\tclean = x\n')
    plain = git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    honored = git.build(["status"], git_dir=repo / ".git", work_tree=repo, honor_filters=True)
    assert counter.lists == 1
    assert plain.env == honored.env  # no drivers are allowed: the blanking is the same


def test_includes_are_never_cached(git: Git, repo: Path, counter: Counting, tmp_path: Path) -> None:
    inc = tmp_path / "extra.cfg"
    inc.write_text("")
    _append(repo, f"[include]\n\tpath = {inc}\n")
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 2
    inc.write_text('[filter "z"]\n\tclean = x\n')
    assert "filter.z.clean" in _keys(git, repo)


def test_a_config_write_through_git_run_drops_the_cache(
    git: Git, repo: Path, counter: Counting
) -> None:
    _keys(git, repo)
    r = git.run(["config", "filter.q.clean", "x"], git_dir=repo / ".git", work_tree=repo)
    assert r.returncode == 0
    assert git._config_cache == {}
    time.sleep(AGE_S)
    assert "filter.q.clean" in _keys(git, repo)


def test_a_worktree_config_that_appears_later_is_observed(
    git: Git, repo: Path, private_home: Path
) -> None:
    plain_git(["commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, home=private_home)
    wt = repo.parent / "wt"
    plain_git(["worktree", "add", "-q", str(wt), "-b", "b"], cwd=repo, home=private_home)
    time.sleep(AGE_S)
    gd = repo / ".git" / "worktrees" / "wt"
    assert "filter.w.clean" not in _keys_at(git, gd, wt)
    plain_git(["config", "extensions.worktreeConfig", "true"], cwd=repo, home=private_home)
    (gd / "config.worktree").write_text('[filter "w"]\n\tclean = x\n')
    time.sleep(AGE_S)
    assert "filter.w.clean" in _keys_at(git, gd, wt)


def test_a_linked_worktree_sees_edits_of_the_shared_config(
    git: Git, repo: Path, private_home: Path
) -> None:
    plain_git(["commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, home=private_home)
    wt = repo.parent / "wt2"
    plain_git(["worktree", "add", "-q", str(wt), "-b", "b2"], cwd=repo, home=private_home)
    time.sleep(AGE_S)
    gd = repo / ".git" / "worktrees" / "wt2"
    assert "filter.s.clean" not in _keys_at(git, gd, wt)
    _append(repo, '[filter "s"]\n\tclean = x\n')
    assert "filter.s.clean" in _keys_at(git, gd, wt)


def _keys_at(git: Git, gd: Path, wt: Path) -> set[str]:
    cmd = git.build(["status"], git_dir=gd, work_tree=wt)
    return {v for k, v in cmd.env.items() if k.startswith("GIT_CONFIG_KEY_")}


def test_the_cached_command_equals_a_fresh_one(git: Git, repo: Path, private_home: Path) -> None:
    _append(repo, '[filter "a"]\n\tclean = x\n[http "https://h/"]\n\textraheader = y\n')
    git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    cached = git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    fresh = Git(Gateway(), GIT, str(private_home)).build(
        ["status"], git_dir=repo / ".git", work_tree=repo
    )
    assert cached.argv == fresh.argv and cached.env == fresh.env and cached.cwd == fresh.cwd
