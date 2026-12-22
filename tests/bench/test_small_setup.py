"""Create and remove time on a small repository, with and without worktree setup, remote and local
mode (issue #137). The real ``wtctl`` CLI runs as a child process with real git children (timed by
the wrapper of ``world.py``) in a private HOME. Nothing here asserts on wall clock: it prints a
table, so it is excluded by default like the rest of ``tests/bench``.

    uv run pytest -m bench tests/bench/test_small_setup.py -s

Knobs: ``BENCH_SMALL_REPEATS`` (5), ``BENCH_SMALL_FILES`` (500). The machine's load average is
printed beside the numbers: read them as upper bounds on a loaded machine. One process at a time.
"""

from __future__ import annotations

import collections
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.bench.world import REPO, WRAPPER, parse_git_log

LOCAL_REPO = "local/proj"

pytestmark = pytest.mark.bench

ACTOR = "auto:bench"

DECL = {
    "version": 1,
    "variables": [{"name": "PORT", "file": ".env.local", "integer": {"min": 3100, "max": 3999}}],
    "scripts": {
        "post-create": {"run": ["./scripts/up.sh"]},
        "pre-remove": {"run": ["./scripts/down.sh"]},
    },
}
SCRIPT = "#!/bin/sh\nexit 0\n"


def _knob(name: str, default: int, minimum: int) -> int:
    """Read an integer knob from the environment when the test runs, not at import time."""
    raw = os.environ.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        value = minimum - 1
    if value < minimum:
        pytest.fail(f"{name} must be an integer >= {minimum}, got {raw!r}")
    return value


