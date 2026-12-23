"""The per-run cache of ``git config --list`` (issue #161): hits only while no config file moved."""

from __future__ import annotations

import dataclasses
import os
import time
from pathlib import Path

import pytest

from tests.vectorlib import GIT, plain_git
from wtctl import hardgit
from wtctl.errors import WtctlError
from wtctl.gateway import Gateway, GitResult, run_git
from wtctl.hardgit import FilterPolicy, Git

SETTLE_S = 0.02  # lets the kernel's coarse ctime clock tick between two writes


class Clock:
    """``hardgit.time.time_ns`` moved forward, so no test sleeps to age a file."""

    def __init__(self) -> None:
        self.offset_ns = 0

    def now(self) -> int:
        return time.time_ns() + self.offset_ns

    def age(self, seconds: float = 0.2) -> None:
        """Make every file written so far older than the 50 ms window (not the 2.5 s one)."""
        self.offset_ns += int(seconds * 1e9)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    c = Clock()

    class _Time:
        def __getattr__(self, name: str) -> object:
            return getattr(time, name)

        @staticmethod
        def time_ns() -> int:
            return c.now()

    monkeypatch.setattr(hardgit, "time", _Time())
    return c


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
def repo(tmp_path: Path, private_home: Path, clock: Clock) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    plain_git(["init", "-q", "-b", "main"], cwd=r, home=private_home)
    clock.age()
    return r


def _overrides(git: Git, repo: Path, **kw: object) -> dict[str, str]:
    cmd = git.build(["status"], git_dir=repo / ".git", work_tree=repo, **kw)  # type: ignore[arg-type]
    return {k: v for k, v in cmd.env.items() if k.startswith("GIT_CONFIG_KEY_")}


def _keys(git: Git, repo: Path, **kw: object) -> set[str]:
    return set(_overrides(git, repo, **kw).values())


def _append(repo: Path, text: str, clock: Clock) -> None:
    time.sleep(SETTLE_S)
    with open(repo / ".git" / "config", "a") as f:
        f.write(text)
    clock.age()


def test_a_second_build_reuses_the_listing(git: Git, repo: Path, counter: Counting) -> None:
    first = git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    second = git.build(["log"], git_dir=repo / ".git", work_tree=repo)
    assert counter.lists == 1
    assert first.env == second.env


def test_optional_locks_are_off_only_when_asked_for(git: Git, repo: Path) -> None:
    """The shared recipe leaves git's own index refresh alone; only a caller that opts in (the
    create dirty check, which must not write the index it reads) sets GIT_OPTIONAL_LOCKS=0."""
    kw: dict[str, object] = {"git_dir": repo / ".git", "work_tree": repo}
    default = git.build(["status"], **kw)  # type: ignore[arg-type]
    asked = git.build(["status"], optional_locks=False, **kw)  # type: ignore[arg-type]
    log = git.build(["log"], optional_locks=True, **kw)  # type: ignore[arg-type]
    assert "GIT_OPTIONAL_LOCKS" not in default.env
    assert "GIT_OPTIONAL_LOCKS" not in log.env
    assert asked.env.pop("GIT_OPTIONAL_LOCKS") == "0"
    assert asked.env == default.env


def test_an_edit_between_two_uses_is_observed(
    git: Git, repo: Path, counter: Counting, clock: Clock
) -> None:
    """The confirmation gap: the config changes after the first use and before the re-check."""
    assert "filter.evil.clean" not in _keys(git, repo)
    _append(repo, '[filter "evil"]\n\tclean = touch /marker\n', clock)
    assert "filter.evil.clean" in _keys(git, repo)
    assert counter.lists == 2


def test_a_planted_extraheader_is_observed(git: Git, repo: Path, clock: Clock) -> None:
    _keys(git, repo)
    _append(repo, '[http "https://x.example/"]\n\textraHeader = Authorization: x\n', clock)
    assert "http.https://x.example/.extraheader" in _keys(git, repo)


