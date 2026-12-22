"""Reconcile and adopt in local mode (docs/interface.md, Local mode > Reconcile and adopt in local
mode; issue #122).

Real git in isolated repositories (a private HOME), no network: the world is ``test_no_remote``'s.
``solo`` is a repo with no remote in local mode, ``REPO`` a repo with a remote.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_local_removal import Hook, merge, reads_base, set_base
from tests.test_no_remote import LOCAL, NR, NoNetwork


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> NR:
    return NR(tmp_path, private_home).build()


def wt_of(rec: dict[str, Any]) -> Path:
    return Path(rec["path"])


def state(w: NR, rec: dict[str, Any]) -> str:
    return str(w.row(rec["id"])["state"])


def entry(rec: dict[str, Any]) -> bool:
    return Path(rec["admin_dir"]).is_dir()


def vanish_and_settle(w: NR, rec: dict[str, Any], runs: int = 3) -> list[dict[str, Any]]:
    """The directory is deleted by hand and reconcile runs until the grace and two observations
    are over; returns every report of every run."""
    w.vanish(rec)
    reports: list[dict[str, Any]] = []
    for n in range(runs):
        reports += w.reconciled()["reports"]
        if n == 0:
            w.clock.advance(2 * 3600)
    return reports


def kept(reports: list[dict[str, Any]], rec: dict[str, Any]) -> list[dict[str, Any]]:
    return [r for r in reports if r["kind"] == "kept_unpushed" and r.get("id") == rec["id"]]


def kept_whole(w: NR, rec: dict[str, Any], reports: list[dict[str, Any]], tip: str) -> None:
    got = kept(reports, rec)
    assert got and got[0]["tip"] == tip, reports
    assert entry(rec) and state(w, rec) == "missing"
    assert "fetch_failed" not in [r["kind"] for r in reports]
    w.no_network()


# -- acceptance --------------------------------------------------------------------------------


def test_a_merged_worktree_with_a_missing_directory_is_cleaned_up_fully(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    merge(w, rec)
    reports = vanish_and_settle(w, rec)
    assert not entry(rec) and state(w, rec) == "gone"
    assert w.g(["for-each-ref", f"refs/heads/{rec['branch']}"], w.solo)  # the branch is kept
    assert [r["kind"] for r in reports] == []
    assert not list(w.mirrors.rglob("*.git"))
    w.no_network()
    assert [a for a in w.audit_records() if a["action"] == "admin_entry_delete"]


def test_a_worktree_with_no_commit_of_its_own_is_contained(w: NR) -> None:
    rec = w.made("--name", "one")
    vanish_and_settle(w, rec)
    assert not entry(rec) and state(w, rec) == "gone"
    w.no_network()


def test_adopt_works_without_a_remote_and_its_record_goes_gone(w: NR) -> None:
    tree = w.tmp / "mine"
    w.g(["worktree", "add", "-q", "-b", "adb", str(tree)], w.solo)
    r = w.run("adopt", str(tree), "--repo", LOCAL, human=True)
    assert r.code == 0, (r.out, r.err)
    rec = r.json()["record"]
    assert rec["repo"] == LOCAL and rec["remote"] is None and rec["base"] is None
    import shutil

    shutil.rmtree(tree)
    reports = []
    for n in range(3):
        reports += w.reconciled()["reports"]
        if n == 0:
            w.clock.advance(2 * 3600)
    assert [r["kind"] for r in reports] == ["adopted_gone"]
    assert w.g(["worktree", "list", "--porcelain"], w.solo).count("mine") == 1  # never touched
    w.no_network()


# -- what is not contained keeps the entry -------------------------------------------------------


def test_an_unmerged_worktree_is_kept_unpushed(w: NR) -> None:
    rec = w.made("--name", "one")
    work = w.commit("w1", wt_of(rec))
    kept_whole(w, rec, vanish_and_settle(w, rec), work)


def test_a_squash_merged_worktree_is_kept_unpushed(w: NR) -> None:
    rec = w.made("--name", "one")
    work = w.commit("w1", wt_of(rec))
    w.g(["merge", "-q", "--squash", rec["branch"]], w.solo)
    w.g(["commit", "-q", "-m", "squashed"], w.solo)
    kept_whole(w, rec, vanish_and_settle(w, rec), work)


def test_an_amended_commit_in_the_reflog_keeps_the_entry_even_when_head_is_merged(w: NR) -> None:
    rec = w.made("--name", "one")
    old = w.commit("w1", wt_of(rec))
    w.g(["commit", "-q", "--amend", "-m", "w1 amended"], wt_of(rec))
    new = w.g(["rev-parse", "HEAD"], wt_of(rec))
    assert new != old
    merge(w, rec)  # HEAD and the branch are contained; the reflog still names `old`
    got = vanish_and_settle(w, rec)
    kept_whole(w, rec, got, old)
    assert w.g(["rev-parse", f"refs/heads/{rec['branch']}"], w.solo) == new


def test_a_detached_commit_that_no_ref_names_keeps_the_entry(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    w.g(["checkout", "-q", "--detach"], tree)
    lost = w.commit("lost", tree)
    w.g(["checkout", "-q", rec["branch"]], tree)  # HEAD is contained again; `lost` is in the reflog
    kept_whole(w, rec, vanish_and_settle(w, rec), lost)


def test_pushed_does_not_count_for_a_repo_with_a_remote(w: NR) -> None:
    w.repo_cfg.update({"local_mode": True, "base": "main"})
    w.git_runner = None
    rec = w.wt("one")
    work = w.commit("w1", wt_of(rec))
    w.push_branch(wt_of(rec), rec["branch"])  # pushed, not merged into the local base
    w.git_runner = NoNetwork()
    reports = vanish_and_settle(w, rec)
    got = kept(reports, rec)
    assert got and got[0]["tip"] == work
    assert entry(rec) and "fetch_failed" not in [r["kind"] for r in reports]
    w.no_network()


def test_a_commit_on_another_local_branch_does_not_count(w: NR) -> None:
    rec = w.made("--name", "one")
    work = w.commit("w1", wt_of(rec))
    w.g(["branch", "side", work], w.solo)  # the old rule ("any local branch") would delete
    kept_whole(w, rec, vanish_and_settle(w, rec), work)


def test_an_unavailable_base_keeps_the_entry(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")
    head = w.g(["rev-parse", "HEAD"], wt_of(rec))
    w.vanish(rec)
    set_base(w, rec["id"], "refs/heads/renamed")  # missing: no fallback to the configured base
    got: list[dict[str, Any]] = []
    for n in range(3):
        got += w.reconciled()["reports"]
        if n == 0:
            w.clock.advance(2 * 3600)
    assert kept(got, rec) and kept(got, rec)[0]["tip"] == head
    assert "missing" in kept(got, rec)[0]["message"]
    assert entry(rec)
    w.g(["symbolic-ref", "refs/heads/alias", "refs/heads/main"], w.solo)
    set_base(w, rec["id"], "refs/heads/alias")
    assert "symbolic" in kept(w.reconciled()["reports"], rec)[0]["message"]
    assert entry(rec) and state(w, rec) == "missing"


def test_an_unset_base_keeps_the_entry(w: NR) -> None:
    w.repo_cfg.update({"local_mode": True})  # a remote, local mode, no base anywhere
    w.git_runner = None
    rec = w.wt("one")
    w.git_runner = NoNetwork()
    set_base(w, rec["id"], None)  # an `existing` branch records none
    reports = vanish_and_settle(w, rec)
    assert "unset" in kept(reports, rec)[0]["message"] and entry(rec)
    w.repo_cfg["base"] = "main"  # the way out: the configured base
    w.reconciled()
    assert not entry(rec) and state(w, rec) == "gone"
    w.no_network()


def test_a_base_of_the_records_own_branch_keeps_the_entry(w: NR) -> None:
    rec = w.made("--name", "one")
    w.vanish(rec)
    set_base(w, rec["id"], f"refs/heads/{rec['branch']}")
    got: list[dict[str, Any]] = []
    for n in range(3):
        got += w.reconciled()["reports"]
        if n == 0:
            w.clock.advance(2 * 3600)
    assert "same_branch" in kept(got, rec)[0]["message"] and entry(rec)


def test_a_locked_entry_is_kept_silently(w: NR) -> None:
    rec = w.made("--name", "one")
    w.g(["worktree", "lock", str(wt_of(rec))], w.solo)
    reports = vanish_and_settle(w, rec)
    assert not kept(reports, rec) and entry(rec) and state(w, rec) == "missing"


def test_a_stash_and_side_branches_do_not_matter_to_reconcile(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    (tree / "dirty.txt").write_text("x")
    w.g(["add", "."], tree)
    w.g(["stash", "-q"], tree)
    w.g(["branch", "spare", w.solo_sha], w.solo)
    vanish_and_settle(w, rec)
    assert not entry(rec) and state(w, rec) == "gone"


def test_gone_with_unpushed_means_the_branch_tip_is_not_contained(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    tree_obj = w.g(["rev-parse", "HEAD^{tree}"], tree)
    extra = w.g(["commit-tree", tree_obj, "-p", w.solo_sha, "-m", "extra"], tree)
    w.g(["update-ref", f"refs/heads/{rec['branch']}", extra], w.solo)
    w.g(["checkout", "-q", "--detach", "main"], tree)  # HEAD and the reflog are contained
    reports = vanish_and_settle(w, rec)
    assert not entry(rec) and state(w, rec) == "gone"
    gone = [r for r in reports if r["kind"] == "gone_with_unpushed"]
    assert gone and gone[0]["tip"] == extra and gone[0]["branch"] == rec["branch"]
    assert w.g(["rev-parse", f"refs/heads/{rec['branch']}"], w.solo) == extra
    w.no_network()


def test_dry_run_reports_the_deletion_and_deletes_nothing(w: NR) -> None:
    rec = w.made("--name", "one")
    w.vanish(rec)
    w.reconciled()  # the first observation
    w.clock.advance(2 * 3600)
    data = w.reconciled("--dry-run")
    assert w.actions(data) == [(rec["id"], "missing", "gone", "admin_entry_delete")]
    assert entry(rec) and state(w, rec) == "missing"
    w.no_network()


# -- races -----------------------------------------------------------------------------------


def test_a_base_reset_between_the_check_and_the_deletion_keeps_the_entry(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")
    work = w.commit("w1", wt_of(rec))
    w.g(["merge", "-q", "--ff-only", work], w.solo)
    before = w.g(["rev-parse", "main~1"], w.solo)
    w.vanish(rec)
    w.reconciled()
    w.clock.advance(2 * 3600)
    reads = {"n": 0}

    def second_read(sub: str, argv: list[str]) -> bool:
        if reads_base(sub, argv):
            reads["n"] += 1
        return reads["n"] == 2 and reads_base(sub, argv)

    spy = Hook(w, second_read, lambda: w.g(["update-ref", "refs/heads/main", before], w.solo))
    w.git_runner = spy
    data = w.reconciled()
    assert spy.fired == 1
    assert entry(rec) and state(w, rec) == "missing"
    assert not [c for c in data["changes"] if c["action"] == "admin_entry_delete"]
    w.git_runner = NoNetwork()


def merged_and_vanished(w: NR) -> dict[str, Any]:
    """A merged worktree whose directory is gone and which one run has already seen missing."""
    rec = w.made("--name", "one", "--detach")
    work = w.commit("w1", wt_of(rec))
    w.g(["merge", "-q", "--ff-only", work], w.solo)
    w.vanish(rec)
    w.reconciled()
    w.clock.advance(2 * 3600)
    return rec


def on_second_base_read(w: NR, act: Any) -> Hook:
    """A runner that runs ``act`` just before the second read of the base (the re-check in the
    clone lease; the first read is the verdict)."""
    reads = {"n": 0}

    def second_read(sub: str, argv: list[str]) -> bool:
        if reads_base(sub, argv):
            reads["n"] += 1
        return reads["n"] == 2 and reads_base(sub, argv)

    return Hook(w, second_read, act)


def kept_by_the_recheck(w: NR, rec: dict[str, Any], spy: Hook) -> None:
    w.git_runner = spy
    data = w.reconciled()
    assert spy.fired == 1
    assert entry(rec) and state(w, rec) == "missing"
    assert not [c for c in data["changes"] if c["action"] == "admin_entry_delete"]
    w.git_runner = NoNetwork()


def test_a_head_change_between_the_check_and_the_deletion_keeps_the_entry(w: NR) -> None:
    rec = merged_and_vanished(w)
    other = w.g(["commit-tree", "-p", w.solo_sha, "-m", "elsewhere", "main^{tree}"], w.solo)
    admin = Path(rec["admin_dir"])
    spy = on_second_base_read(w, lambda: w.g(["update-ref", "--no-deref", "HEAD", other], admin))
    kept_by_the_recheck(w, rec, spy)
    assert w.g(["rev-parse", "HEAD"], admin) == other


def test_a_reflog_append_between_the_check_and_the_deletion_keeps_the_entry(w: NR) -> None:
    rec = merged_and_vanished(w)
    head = w.g(["rev-parse", "HEAD"], w.solo)
    other = w.g(["commit-tree", "-p", head, "-m", "elsewhere", "main^{tree}"], w.solo)
    log = Path(rec["admin_dir"]) / "logs" / "HEAD"

    def append() -> None:  # a commit the base does not contain, named by the entry's HEAD reflog
        line = f"{head} {other} T <t@example.test> {int(time.time()) + 60} +0000\tcommit: x\n"
        with log.open("a") as f:
            f.write(line)

    kept_by_the_recheck(w, rec, on_second_base_read(w, append))
    assert other in log.read_text()


def test_an_unknown_repo_id_with_a_null_remote_record_is_kept_unpushed(w: NR) -> None:
    rec = w.made("--name", "one")
    head = w.g(["rev-parse", "HEAD"], wt_of(rec))  # contained in main: still never deleted
    w.update("UPDATE records SET repo = ? WHERE id = ?", "local/removed-from-config", rec["id"])
    reports = vanish_and_settle(w, rec, runs=4)
    got = kept(reports, rec)
    assert got and got[0]["tip"] == head, reports
    assert entry(rec) and state(w, rec) == "missing"
    w.no_network()


def test_a_missing_head_reflog_keeps_the_entry(w: NR) -> None:
    rec = w.made("--name", "one")
    head = w.g(["rev-parse", "HEAD"], wt_of(rec))  # merged: only the reflog stands in the way
    (Path(rec["admin_dir"]) / "logs" / "HEAD").unlink()
    got = kept(vanish_and_settle(w, rec), rec)
    assert got and got[0]["tip"] == head and "reflog" in got[0]["message"], got
    assert entry(rec) and state(w, rec) == "missing"
    w.no_network()


def test_an_unreadable_head_reflog_keeps_the_entry(w: NR) -> None:
    rec = w.made("--name", "one")
    (Path(rec["admin_dir"]) / "logs" / "HEAD").write_text("not a reflog line\n")
    got = kept(vanish_and_settle(w, rec), rec)
    assert got and "reflog" in got[0]["message"], got
    assert entry(rec) and state(w, rec) == "missing"
    w.no_network()


def test_submodule_git_dirs_and_per_worktree_refs_keep_the_entry_in_local_mode(w: NR) -> None:
    mod = w.made("--name", "mod")
    (Path(mod["admin_dir"]) / "modules").mkdir()
    refs = w.made("--name", "refs")
    bisect = Path(refs["admin_dir"]) / "refs" / "bisect"
    bisect.mkdir(parents=True)
    (bisect / "bad").write_text(w.solo_sha + "\n")
    for rec, text in ((mod, "submodule"), (refs, "per-worktree refs")):
        got = kept(vanish_and_settle(w, rec), rec)
        assert got and text in got[0]["message"], got
        assert entry(rec) and state(w, rec) == "missing"
    w.no_network()


def test_local_mode_never_touches_the_mirror_or_the_network_in_reconcile(w: NR) -> None:
    w.repo_cfg.update({"local_mode": True, "base": "main"})
    w.git_runner = None
    rec = w.wt("one")
    work = w.commit("w1", wt_of(rec))
    w.g(["merge", "-q", "--ff-only", work], w.clone)
    w.repo_cfg["clone_url"] = "file:///nonexistent/unreachable.git"  # a fetch would fail, loudly
    spy = NoNetwork()
    w.git_runner = spy
    before = sorted(
        (p, p.stat().st_mtime_ns) for p in (w.mirrors / "mirrors").rglob("*")
    )  # create built one
    assert before, "the mirror tree snapshot must not be empty"
    reports = vanish_and_settle(w, rec)
    assert not entry(rec) and state(w, rec) == "gone"
    assert "fetch_failed" not in [r["kind"] for r in reports]
    assert sorted((p, p.stat().st_mtime_ns) for p in (w.mirrors / "mirrors").rglob("*")) == before
    assert not {"fetch", "ls-remote", "clone"} & set(spy.subs())
    w.no_network()


# -- both modes, a remote now ------------------------------------------------------------------


def test_both_modes_in_one_run(w: NR) -> None:
    w.git_runner = None
    local = w.made("--name", "loc")
    other = w.wt("rem")  # a repo with a remote, local mode off: pushed counts
    w.push_branch(wt_of(other), other["branch"])
    w.vanish(local)
    w.vanish(other)
    for n in range(3):
        w.reconciled()
        if n == 0:
            w.clock.advance(2 * 3600)
    assert not entry(local) and not entry(other)
    assert state(w, local) == "gone" and state(w, other) == "gone"


def test_a_record_without_a_remote_whose_repo_has_one_is_kept_unpushed(w: NR) -> None:
    rec = w.made("--name", "one")
    head = w.g(["rev-parse", "HEAD"], wt_of(rec))  # contained in main: still never deleted
    w.solo_cfg.update({"remote": "origin", "local_mode": False})
    w.solo_cfg.pop("base", None)
    w.vanish(rec)
    reports: list[dict[str, Any]] = []
    for n in range(4):
        reports += w.reconciled()["reports"]
        if n == 0:
            w.clock.advance(2 * 3600)
    assert kept(reports, rec) and kept(reports, rec)[0]["tip"] == head
    assert entry(rec) and not list(w.mirrors.rglob("*.git"))
    w.no_network()


def test_a_record_made_with_a_remote_is_still_judged_by_the_base_in_local_mode(w: NR) -> None:
    w.repo_cfg.update({"local_mode": True, "base": "main"})
    w.git_runner = None
    rec = w.wt("one")
    work = w.commit("w1", wt_of(rec))
    w.g(["merge", "-q", "--ff-only", work], w.clone)  # a local merge, never pushed
    w.git_runner = NoNetwork()
    vanish_and_settle(w, rec)
    assert not entry(rec) and state(w, rec) == "gone"
    w.no_network()


def test_the_database_is_untouched_by_a_kept_entry(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    vanish_and_settle(w, rec)
    conn = sqlite3.connect(w.db)
    try:
        assert conn.execute("SELECT state FROM records WHERE id = ?", (rec["id"],)).fetchone()[
            0
        ] == ("missing")
    finally:
        conn.close()