class Small:
    """One small repository (``files`` tracked files, one commit) in remote or local mode.

    ``populate``, when given, fills the clone itself and overrides ``files`` (which is then
    ignored; callers may keep passing it)."""

    def __init__(
        self,
        base: Path,
        *,
        local: bool,
        setup: bool,
        files: int,
        populate: Callable[[Path], None] | None = None,
    ) -> None:
        self.base = base
        self.repo_id = LOCAL_REPO if local else REPO
        self.home = base / "home"
        self.clone = base / "clone"
        self.remote = base / "remote.git"
        self.cfg = base / "config.json"
        self.gitlog = base / "git-calls.log"
        self.git_env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.test",
            "LC_ALL": "C",
        }
        self.home.mkdir(parents=True)
        self.git(base, "init", "-q", "-b", "main", str(self.clone))
        if populate is not None:
            populate(self.clone)
        for i in range(0 if populate else files):
            f = self.clone / f"d{i % 25}" / f"f{i}.txt"
            f.parent.mkdir(exist_ok=True)
            f.write_text(f"file {i}\n")
        (self.clone / ".gitignore").write_text(".env.local\ndist/\nnested/\n")
        if setup:
            (self.clone / ".worktree").write_text(json.dumps(DECL))
            for name in ("up.sh", "down.sh"):
                p = self.clone / "scripts" / name
                p.parent.mkdir(exist_ok=True)
                p.write_text(SCRIPT)
                p.chmod(0o755)
            (self.clone / ".env.local").write_text("PORT=3000\n")
        self.git(self.clone, "add", "-A")
        self.git(self.clone, "commit", "-q", "-m", "c1")
        repo: dict[str, Any] = {"clone": str(self.clone), "base": "main"}
        if local:
            repo.update(remote=None, local_mode=True)
        else:
            self.git(self.base, "clone", "-q", "--bare", str(self.clone), str(self.remote))
            self.git(self.clone, "remote", "add", "origin", str(self.remote))
            self.git(self.clone, "fetch", "-q", "origin")
            self.git(self.clone, "branch", "-q", "-u", "origin/main", "main")
            repo["clone_url"] = str(self.remote)
        if setup:
            repo["setup"] = {"enabled": True}
        wrapper = base / "git-timed.sh"
        real = shutil.which("git") or "/usr/bin/git"
        wrapper.write_text(WRAPPER.replace("__GIT__", real).replace("__LOG__", str(self.gitlog)))
        wrapper.chmod(0o755)
        self.cfg.write_text(
            json.dumps(
                {
                    "root": str(base / "wt"),
                    "lease_wait": "20s",
                    "git_bin": str(wrapper),
                    "repos": {self.repo_id: repo},
                }
            )
        )

    def git(self, cwd: Path, *args: str) -> None:
        subprocess.run(
            ["git", *args], cwd=cwd, env=self.git_env, check=True, capture_output=True, timeout=600
        )

    def run(self, *argv: str) -> tuple[float, list[tuple[float, str]], dict[str, Any]]:
        wall, code, out, err = self.run_raw(*argv)
        assert code == 0, (argv, out, err)
        calls = parse_git_log(self.gitlog.read_text(errors="replace"))
        assert calls, "git wrapper log is empty"
        return wall, calls, json.loads(out)

    def run_raw(self, *argv: str) -> tuple[float, int, str, str]:
        """One CLI call without asserting on the exit code: (wall, code, stdout, stderr)."""
        self.gitlog.write_text("")
        cmd = [sys.executable, "-m", "wtctl", "--config", str(self.cfg), "--json"]
        start = time.monotonic()
        r = subprocess.run(
            [*cmd, "--actor", ACTOR, *argv],
            env=self.git_env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        return time.monotonic() - start, r.returncode, r.stdout, r.stderr


def _cases() -> list[tuple[str, bool, bool]]:
    return [
        ("remote", False, False),
        ("remote + setup", False, True),
        ("local", True, False),
        ("local + setup", True, True),
    ]


def test_small_repository_timings(tmp_path: Path) -> None:
    repeats = _knob("BENCH_SMALL_REPEATS", 5, 1)
    files = _knob("BENCH_SMALL_FILES", 500, 1)
    load = os.getloadavg()
    rows: list[str] = []
    hot: dict[str, collections.Counter[str]] = {}
    t = time.monotonic()
    subprocess.run(
        [sys.executable, "-m", "wtctl", "--help"], capture_output=True, check=False, timeout=60
    )
    startup = time.monotonic() - t
    for name, local, setup in _cases():
        w = Small(tmp_path / name.replace(" + ", "-"), local=local, setup=setup, files=files)
        creates: list[tuple[float, list[tuple[float, str]]]] = []
        removes: list[tuple[float, list[tuple[float, str]]]] = []
        for _ in range(repeats):
            wall, calls, data = w.run("create", "--repo", w.repo_id, "--holder", "b")
            creates.append((wall, calls))
            rid = data["record"]["id"]
            wall, calls, _ = w.run("remove", rid, "--holder", "b", "--yes")
            removes.append((wall, calls))
        for op, series in (("create", creates), ("remove", removes)):
            walls = [s[0] for s in series]
            counts = [len(s[1]) for s in series]
            gits = [sum(c[0] for c in s[1]) for s in series]
            rows.append(
                f"| {op} | {name} | {statistics.median(walls):.2f} | {max(walls):.2f} "
                f"| {statistics.median(counts):.0f} | {statistics.median(gits):.2f} |"
            )
            hot[f"{op} ({name})"] = collections.Counter(c[1] for c in series[-1][1])
    print(f"\nload average before: {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}; "
          f"after: {' '.join(f'{x:.2f}' for x in os.getloadavg())}; "
          f"cpus {os.cpu_count()}; files {files}; runs {repeats}; "
          f"python -m wtctl --help: {startup:.2f} s")  # fmt: skip
    print("| Operation | Case | Median (s) | Max (s) | Git processes (median) | Git time (s) |")
    print("| --- | --- | --- | --- | --- | --- |")
    print("\n".join(rows))
    for k, counter in hot.items():
        print(f"git calls, {k}: {dict(counter.most_common(6))}")