def test_a_same_size_edit_with_the_old_mtime_is_observed(
    git: Git, repo: Path, counter: Counting, clock: Clock
) -> None:
    cfg = repo / ".git" / "config"
    cfg.write_text(cfg.read_text() + '[filter "a"]\n\tclean = x\n')
    clock.age()
    assert "filter.a.clean" in _keys(git, repo)
    st = cfg.stat()
    # same length, same mtime and inode: only the ctime moves
    time.sleep(SETTLE_S)
    cfg.write_text(cfg.read_text().replace('"a"', '"b"'))
    os.utime(cfg, ns=(st.st_atime_ns, st.st_mtime_ns))
    clock.age()
    assert cfg.stat().st_size == st.st_size and cfg.stat().st_ino == st.st_ino
    keys = _keys(git, repo)
    assert "filter.b.clean" in keys and "filter.a.clean" not in keys


def test_a_file_changed_a_moment_ago_is_never_trusted(
    git: Git, repo: Path, counter: Counting, clock: Clock
) -> None:
    clock.offset_ns = 0  # real time: the write below is a moment old, not aged
    with open(repo / ".git" / "config", "a") as f:
        f.write('[filter "a"]\n\tclean = x\n')
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 2  # too fresh to tell an edit in the same clock tick
    clock.age()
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


def test_honor_filters_is_applied_after_the_cache(
    git: Git, repo: Path, counter: Counting, clock: Clock
) -> None:
    _append(repo, '[filter "lfs"]\n\tclean = x\n', clock)
    plain = git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    honored = git.build(["status"], git_dir=repo / ".git", work_tree=repo, honor_filters=True)
    assert counter.lists == 1
    assert plain.env == honored.env  # no drivers are allowed: the blanking is the same


def test_includes_are_never_cached(
    git: Git, repo: Path, counter: Counting, tmp_path: Path, clock: Clock
) -> None:
    inc = tmp_path / "extra.cfg"
    inc.write_text("")
    _append(repo, f"[include]\n\tpath = {inc}\n", clock)
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 2
    inc.write_text('[filter "z"]\n\tclean = x\n')
    assert "filter.z.clean" in _keys(git, repo)


