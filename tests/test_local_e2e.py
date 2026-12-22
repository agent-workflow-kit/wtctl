"""End to end, local mode, as a hook drives it: the real ``wtctl`` command in a child process with
stdin from /dev/null, a repository with no remote, real git, a private HOME and XDG tree and no
network (docs/interface.md, Local mode and Hooks).

Each test builds its own tiny world under ``tmp_path`` (no template cache: the repository is two
commits), so the tests are independent and safe to run in parallel.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.schemacheck import validate
from wtctl.gateway import system_process_identity

REPO = "local/proj"
HOOK = ("--actor", "auto:hook")


class E2E:
    def __init__(self, tmp: Path, home: Path) -> None:
        self.tmp = tmp
        self.home = home
        self.clone = tmp / "proj"
        self.root = tmp / "wt"
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.test",
            "LC_ALL": "C",
        }
        self.last_stderr = ""
        self.cfg = tmp / "config.yaml"
        self.top: dict[str, Any] = {"root": str(self.root), "lease_wait": "5s"}
        self.repo_cfg: dict[str, Any] = {
            "remote": None, "local_mode": True, "base": "main", "clone": str(self.clone),
        }  # fmt: skip
        self.git("init", "-q", "-b", "main", str(self.clone), cwd=tmp)
        (self.clone / ".gitignore").write_text("*.cache\n")
        self.commit("c1")

    def write_config(self) -> None:
        self.cfg.write_text(json.dumps({**self.top, "repos": {REPO: self.repo_cfg}}))

    # -- git ----------------------------------------------------------------------------------

    def git(self, *argv: str, cwd: Path | None = None) -> str:
        r = subprocess.run(
            ["git", *argv], cwd=cwd or self.clone, env=self.env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        assert r.returncode == 0, (argv, r.stderr)
        return r.stdout.strip()

    def commit(self, name: str, cwd: Path | None = None) -> str:
        cwd = cwd or self.clone
        (cwd / f"{name}.txt").write_text(name)
        self.git("add", ".", cwd=cwd)
        self.git("commit", "-q", "-m", name, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    # -- wtctl, as a hook runs it: no TTY, no human, JSON ------------------------------------

    def wtctl(self, *argv: str, actor: tuple[str, ...] = HOOK) -> tuple[int, dict[str, Any]]:
        self.write_config()
        r = subprocess.run(
            [sys.executable, "-m", "wtctl", "--config", str(self.cfg), "--json", *actor, *argv],
            env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
        )  # fmt: skip
        self.last_stderr = r.stderr
        data = json.loads(r.stdout) if r.stdout.strip() else {}
        return r.returncode, data

    def ok(self, *argv: str, schema: str | None = None) -> dict[str, Any]:
        code, data = self.wtctl(*argv)
        assert code == 0, (argv, data, self.last_stderr)
        if schema:
            validate(schema, data)
        return data

    def refused(self, code_wanted: int, *argv: str, **kw: Any) -> dict[str, Any]:
        code, data = self.wtctl(*argv, **kw)
        assert code == code_wanted, (argv, code, data, self.last_stderr)
        validate("wtctl/cli/error.json", data)
        return data["error"]

    def made(self, *argv: str) -> dict[str, Any]:
        args = ("create", "--repo", REPO, "--no-bootstrap", *argv)
        return self.ok(*args, schema="wtctl/cli/create.json")["record"]


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> E2E:
    return E2E(tmp_path, private_home)


def spawn_sleeper(w: E2E, cwd: Path, seconds: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        ["sleep", seconds], cwd=cwd, env=w.env, stdin=subprocess.DEVNULL, start_new_session=True
    )


def stop(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def failed_checks(err: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in err["checks"].items() if v["status"] == "fail"}


# -- the lifecycle a hook runs ---------------------------------------------------------------


def test_create_commit_merge_remove_with_the_refusals_a_hook_must_expect(w: E2E) -> None:
    t0 = time.monotonic()
    rec = w.made("--name", "feat", "--holder", "hook-1")
    wt = Path(rec["path"])
    assert rec["state"] == "active" and rec["remote"] is None
    assert rec["branch"] == "wt/feat" and rec["base"] == "refs/heads/main"
    assert w.git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt) == "wt/feat"
    work = w.commit("work", wt)

    # unmerged commit: refused as unpushed, naming the commit; pushing is not a thing here
    err = w.refused(20, "remove", rec["id"], "--holder", "hook-1", "--yes")
    assert err["reason"] == "unpushed" and wt.is_dir()
    assert failed_checks(err)["unpushed_head"]["details"][0]["sha"] == work

    # --force is human-only
    w.refused(2, "remove", rec["id"], "--holder", "hook-1", "--yes", "--force")
    w.refused(2, "remove", rec["id"], "--holder", "hook-1", "--yes", "--skip-teardown")

    # --merged-head is not accepted in local mode: only containment permits removal
    w.refused(2, "remove", rec["id"], "--holder", "hook-1", "--yes", "--merged-head", work)

    # the caller merges with ordinary git
    w.git("merge", "-q", "--ff-only", "wt/feat")

    # another claim on the record blocks the removal: no holder, or a different holder, is `held`
    assert w.refused(20, "remove", rec["id"], "--yes")["reason"] == "held"
    err = w.refused(20, "remove", rec["id"], "--holder", "hook-2", "--yes")
    assert err["reason"] == "held" and wt.is_dir()

    # a process with its cwd in the worktree: refused in_use, and --wait-idle times out
    sleeper = spawn_sleeper(w, wt, "60")
    try:
        err = w.refused(20, "remove", rec["id"], "--holder", "hook-1", "--yes")
        assert err["reason"] == "in_use"
        assert sleeper.pid in [p["pid"] for p in err["processes"]]
        waited = time.monotonic()
        err = w.refused(20, "remove", rec["id"], "--holder", "hook-1", "--yes", "--wait-idle", "1s")
        assert err["reason"] == "in_use"
        assert time.monotonic() - waited >= 0.5  # it did wait before giving up
    finally:
        stop(sleeper)

    # the checks pass but there is no --yes and no TTY: a hook is told to ask a human (13)
    err = w.refused(13, "remove", rec["id"], "--holder", "hook-1")
    assert err["code"] == "confirmation_required" and wt.is_dir()

    # status is read-only and reports what remove would do, with the ignored files it would delete
    (wt / "build.cache").write_text("x")
    st = w.ok("status", rec["id"], "--holder", "hook-1", schema="wtctl/cli/status.json")
    assert st["would_remove"] is True
    assert st["ignored_deletions"] == {"count": 1, "paths": ["build.cache"]}
    assert (wt / "build.cache").is_file() and wt.is_dir()  # nothing was touched

    # a process that leaves while --wait-idle waits does not block the removal
    sleeper = spawn_sleeper(w, wt, "1.5")
    try:
        waited = time.monotonic()
        out = w.ok(
            "remove", rec["id"], "--holder", "hook-1", "--yes", "--wait-idle", "10s",
            schema="wtctl/cli/remove.json",
        )  # fmt: skip
        assert time.monotonic() - waited >= 0.5
    finally:
        stop(sleeper)
    assert out["record"]["state"] == "removed" and out["branch_deleted"] is True
    assert out["ignored_deletions"]["count"] == 1
    assert not wt.exists()
    assert w.git("branch", "--list", "wt/feat") == ""
    assert w.git("worktree", "list", "--porcelain").count("worktree ") == 1
    print(f"local e2e lifecycle: {time.monotonic() - t0:.2f}s")


# -- refusals that have a remedy ---------------------------------------------------------------


def test_stacked_base_is_refused_once_the_parent_branch_is_gone(w: E2E) -> None:
    w.git("branch", "parent")
    rec = w.made("--name", "child", "--base", "parent")
    assert rec["base"] == "refs/heads/parent"
    sha = w.commit("child-work", Path(rec["path"]))
    w.git("merge", "-q", "--ff-only", "wt/child")  # main now holds the child's commit
    w.git("branch", "-q", "-D", "parent")

    err = w.refused(20, "remove", rec["id"], "--yes")
    assert err["reason"] == "unpushed"
    assert failed_checks(err)["unpushed_head"]["details"] == [
        {"sha": sha, "detail": "base_unavailable", "base": "refs/heads/parent",
         "base_problem": "missing"}
    ]  # fmt: skip
    assert w.git("rev-parse", "main") == sha and Path(rec["path"]).is_dir()


def test_abandoned_commit_is_refused_and_a_tag_clears_it(w: E2E) -> None:
    rec = w.made("--name", "scratch", "--detach")
    wt = Path(rec["path"])
    lost = w.commit("lost", wt)
    w.git("checkout", "-q", "--detach", "main", cwd=wt)  # leave the commit behind

    err = w.refused(20, "remove", rec["id"], "--yes")
    assert err["reason"] == "unpushed"
    details = failed_checks(err)["unpushed_branches"]["details"]
    assert {"branch": None, "sha": lost, "detail": "not_reachable"} in details
    assert "tag" in err["message"] and wt.is_dir()

    w.git("tag", "keep-lost", lost)  # the remedy: a tag (or a merge into the base)
    out = w.ok("remove", rec["id"], "--yes", schema="wtctl/cli/remove.json")
    assert out["record"]["state"] == "removed" and not wt.exists()
    assert w.git("rev-parse", "keep-lost") == lost


# -- reconcile and adopt -----------------------------------------------------------------------


def test_reconcile_judges_a_vanished_worktree_by_containment_in_the_local_base(w: E2E) -> None:
    w.top["reconcile"] = {"missing_grace": "1s"}
    merged = w.made("--name", "merged")
    unmerged = w.made("--name", "unmerged")
    w.commit("m", Path(merged["path"]))
    w.git("merge", "-q", "--ff-only", "wt/merged")
    w.commit("u", Path(unmerged["path"]))  # never merged
    for rec in (merged, unmerged):
        subprocess.run(["rm", "-rf", rec["path"]], check=True, timeout=30)

    w.ok("reconcile", schema="wtctl/cli/reconcile.json")  # first sighting: records go missing
    time.sleep(1.2)  # past the 1s grace period
    data = w.ok("reconcile", schema="wtctl/cli/reconcile.json")

    kinds = {(r["kind"], r.get("id")) for r in data["reports"]}
    assert ("kept_unpushed", unmerged["id"]) in kinds, data
    assert ("kept_unpushed", merged["id"]) not in kinds, data
    admin = sorted(p.name for p in (w.clone / ".git" / "worktrees").iterdir())
    assert admin == [Path(unmerged["path"]).name]  # only the unmerged entry survives
    assert w.git("rev-parse", "--verify", "wt/unmerged")  # reconcile deletes no branch


def test_adopt_a_hand_made_worktree_without_a_remote(w: E2E) -> None:
    manual = w.tmp / "manual"
    w.git("worktree", "add", "-q", "-b", "manual", str(manual))
    out = w.ok("adopt", str(manual), schema="wtctl/cli/adopt.json")
    rec = out["record"]
    assert rec["repo"] == REPO and rec["owned"] is False and rec["base"] is None

    # removing an adopted worktree is human-only: a hook is told so, and nothing is deleted
    assert w.refused(13, "remove", rec["id"], "--yes")["code"] == "confirmation_required"
    assert manual.is_dir()

    human = ("--actor", "human:tester")
    code, data = w.wtctl("remove", rec["id"], "--yes", actor=human)
    assert code == 0, data  # the configured base contains it (it points at main)
    assert data["record"]["state"] == "removed" and not manual.exists()
    assert w.git("rev-parse", "--verify", "manual")  # not created by wtctl: the branch stays


# -- the repository config baseline, and a busy lease --------------------------------------------


def test_changed_repo_config_blocks_removal_until_a_human_accepts_it(w: E2E) -> None:
    rec = w.made("--name", "guarded")
    wt = Path(rec["path"])
    (w.clone / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\n")  # a new git hook

    err = w.refused(20, "remove", rec["id"], "--yes")
    assert err["reason"] == "repo_config_changed" and wt.is_dir()

    # accepting the change is human-only: a hook is told to ask a person, and nothing changes
    assert w.refused(13, "baseline", "accept", rec["id"])["code"] == "confirmation_required"
    assert w.refused(20, "remove", rec["id"], "--yes")["reason"] == "repo_config_changed"

    human = ("--actor", "human:tester")
    code, data = w.wtctl("baseline", "accept", rec["id"], "--yes", actor=human)
    assert code == 0, (data, w.last_stderr)
    out = w.ok("remove", rec["id"], "--yes", schema="wtctl/cli/remove.json")
    assert out["record"]["state"] == "removed" and not wt.exists()


def test_a_busy_record_lease_is_exit_12_after_lease_wait(w: E2E) -> None:
    w.top["lease_wait"] = "1s"
    rec = w.made("--name", "busy")
    wt = Path(rec["path"])
    # another live process holds the record lease: a row naming that process in the lease table
    holder = spawn_sleeper(w, w.tmp, "60")
    try:
        start = system_process_identity().start_time(holder.pid)
        assert start is not None
        db = sqlite3.connect(w.home / ".local" / "state" / "wtctl" / "state.db", timeout=10)
        try:
            with db:
                db.execute(
                    "INSERT INTO leases(name, pid, start_time, expires) VALUES (?, ?, ?, ?)",
                    (f"record:{rec['id']}", holder.pid, start, time.time() + 600),
                )
        finally:
            db.close()
        waited = time.monotonic()
        err = w.refused(12, "remove", rec["id"], "--yes")
        assert err["code"] == "busy" and wt.is_dir()
        assert time.monotonic() - waited >= 0.5  # it waited for lease_wait before giving up
    finally:
        stop(holder)

    # the holder is gone: the stale lease is taken over and the removal goes through
    out = w.ok("remove", rec["id"], "--yes", schema="wtctl/cli/remove.json")
    assert out["record"]["state"] == "removed"


def test_a_failing_teardown_script_is_a_teardown_refusal_and_a_retry_succeeds(w: E2E) -> None:
    marker = w.tmp / "stopped"
    sh = "/bin/sh"
    w.repo_cfg["setup"] = {
        "declaration": {
            "version": 1,
            "scripts": {
                "post-create": {"run": ["/bin/true"]},  # setup has started
                "pre-remove": {"run": [sh, "-c", f"test -e {marker}"]},
            },
        }
    }
    rec = w.ok("create", "--repo", REPO, "--name", "td", schema="wtctl/cli/create.json")["record"]
    wt = Path(rec["path"])
    err = w.refused(20, "remove", rec["id"], "--yes")
    assert err["reason"] == "teardown" and err["details"]["cause"] == "script_failed"
    assert wt.is_dir() and w.refused(2, "remove", rec["id"], "--yes", "--skip-teardown")
    marker.write_text("x")  # what the script waits for: the dev server is stopped
    out = w.ok("remove", rec["id"], "--yes", schema="wtctl/cli/remove.json")
    assert out["record"]["state"] == "removed" and not wt.exists()