def test_a_config_write_through_git_run_drops_the_cache(
    git: Git, repo: Path, counter: Counting, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A constant signature would keep serving the listing: only the clear can force a new one.
    monkeypatch.setattr(hardgit, "_config_signature", lambda git_dir: ("const",))
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 1
    r = git.run(["config", "filter.q.clean", "x"], git_dir=repo / ".git", work_tree=repo)
    assert r.returncode == 0
    assert git._config_cache == {}  # cleared by the run; its own build used the cache
    assert counter.lists == 1
    _keys(git, repo)
    assert counter.lists == 2
    assert "filter.q.clean" in _keys(git, repo)


def test_a_worktree_config_that_appears_later_is_observed(
    git: Git, repo: Path, private_home: Path, clock: Clock
) -> None:
    plain_git(["commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, home=private_home)
    wt = repo.parent / "wt"
    plain_git(["worktree", "add", "-q", str(wt), "-b", "b"], cwd=repo, home=private_home)
    clock.age()
    gd = repo / ".git" / "worktrees" / "wt"
    assert "filter.w.clean" not in _keys_at(git, gd, wt)
    plain_git(["config", "extensions.worktreeConfig", "true"], cwd=repo, home=private_home)
    (gd / "config.worktree").write_text('[filter "w"]\n\tclean = x\n')
    clock.age()
    assert "filter.w.clean" in _keys_at(git, gd, wt)


def test_a_linked_worktree_sees_edits_of_the_shared_config(
    git: Git, repo: Path, private_home: Path, clock: Clock
) -> None:
    plain_git(["commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, home=private_home)
    wt = repo.parent / "wt2"
    plain_git(["worktree", "add", "-q", str(wt), "-b", "b2"], cwd=repo, home=private_home)
    clock.age()
    gd = repo / ".git" / "worktrees" / "wt2"
    assert "filter.s.clean" not in _keys_at(git, gd, wt)
    _append(repo, '[filter "s"]\n\tclean = x\n', clock)
    assert "filter.s.clean" in _keys_at(git, gd, wt)


def _keys_at(git: Git, gd: Path, wt: Path) -> set[str]:
    cmd = git.build(["status"], git_dir=gd, work_tree=wt)
    return {v for k, v in cmd.env.items() if k.startswith("GIT_CONFIG_KEY_")}


def test_the_cached_command_equals_a_fresh_one(
    git: Git, repo: Path, private_home: Path, clock: Clock
) -> None:
    _append(repo, '[filter "a"]\n\tclean = x\n[http "https://h/"]\n\textraheader = y\n', clock)
    git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    cached = git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    fresh = Git(Gateway(), GIT, str(private_home)).build(
        ["status"], git_dir=repo / ".git", work_tree=repo
    )
    assert cached.argv == fresh.argv and cached.env == fresh.env and cached.cwd == fresh.cwd


def _linked(repo: Path, private_home: Path, name: str, clock: Clock) -> tuple[Path, Path]:
    plain_git(["commit", "-q", "--allow-empty", "-m", "x"], cwd=repo, home=private_home)
    wt = repo.parent / name
    plain_git(["worktree", "add", "-q", str(wt), "-b", name], cwd=repo, home=private_home)
    clock.age()
    return repo / ".git" / "worktrees" / name, wt


def test_a_commondir_through_a_symlink_is_resolved_like_git(
    git: Git, repo: Path, private_home: Path, clock: Clock
) -> None:
    gd, wt = _linked(repo, private_home, "wl", clock)
    # ``sym/..`` is the common dir for git (symlinks resolved first), not the admin dir itself
    os.symlink(repo / ".git" / "hooks", gd / "sym")
    (gd / "commondir").write_text("sym/..\n")
    clock.age()
    assert "filter.l.clean" not in _keys_at(git, gd, wt)
    _append(repo, '[filter "l"]\n\tclean = x\n', clock)
    assert "filter.l.clean" in _keys_at(git, gd, wt)


def test_a_commondir_that_changes_content_is_observed(
    git: Git, repo: Path, private_home: Path, tmp_path: Path, clock: Clock
) -> None:
    gd, wt = _linked(repo, private_home, "wc", clock)
    other = tmp_path / "other"
    other.mkdir()
    plain_git(["init", "-q", "-b", "main"], cwd=other, home=private_home)
    _append(other, '[filter "o"]\n\tclean = x\n', clock)
    assert "filter.o.clean" not in _keys_at(git, gd, wt)
    time.sleep(SETTLE_S)
    (gd / "commondir").write_text(f"{other / '.git'}\n")  # absolute, another common dir
    clock.age()
    assert "filter.o.clean" in _keys_at(git, gd, wt)


def test_an_unreadable_commondir_is_uncacheable(tmp_path: Path, clock: Clock) -> None:
    gd = tmp_path / "gd"
    gd.mkdir()
    (gd / "config").write_text("")
    clock.age()
    (gd / "commondir").mkdir()  # exists but cannot be read as a file
    clock.age()
    assert hardgit._config_signature(str(gd)) is None


def test_a_git_dir_without_commondir_is_cacheable(tmp_path: Path, clock: Clock) -> None:
    gd = tmp_path / "gd"
    gd.mkdir()
    (gd / "config").write_text("")
    assert hardgit._config_signature(str(gd)) is None  # just written: racy
    clock.age()
    assert hardgit._config_signature(str(gd)) is not None  # a missing commondir: not linked


def test_a_whole_second_timestamp_signals_a_coarse_file_system(
    git: Git, repo: Path, counter: Counting, clock: Clock
) -> None:
    cfg = repo / ".git" / "config"
    whole = (time.time_ns() // 10**9 - 1) * 10**9
    os.utime(cfg, ns=(whole, whole))  # coarse mtime; the ctime is the real, recent one
    clock.age(1.0)
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 2  # 1 s is past 50 ms but inside the 2.5 s window
    clock.age(3.0)
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 3


def test_a_fine_timestamp_uses_the_short_window(
    git: Git, repo: Path, counter: Counting, clock: Clock
) -> None:
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 1


def _worktree_config_enabled(repo: Path, private_home: Path, clock: Clock) -> None:
    plain_git(["config", "extensions.worktreeConfig", "true"], cwd=repo, home=private_home)
    clock.age()


def test_config_worktree_of_the_main_git_dir_is_signed(
    git: Git, repo: Path, private_home: Path, clock: Clock
) -> None:
    _worktree_config_enabled(repo, private_home, clock)
    cw = repo / ".git" / "config.worktree"
    assert "filter.m.clean" not in _keys(git, repo)
    cw.write_text('[filter "m"]\n\tclean = x\n')  # config itself is untouched
    clock.age()
    assert "filter.m.clean" in _keys(git, repo)
    time.sleep(SETTLE_S)
    cw.unlink()
    clock.age()
    assert "filter.m.clean" not in _keys(git, repo)


def test_config_worktree_of_a_linked_git_dir_is_signed(
    git: Git, repo: Path, private_home: Path, clock: Clock
) -> None:
    gd, wt = _linked(repo, private_home, "wk", clock)
    _worktree_config_enabled(repo, private_home, clock)
    cw = gd / "config.worktree"
    assert "filter.k.clean" not in _keys_at(git, gd, wt)
    cw.write_text('[filter "k"]\n\tclean = x\n')  # config files are untouched
    clock.age()
    assert "filter.k.clean" in _keys_at(git, gd, wt)
    time.sleep(SETTLE_S)
    cw.unlink()
    clock.age()
    assert "filter.k.clean" not in _keys_at(git, gd, wt)


def test_include_if_and_hasconfig_includes_are_never_cached(
    git: Git, repo: Path, counter: Counting, tmp_path: Path, clock: Clock
) -> None:
    inc = tmp_path / "cond.cfg"
    inc.write_text("")
    _append(repo, f'[includeIf "gitdir:{repo}/"]\n\tpath = {inc}\n', clock)
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 2
    _append(repo, f'[includeIf "hasconfig:remote.*.url:*"]\n\tpath = {inc}\n', clock)
    _keys(git, repo)
    _keys(git, repo)
    assert counter.lists == 4


def test_a_failed_listing_fails_closed_and_caches_nothing(
    git: Git, repo: Path, counter: Counting, clock: Clock
) -> None:
    _append(repo, "[broken\n", clock)
    for expected in (1, 2):
        with pytest.raises(WtctlError):
            git.build(["status"], git_dir=repo / ".git", work_tree=repo)
        assert counter.lists == expected
        assert git._config_cache == {}


def test_a_replaced_copy_starts_with_an_empty_cache(git: Git, repo: Path) -> None:
    _keys(git, repo)
    assert git._config_cache
    copy = dataclasses.replace(git)
    assert copy._config_cache == {}
    assert git._config_cache


def test_a_honored_driver_is_applied_after_the_cache(
    private_home: Path, repo: Path, counter: Counting, clock: Clock
) -> None:
    git = Git(
        Gateway(git_runner=counter),
        GIT,
        str(private_home),
        FilterPolicy(drivers={"lfs": {"clean": "trusted clean"}}),
    )
    _append(repo, '[filter "lfs"]\n\tclean = planted\n', clock)

    def final(cmd: object) -> dict[str, str]:
        env = cmd.env  # type: ignore[attr-defined]
        out: dict[str, str] = {}
        for k, v in env.items():
            if k.startswith("GIT_CONFIG_KEY_"):
                out[v] = env["GIT_CONFIG_VALUE_" + k.rsplit("_", 1)[1]]
        return out

    plain = git.build(["status"], git_dir=repo / ".git", work_tree=repo)
    honored = git.build(["status"], git_dir=repo / ".git", work_tree=repo, honor_filters=True)
    assert counter.lists == 1
    assert final(plain)["filter.lfs.clean"] == ""
    assert final(honored)["filter.lfs.clean"] == "trusted clean"


def test_run_with_no_arguments_does_not_fail_on_the_config_check(
    git: Git, repo: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``build`` rejects empty arguments, so stub it to reach the ``config`` check in ``run``."""
    cmd = hardgit.GitCommand([GIT, "--version"], {}, str(repo))
    monkeypatch.setattr(Git, "build", lambda self, args, **kw: cmd)
    git._config_cache["sentinel"] = object()  # type: ignore[assignment]
    git.run([])  # an ``args[0]`` read would raise IndexError here
    assert "sentinel" in git._config_cache  # not a config write: no cache clear
