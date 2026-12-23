"""Removal in local mode (docs/interface.md, Local mode > Removal in local mode; issue #120).

Real git in isolated repositories (a private HOME), no network: the world is ``test_no_remote``'s,
whose runner fails the test on any network git command. ``solo`` is a repo with no remote; ``REPO``
is a repo with a remote that is switched to local mode.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import Spy as _Spy
from tests.schemacheck import validate
from tests.test_no_remote import NR, NoNetwork
from tests.vectorlib import GIT, PLAIN_ENV_BASE


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> NR:
    return NR(tmp_path, private_home).build()


# -- helpers ----------------------------------------------------------------------------------


def wt_of(rec: dict[str, Any]) -> Path:
    return Path(rec["path"])


def remove(w: NR, rid: str, *argv: str, human: bool = False) -> Any:
    return w.run("remove", rid, "--yes", *argv, human=human)


def refused(w: NR, r: Any, reason: str = "unmerged", code: int = 20) -> dict[str, Any]:
    err = w.error(r, "refused", code)
    assert err["reason"] == reason, err
    return err


def intact(w: NR, rec: dict[str, Any]) -> bool:
    state = w.rows("SELECT state FROM records WHERE id = ?", rec["id"])[0][0]
    return wt_of(rec).is_dir() and Path(rec["admin_dir"]).is_dir() and state == "active"


def has_branch(w: NR, rec: dict[str, Any], cwd: Path | None = None) -> bool:
    out = w.g(["for-each-ref", "--format=%(refname)", f"refs/heads/{rec['branch']}"], cwd or w.solo)
    return bool(out)


def merge(w: NR, rec: dict[str, Any], *argv: str) -> str:
    """Merge the worktree's branch into ``main`` of the clone, with git."""
    w.g(["merge", "-q", "--no-edit", *argv, rec["branch"]], w.solo)
    return w.g(["rev-parse", "HEAD"], w.solo)


def details(err: dict[str, Any], check: str) -> list[dict[str, Any]]:
    return err["checks"][check]["details"]


def audit_lines(w: NR) -> list[dict[str, Any]]:
    p = w.home / ".local" / "state" / "wtctl" / "audit.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


def status(w: NR, rid: str, *argv: str) -> dict[str, Any]:
    r = w.run("status", rid, *argv)
    assert r.code == 0, (r.out, r.err)
    validate("wtctl/cli/status.json", r.json())
    return r.json()


def hook_git(w: NR, *commands: list[str], name: str = "hook.sh") -> None:
    """A ``pre-remove`` hook that runs real git commands (it fires between steps 6 and 9)."""
    script = w.tmp / name
    lines = [f"{GIT} {' '.join(argv)} || exit 1" for argv in commands]
    script.write_text("#!/bin/sh\n" + "\n".join(lines) + "\n")
    script.chmod(0o755)
    w.top["hooks"] = {"pre-remove": [{"cmd": str(script)}]}


class Hook(_Spy):
    """A git runner that runs ``act`` (real git, outside the gateway) once, just before the first
    command that ``when`` accepts, and forwards everything else."""

    def __init__(self, w: NR, when: Any, act: Any, *, times: int = 1) -> None:
        self.fired = 0

        def before(sub: str, argv: list[str], kw: dict[str, Any]) -> Any:
            if sub in NETWORK:
                raise AssertionError(f"network git command: {argv}")
            if self.fired < times and when(sub, argv):
                self.fired += 1
                act()
            return None

        super().__init__(before=before)


NETWORK = {"fetch", "clone", "ls-remote", "push", "pull", "remote", "fetch-pack"}


def reads_base(sub: str, argv: list[str]) -> bool:
    return sub == "for-each-ref" and any("%(objecttype) %(objectname)" in a for a in argv)


# -- acceptance: the basic cycle -----------------------------------------------------------------


def test_merged_work_is_removed_and_its_branch_deleted_without_a_remote(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    tip = merge(w, rec)
    r = remove(w, rec["id"])
    assert r.code == 0, (r.out, r.err)
    data = r.json()
    validate("wtctl/cli/remove.json", data)
    assert data["branch_deleted"] is True and data["branch_kept_reason"] is None
    assert data["checks"]["fetch"]["status"] == "skipped"
    assert not wt_of(rec).exists() and not Path(rec["admin_dir"]).exists()
    assert not has_branch(w, rec)
    assert w.g(["rev-parse", "main"], w.solo) == tip  # nothing but the branch was touched
    w.no_network()
    by_action = {a["action"]: a for a in audit_lines(w)}
    assert by_action["remove"]["inputs"]["base"] == "refs/heads/main"
    assert by_action["remove"]["inputs"]["base_sha"] == tip
    assert by_action["branch_delete"]["inputs"]["base_sha"] == tip
    for a in audit_lines(w):
        validate("wtctl/audit.json", a)


def test_a_worktree_with_no_commits_is_contained_in_the_base(w: NR) -> None:
    rec = w.made("--name", "one")
    assert remove(w, rec["id"]).code == 0
    assert not has_branch(w, rec)


def test_unmerged_commits_refuse_and_nothing_is_removed_without_a_tty(w: NR) -> None:
    rec = w.made("--name", "one")
    work = w.commit("w1", wt_of(rec))
    r = w.run("remove", rec["id"])  # no --yes, no TTY, no human: the refusal comes first
    err = refused(w, r)
    assert details(err, "unpushed_head") == [{"sha": work, "detail": "not_reachable"}]
    assert "not merged into refs/heads/main" in err["message"]
    assert "squash or rebase merge" in err["message"] and "does not count" in err["message"]
    assert "not pushed" not in err["message"]
    assert intact(w, rec) and has_branch(w, rec)
    w.no_network()


def test_a_forced_removal_of_unmerged_work_warns_not_merged_and_keeps_the_branch(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    forced = remove(w, rec["id"], "--force", human=True)
    assert forced.code == 0, (forced.out, forced.err)
    assert forced.json()["branch_kept_reason"] == "unpushed"  # only the refusal reason is renamed
    warnings = forced.json()["warnings"]
    assert any("was kept: it is not merged into refs/heads/main" in x for x in warnings), warnings
    assert not any("not contained" in x for x in warnings)
    assert has_branch(w, rec)


def test_squash_merge_refuses(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    w.commit("w2", wt_of(rec))
    w.g(["merge", "-q", "--squash", rec["branch"]], w.solo)
    w.g(["commit", "-q", "-m", "squashed"], w.solo)
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_head")[0]["detail"] == "not_reachable"
    assert intact(w, rec) and has_branch(w, rec)


def test_a_rebase_copy_refuses(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    w.commit("m1", w.solo)  # else the copy is the very same commit (same second, same author)
    w.g(["cherry-pick", rec["branch"]], w.solo)  # a copy of the commit lands on the base
    refused(w, remove(w, rec["id"]))
    assert intact(w, rec)


def test_a_fast_forward_and_a_merge_commit_both_contain_the_work(w: NR) -> None:
    ff = w.made("--name", "ff")
    w.commit("a", wt_of(ff))
    merge(w, ff)  # fast-forward
    mc = w.made("--name", "mc")
    w.commit("b", wt_of(mc))
    w.commit("c", w.solo)  # main moved on: this merge makes a merge commit
    merge(w, mc, "--no-ff")
    assert remove(w, ff["id"]).code == 0
    assert remove(w, mc["id"]).code == 0
    assert not has_branch(w, ff) and not has_branch(w, mc)


def test_a_base_that_moved_on_past_the_merge_still_contains_the_work(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    merge(w, rec)
    w.commit("later", w.solo)
    assert remove(w, rec["id"]).code == 0


def test_status_of_a_worktree_without_a_remote(w: NR) -> None:
    rec = w.made("--name", "one")
    data = status(w, rec["id"])
    assert data["would_remove"] is True and data["reason"] is None
    assert data["checks"]["fetch"]["status"] == "skipped"  # which does not make it null
    work = w.commit("w1", wt_of(rec))
    data = status(w, rec["id"])
    assert data["would_remove"] is False and data["reason"] == "unmerged"
    assert data["checks"]["unpushed_head"]["details"] == [{"sha": work, "detail": "not_reachable"}]
    merge(w, rec)
    assert status(w, rec["id"])["would_remove"] is True
    dry = w.run("remove", rec["id"], "--dry-run")
    assert dry.code == 0 and dry.json()["would_remove"] is True and wt_of(rec).is_dir()
    w.no_network()


# -- with a remote -------------------------------------------------------------------------------


def with_remote(w: NR, name: str = "one") -> dict[str, Any]:
    """A worktree of ``REPO`` (it has a remote) in local mode."""
    w.repo_cfg.update({"local_mode": True, "base": "main"})
    w.git_runner = None  # create refreshes the mirror: network git is allowed there
    rec = w.wt(name)
    w.git_runner = NoNetwork()  # removal and status never use the network
    return rec


def used_the_mirror(w: NR) -> bool:
    assert isinstance(w.git_runner, NoNetwork)
    return any("/mirrors/" in a for _, argv in w.git_runner.calls for a in argv)


def test_pushed_but_unmerged_refuses_in_local_mode(w: NR) -> None:
    rec = with_remote(w)
    work = w.commit("w1", wt_of(rec))
    w.g(["push", "-q", str(w.remote), f"HEAD:refs/heads/{rec['branch']}"], wt_of(rec))
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_head") == [{"sha": work, "detail": "not_reachable"}]
    assert intact(w, rec) and has_branch(w, rec, w.clone)


def test_pushed_and_merged_locally_works_offline(w: NR, tmp_path: Path) -> None:
    rec = with_remote(w)
    w.commit("w1", wt_of(rec))
    w.g(["merge", "-q", "--no-edit", rec["branch"]], w.clone)
    gone = tmp_path / "remote-moved-away"
    shutil.move(str(w.remote), str(gone))  # the remote is unreachable
    r = remove(w, rec["id"])
    assert r.code == 0, (r.out, r.err)
    assert r.json()["checks"]["fetch"]["status"] == "skipped"
    assert not has_branch(w, rec, w.clone)
    assert not used_the_mirror(w)  # no mirror was created, refreshed or read


def test_local_mode_never_refreshes_the_mirror_in_status_and_remove(w: NR) -> None:
    rec = with_remote(w)
    status(w, rec["id"])
    w.run("remove", rec["id"], "--dry-run")
    assert not used_the_mirror(w)
    assert "fetch" not in w.git_runner.subs()
    assert "ls-remote" not in w.git_runner.subs()


def test_local_mode_off_is_unchanged_pushed_but_unmerged_is_removable(w: NR) -> None:
    w.git_runner = None  # the pushed test needs the mirror: network git is allowed here
    rec = w.wt("one")  # REPO without local_mode
    w.commit("w1", wt_of(rec))
    w.g(["push", "-q", str(w.remote), f"HEAD:refs/heads/{rec['branch']}"], wt_of(rec))
    r = remove(w, rec["id"])
    assert r.code == 0, (r.out, r.err)


# -- --merged-head -------------------------------------------------------------------------------


@pytest.mark.parametrize("cmd", [("status",), ("remove", "--dry-run"), ("remove",)])
def test_merged_head_exits_2_in_local_mode_and_changes_nothing(w: NR, cmd: tuple[str, ...]) -> None:
    rec = w.made("--name", "one")
    work = w.commit("w1", wt_of(rec))
    merge(w, rec)
    argv = [*cmd, rec["id"], "--merged-head", work]
    if cmd == ("remove",):
        argv.append("--yes")
    r = w.run(*argv, human=True)
    err = w.error(r, "usage", 2)
    assert "--merged-head" in err["message"]
    assert intact(w, rec) and has_branch(w, rec)


def test_merged_head_with_a_remote_in_local_mode_exits_2_too(w: NR) -> None:
    rec = with_remote(w)
    work = w.commit("w1", wt_of(rec))
    r = w.run("remove", rec["id"], "--merged-head", work, "--yes")
    w.error(r, "usage", 2)
    assert intact(w, rec)


# -- detached HEAD -------------------------------------------------------------------------------


def test_an_unmerged_detached_head_refuses(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")
    work = w.commit("w1", wt_of(rec))
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_head") == [{"sha": work, "detail": "not_reachable"}]
    assert intact(w, rec)


def test_a_merged_detached_head_is_removed(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")
    work = w.commit("w1", wt_of(rec))
    w.g(["merge", "-q", "--ff-only", work], w.solo)
    assert remove(w, rec["id"]).code == 0


# -- the base ------------------------------------------------------------------------------------


def base_unavailable(err: dict[str, Any], problem: str, ref: str | None, head: str) -> None:
    assert details(err, "unpushed_head") == [
        {"sha": head, "detail": "base_unavailable", "base": ref, "base_problem": problem}
    ]


def test_a_deleted_base_refuses_and_a_forced_removal_keeps_the_branch(w: NR) -> None:
    w.g(["branch", "stack", "main"], w.solo)
    rec = w.made("--name", "child", "--base", "stack")
    assert rec["base"] == "refs/heads/stack"
    head = w.commit("w1", wt_of(rec))
    merge_target = w.g(["rev-parse", "main"], w.solo)
    w.g(["merge", "-q", "--ff-only", rec["branch"]], w.solo)  # the child's work is in main
    assert w.g(["rev-parse", "main"], w.solo) != merge_target
    w.g(["branch", "-D", "stack"], w.solo)  # the parent was merged and its branch deleted
    err = refused(w, remove(w, rec["id"]))
    base_unavailable(err, "missing", "refs/heads/stack", head)  # no fallback to the configured one
    # the reason stays `unmerged`; the message names the unavailable base, not a merge advice
    assert err["message"].startswith(f"{rec['id']} has commits whose containment cannot be checked")
    assert "the base refs/heads/stack is unavailable (missing)" in err["message"]
    assert "squash or rebase merge" not in err["message"]
    assert "not merged into" not in err["message"]
    assert intact(w, rec)
    forced = remove(w, rec["id"], "--force", human=True)
    assert forced.code == 0, (forced.out, forced.err)
    assert forced.json()["branch_deleted"] is False
    assert forced.json()["branch_kept_reason"] == "unpushed"
    assert has_branch(w, rec)  # its commits stay reachable
    assert not wt_of(rec).exists()


def test_base_problems_same_branch_and_symbolic(w: NR) -> None:
    rec = w.made("--name", "one")
    head = w.g(["rev-parse", "HEAD"], wt_of(rec))
    upper = "refs/heads/" + rec["branch"].upper()
    set_base(w, rec["id"], upper)  # case-folded: the same branch
    err = refused(w, remove(w, rec["id"]))
    base_unavailable(err, "same_branch", upper, head)
    set_base(w, rec["id"], "refs/heads/alias")
    w.g(["symbolic-ref", "refs/heads/alias", "refs/heads/main"], w.solo)
    err = refused(w, remove(w, rec["id"]))
    base_unavailable(err, "symbolic", "refs/heads/alias", head)
    assert intact(w, rec) and has_branch(w, rec)


def test_a_base_with_neither_a_record_nor_a_config_is_unset(w: NR) -> None:
    w.repo_cfg.update({"local_mode": True})  # a remote, no `base`: the default branch is used
    w.git_runner = None
    rec = w.wt("one")
    assert rec["base"] == "refs/heads/main"
    w.git_runner = NoNetwork()
    head = w.g(["rev-parse", "HEAD"], wt_of(rec))
    set_base(w, rec["id"], None)  # an `existing` branch records none
    err = refused(w, remove(w, rec["id"]))
    base_unavailable(err, "unset", None, head)
    assert "the local base is unavailable (unset)" in err["message"]
    assert "squash or rebase merge" not in err["message"]
    assert intact(w, rec)
    w.repo_cfg["base"] = "main"  # setting the base in the config is the way out
    assert remove(w, rec["id"]).code == 0


def test_a_recorded_base_that_is_gone_is_not_replaced_by_the_configured_one(w: NR) -> None:
    rec = w.made("--name", "one")
    head = w.g(["rev-parse", "HEAD"], wt_of(rec))
    set_base(w, rec["id"], "refs/heads/renamed-away")
    err = refused(w, remove(w, rec["id"]))  # main exists and contains head, and still refuses
    base_unavailable(err, "missing", "refs/heads/renamed-away", head)


def test_the_base_name_is_compared_byte_for_byte(w: NR) -> None:
    rec = w.made("--name", "one")
    set_base(w, rec["id"], "refs/heads/MAIN")
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_head")[0]["base_problem"] == "missing"


def test_a_base_that_points_at_a_tag_object_is_missing(w: NR) -> None:
    rec = w.made("--name", "one")
    w.g(["tag", "-a", "-m", "t", "tagged", "main"], w.solo)
    tag_obj = w.g(["rev-parse", "tagged"], w.solo)
    (w.solo / ".git" / "refs" / "heads" / "tagged").write_text(tag_obj + "\n")  # git refuses it
    set_base(w, rec["id"], "refs/heads/tagged")
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_head")[0]["base_problem"] == "missing"


def set_base(w: NR, rid: str, base: str | None) -> None:
    import sqlite3

    conn = sqlite3.connect(w.db)
    conn.execute("UPDATE records SET base = ? WHERE id = ?", (base, rid))
    conn.commit()
    conn.close()


def test_an_unavailable_base_is_overridden_by_a_human_force_only(w: NR) -> None:
    rec = w.made("--name", "one")
    set_base(w, rec["id"], "refs/heads/gone")
    r = remove(w, rec["id"], "--force")  # not a human: exit 2
    assert r.code == 2, (r.out, r.err)
    assert intact(w, rec)
    r = remove(w, rec["id"], "--force", human=True)
    assert r.code == 0, (r.out, r.err)
    assert r.json()["overridden"] == ["unpushed_head"]
    assert has_branch(w, rec)  # kept
    assert r.json()["branch_kept_reason"] == "unpushed"


def test_status_reports_the_unavailable_base(w: NR) -> None:
    rec = w.made("--name", "one")
    set_base(w, rec["id"], "refs/heads/gone")
    data = status(w, rec["id"])
    assert data["would_remove"] is False and data["reason"] == "unmerged"
    assert data["checks"]["unpushed_head"]["details"][0]["detail"] == "base_unavailable"


# -- stash, side branches ------------------------------------------------------------------------


def test_a_stash_of_unmerged_work_refuses_as_dirty(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    w.commit("w1", tree)
    (tree / "w1.txt").write_text("edited")
    w.g(["stash", "-q"], tree)
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert details(err, "stash")[0]["ref"] == "stash@{0}"
    assert intact(w, rec)


def test_a_stash_is_never_skipped_for_lack_of_tips(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    (tree / "c1.txt").write_text("edited")
    w.g(["stash", "-q"], tree)
    data = status(w, rec["id"])
    assert data["checks"]["stash"]["status"] in ("pass", "fail")


def test_an_unmerged_side_branch_refuses(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    w.g(["checkout", "-q", "-b", "side"], tree)
    side = w.commit("sd", tree)
    w.g(["checkout", "-q", rec["branch"]], tree)
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_branches") == [
        {"branch": "side", "sha": side, "detail": "not_reachable"}
    ]
    w.g(["merge", "-q", "--ff-only", "side"], w.solo)
    assert remove(w, rec["id"]).code == 0


# -- abandoned commits ----------------------------------------------------------------------------


def test_a_commit_made_on_a_detached_head_and_then_left_refuses(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")
    tree = wt_of(rec)
    main = w.g(["rev-parse", "main"], w.solo)
    lost = w.commit("lost", tree)
    w.g(["checkout", "-q", "--detach", main], tree)  # leave it: HEAD is contained again
    assert w.g(["rev-parse", "HEAD"], tree) == main
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_branches") == [
        {"branch": None, "sha": lost, "detail": "not_reachable"}
    ]
    assert "tag" in err["message"] and "rescue branch" in err["message"]
    assert "not merged into refs/heads/main" in err["message"]
    assert "tag the reported sha or merge it into the base" in err["message"]
    assert "squash or rebase merge" in err["message"]
    assert intact(w, rec)
    # a rescue branch does not clear it: the side-branch check now needs it contained
    w.g(["branch", "rescue", lost], w.solo)
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_branches") == [
        {"branch": "rescue", "sha": lost, "detail": "not_reachable"}
    ]
    w.g(["branch", "-D", "rescue"], w.solo)
    # a tag clears it
    w.g(["tag", "keep-lost", lost], w.solo)
    assert remove(w, rec["id"]).code == 0
    assert w.g(["rev-parse", "keep-lost"], w.solo) == lost


def test_a_commit_that_a_merge_into_the_base_keeps_clears_the_abandoned_check(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")
    tree = wt_of(rec)
    main = w.g(["rev-parse", "main"], w.solo)
    lost = w.commit("lost", tree)
    w.g(["checkout", "-q", "--detach", main], tree)
    refused(w, remove(w, rec["id"]))
    w.g(["merge", "-q", "--ff-only", lost], w.solo)
    assert remove(w, rec["id"]).code == 0


def test_the_abandoned_check_is_not_fooled_by_the_head_reflogs_of_worktrees(w: NR) -> None:
    """``rev-list --reflog`` would count this worktree's own HEAD reflog (and a sibling's) as a
    keeper; the commit is only in HEAD reflogs, so it must still refuse."""
    rec = w.made("--name", "one", "--detach")
    sibling = w.made("--name", "two", "--detach")
    tree = wt_of(rec)
    main = w.g(["rev-parse", "main"], w.solo)
    lost = w.commit("lost", tree)
    w.g(["checkout", "-q", "--detach", main], tree)
    w.g(["checkout", "-q", "--detach", lost], wt_of(sibling))  # the sibling's HEAD reflog has it
    refused(w, remove(w, rec["id"]))


def test_a_commit_amended_away_on_the_worktree_branch_refuses_until_it_is_kept(w: NR) -> None:
    """The branch's own reflog is deleted with the branch, so it keeps nothing."""
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    old = w.commit("w1", tree)
    w.g(["commit", "-q", "--amend", "-m", "w1 again"], tree)  # the old commit: reflogs only
    merge(w, rec)
    err = refused(w, remove(w, rec["id"]))
    assert {"branch": None, "sha": old, "detail": "not_reachable"} in details(
        err, "unpushed_branches"
    )
    assert intact(w, rec) and has_branch(w, rec)
    w.g(["tag", "old", old], w.solo)
    assert remove(w, rec["id"]).code == 0


def test_a_commit_reset_away_on_the_worktree_branch_refuses_until_it_is_kept(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    w.commit("w1", tree)
    lost = w.commit("w2", tree)
    w.g(["reset", "-q", "--hard", "HEAD~1"], tree)
    merge(w, rec)
    err = refused(w, remove(w, rec["id"]))
    assert {"branch": None, "sha": lost, "detail": "not_reachable"} in details(
        err, "unpushed_branches"
    )
    w.g(["tag", "lost", lost], w.solo)
    assert remove(w, rec["id"]).code == 0


def test_a_commit_named_by_another_branch_reflog_is_still_kept(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    old = w.commit("w1", tree)
    w.g(["branch", "keeper", old], w.solo)  # its reflog names the commit
    w.g(["branch", "-f", "keeper", "main"], w.solo)  # ...and then moves away from it
    w.g(["commit", "-q", "--amend", "-m", "w1 again"], tree)
    merge(w, rec)
    assert remove(w, rec["id"]).code == 0


def test_an_aborted_rebase_leaves_a_copy_that_refuses_even_when_the_branch_merged(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    w.commit("w1", tree)
    w.commit("m1", w.solo)  # main moved: the rebase makes copies
    env = {**PLAIN_ENV_BASE, "HOME": str(w.home)}
    r = subprocess.run(
        [GIT, "rebase", "-x", "false", "main"], cwd=tree, env=env, capture_output=True, check=False
    )
    assert r.returncode != 0  # stopped on the exec: HEAD is the copy
    copy = w.g(["rev-parse", "HEAD"], tree)
    w.g(["rebase", "--abort"], tree)
    assert w.g(["rev-parse", "HEAD"], tree) != copy
    merge(w, rec)  # the original branch is merged afterwards
    err = refused(w, remove(w, rec["id"]))
    assert {"branch": None, "sha": copy, "detail": "not_reachable"} in details(
        err, "unpushed_branches"
    )
    w.g(["tag", "copy", copy], w.solo)  # a tag is the way out
    assert remove(w, rec["id"]).code == 0


def test_reflogs_that_are_turned_off_fail_the_abandoned_check(w: NR) -> None:
    w.g(["config", "core.logAllRefUpdates", "false"], w.solo)
    rec = w.made("--name", "one")
    err = refused(w, remove(w, rec["id"]))
    assert {"branch": None, "sha": None, "detail": "reflog_unavailable"} in details(
        err, "unpushed_branches"
    )
    assert intact(w, rec)


def test_a_per_worktree_ref_that_keeps_a_commit_is_checked(w: NR) -> None:
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    lost = w.commit("lost", tree)
    w.g(["reset", "-q", "--hard", "HEAD~1"], tree)
    w.g(["update-ref", "refs/worktree/note", lost], tree)  # below <admin_dir>/refs, deleted with it
    w.g(["reflog", "expire", "--expire=now", "--all"], w.solo)  # the branch reflog forgot it
    # the HEAD reflog is gone too: it is the other, fail-safe, way to refuse
    err = refused(w, remove(w, rec["id"]))
    assert any(
        d["detail"] in ("reflog_unavailable", "not_reachable")
        for d in details(err, "unpushed_branches")
    )


# -- nested repositories and submodules ------------------------------------------------------------


def test_a_submodule_in_a_worktree_without_a_remote_refuses(w: NR, tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    w.g(["init", "-q", "-b", "main"], sub)
    w.commit("s", sub)
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    w.g(["-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "mod"], tree)
    w.g(["commit", "-q", "-m", "add submodule"], tree)
    # a new submodule git dir is a repo-config baseline change: a human accepts it
    assert w.run("baseline", "accept", rec["id"], "--yes", human=True).code == 0
    merge(w, rec)  # the superproject is contained; the submodule's commits cannot be vouched for
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert any(d["detail"] == "submodule" for d in details(err, "nested_repos"))
    assert intact(w, rec)
    forced = remove(w, rec["id"], "--force", human=True)  # a human may override it
    assert forced.code == 0, (forced.out, forced.err)


def test_an_uninitialized_gitlink_does_not_refuse(w: NR, tmp_path: Path) -> None:
    sub = tmp_path / "sub"
    sub.mkdir()
    w.g(["init", "-q", "-b", "main"], sub)
    sha = w.commit("s", sub)
    rec = w.made("--name", "one")
    tree = wt_of(rec)
    w.g(["update-index", "--add", "--cacheinfo", f"160000,{sha},mod"], tree)
    w.g(["commit", "-q", "-m", "gitlink only"], tree)
    (tree / "mod").mkdir()
    merge(w, rec)
    assert remove(w, rec["id"]).code == 0


# -- the moving base ------------------------------------------------------------------------------


def test_a_base_reset_between_the_checks_and_the_deletion_refuses(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    before = w.g(["rev-parse", "main"], w.solo)
    merge(w, rec)
    hook_git(w, ["-C", str(w.solo), "update-ref", "refs/heads/main", before])  # step 8
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_head")[0]["detail"] == "not_reachable"
    assert "is no longer merged into refs/heads/main" in err["message"]  # step 9's own text
    assert "not pushed" not in err["message"]
    assert intact(w, rec) and has_branch(w, rec)
    assert w.g(["rev-parse", "main"], w.solo) == before


def test_a_base_reset_also_refuses_under_force(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    before = w.g(["rev-parse", "main"], w.solo)
    merge(w, rec)
    hook_git(w, ["-C", str(w.solo), "update-ref", "refs/heads/main", before])
    err = refused(w, remove(w, rec["id"], "--force", human=True))
    assert details(err, "unpushed_head")[0]["detail"] == "not_reachable"
    assert intact(w, rec)


def test_a_base_deleted_between_the_checks_and_the_deletion_refuses(w: NR) -> None:
    w.g(["branch", "stack", "main"], w.solo)
    rec = w.made("--name", "child", "--base", "stack")
    w.commit("w1", wt_of(rec))
    w.g(["update-ref", "refs/heads/stack", rec["branch"]], w.solo)  # the parent took the work
    hook_git(w, ["-C", str(w.solo), "branch", "-D", "stack"])
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_head")[0]["detail"] == "base_unavailable"
    assert intact(w, rec)


def test_a_base_made_symbolic_between_the_checks_and_the_deletion_refuses(w: NR) -> None:
    w.g(["branch", "stack", "main"], w.solo)
    rec = w.made("--name", "child", "--base", "stack")
    w.commit("w1", wt_of(rec))
    w.g(["update-ref", "refs/heads/stack", rec["branch"]], w.solo)
    hook_git(
        w,
        ["-C", str(w.solo), "branch", "-D", "stack"],  # a symbolic ref can only replace it
        ["-C", str(w.solo), "symbolic-ref", "refs/heads/stack", "refs/heads/main"],
    )
    err = refused(w, remove(w, rec["id"]))
    assert details(err, "unpushed_head")[0]["detail"] == "base_unavailable"
    assert intact(w, rec)


def test_head_is_checked_again_before_the_admin_entry_is_deleted(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")
    tree = wt_of(rec)
    work = w.commit("w1", tree)
    w.g(["merge", "-q", "--ff-only", work], w.solo)
    before = w.g(["rev-parse", "main~1"], w.solo)

    def reset() -> None:
        w.g(["update-ref", "refs/heads/main", before], w.solo)

    # the tree is gone (step 9 deleted it) when the base is read for the last time
    spy = Hook(w, lambda sub, argv: reads_base(sub, argv) and not tree.exists(), reset)
    w.git_runner = spy
    r = remove(w, rec["id"])
    assert spy.fired == 1
    err = w.error(r, "partial", 1)
    assert Path(rec["admin_dir"]).is_dir() and not tree.exists()  # the admin HEAD keeps the commit
    assert err["details"]["remaining"] == [rec["admin_dir"]]
    row = w.rows("SELECT state, last_error FROM records WHERE id = ?", rec["id"])[0]
    assert row["state"] == "partial" and work in row["last_error"]
    assert w.g(["rev-parse", "HEAD"], Path(rec["admin_dir"])) == work
    w.git_runner = None


def partial_after_a_base_reset(w: NR) -> tuple[dict[str, Any], str]:
    """A removal that stopped before the admin entry (the base moved away from HEAD while the tree
    was deleted); returns the record and the commit that only the admin entry's HEAD keeps."""
    rec = w.made("--name", "one", "--detach")
    tree = wt_of(rec)
    work = w.commit("w1", tree)
    w.g(["merge", "-q", "--ff-only", work], w.solo)
    before = w.g(["rev-parse", "main~1"], w.solo)
    spy = Hook(
        w,
        lambda sub, argv: reads_base(sub, argv) and not tree.exists(),
        lambda: w.g(["update-ref", "refs/heads/main", before], w.solo),
    )
    w.git_runner = spy
    w.error(remove(w, rec["id"]), "partial", 1)
    w.git_runner = None
    assert spy.fired == 1 and Path(rec["admin_dir"]).is_dir()
    return rec, work


def test_a_rerun_after_a_partial_refuses_while_the_admin_head_is_unsecured(w: NR) -> None:
    rec, work = partial_after_a_base_reset(w)
    err = refused(w, remove(w, rec["id"], human=True))
    assert {"sha": work, "detail": "not_reachable"} in details(err, "unpushed_head")
    assert Path(rec["admin_dir"]).is_dir()
    assert w.rows("SELECT state FROM records WHERE id = ?", rec["id"])[0][0] == "partial"
    assert w.g(["rev-parse", "HEAD"], Path(rec["admin_dir"])) == work


def test_a_rerun_after_a_partial_completes_once_the_commit_is_secured(w: NR) -> None:
    rec, work = partial_after_a_base_reset(w)
    w.g(["tag", "keep", work], w.solo)
    assert remove(w, rec["id"], human=True).code == 0
    assert not Path(rec["admin_dir"]).exists()
    assert w.g(["for-each-ref", "--contains", work, "--format=%(refname)"], w.solo)


def test_a_rerun_after_a_partial_completes_under_force(w: NR) -> None:
    rec, _work = partial_after_a_base_reset(w)
    assert remove(w, rec["id"], "--force", human=True).code == 0
    assert not Path(rec["admin_dir"]).exists()


def test_a_rerun_on_a_partial_record_refuses_unmerged_with_the_admin_entry_text(w: NR) -> None:
    rec, work = partial_after_a_base_reset(w)
    err = refused(w, remove(w, rec["id"], human=True))
    assert f"holds {work}" in err["message"]
    assert "neither merged into the local base nor kept by a branch" in err["message"]
    assert "not pushed" not in err["message"]
    assert Path(rec["admin_dir"]).is_dir()


def test_abandoned_commits_are_checked_again_before_the_admin_entry_is_deleted(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")
    tree = wt_of(rec)
    main0 = w.g(["rev-parse", "main"], w.solo)
    lost = w.commit("lost", tree)
    w.g(["checkout", "-q", "--detach", main0], tree)  # HEAD is contained; `lost` is left behind
    w.g(["merge", "-q", "--ff-only", lost], w.solo)  # the base keeps it, for now

    def reset_and_forget() -> None:  # main's reflog would name `lost`: expire it, then reset
        w.g(["reflog", "expire", "--expire=now", "refs/heads/main"], w.solo)
        w.g(["update-ref", "refs/heads/main", main0], w.solo)

    spy = Hook(w, lambda sub, argv: reads_base(sub, argv) and not tree.exists(), reset_and_forget)
    w.git_runner = spy
    r = remove(w, rec["id"])
    assert spy.fired == 1
    err = w.error(r, "partial", 1)
    w.git_runner = None
    assert Path(rec["admin_dir"]).is_dir() and err["details"]["remaining"] == [rec["admin_dir"]]
    row = w.rows("SELECT state, last_error FROM records WHERE id = ?", rec["id"])[0]
    assert row["state"] == "partial" and "secure" in row["last_error"]
    assert "no longer contained in it or kept by a reference" in row["last_error"]


def test_the_branch_deletion_verifies_the_base_and_retries_when_it_only_advanced(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    merge(w, rec)

    def advance() -> None:
        w.commit("adv", w.solo)

    spy = Hook(w, lambda sub, argv: sub == "update-ref" and "--stdin" in argv, advance)
    w.git_runner = spy
    r = remove(w, rec["id"])
    assert r.code == 0, (r.out, r.err)
    assert spy.fired == 1 and r.json()["branch_deleted"] is True
    assert not has_branch(w, rec)
    new_tip = w.g(["rev-parse", "main"], w.solo)
    bd = [a for a in audit_lines(w) if a["action"] == "branch_delete"][0]
    assert bd["inputs"]["base_sha"] == new_tip  # the sha the successful transaction verified
    validate("wtctl/audit.json", bd)


def test_the_branch_is_kept_when_the_base_moved_away_from_it(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    before = w.g(["rev-parse", "main"], w.solo)
    merge(w, rec)

    def reset() -> None:
        w.g(["update-ref", "refs/heads/main", before], w.solo)

    spy = Hook(w, lambda sub, argv: sub == "update-ref" and "--stdin" in argv, reset)
    w.git_runner = spy
    r = remove(w, rec["id"])
    assert r.code == 0, (r.out, r.err)  # the worktree went (HEAD was contained when it did)
    assert r.json()["branch_deleted"] is False and r.json()["branch_kept_reason"] == "unpushed"
    assert has_branch(w, rec)
    assert any("kept" in x for x in r.json()["warnings"])


def test_the_transaction_gives_up_after_three_attempts(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    merge(w, rec)
    n = 0

    def advance() -> None:
        nonlocal n
        n += 1
        w.commit(f"adv{n}", w.solo)

    spy = Hook(w, lambda sub, argv: sub == "update-ref" and "--stdin" in argv, advance, times=10)
    w.git_runner = spy
    r = remove(w, rec["id"])
    assert r.code == 0, (r.out, r.err)
    assert n == 3 and r.json()["branch_deleted"] is False  # three transactions, then it keeps
    assert has_branch(w, rec)


def test_a_branch_that_moved_is_kept_not_deleted(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    merge(w, rec)

    def move() -> None:
        w.g(["update-ref", f"refs/heads/{rec['branch']}", w.g(["rev-parse", "main~1"], w.solo)],
            w.solo)  # fmt: skip

    spy = Hook(w, lambda sub, argv: sub == "update-ref" and "--stdin" in argv, move)
    w.git_runner = spy
    r = remove(w, rec["id"])
    assert r.json()["branch_deleted"] is False and has_branch(w, rec)
    assert n_updates(spy) == 1  # not retried: the base did not move


def n_updates(spy: _Spy) -> int:
    return sum(1 for sub, argv in spy.calls if sub == "update-ref" and "--stdin" in argv)


def test_a_branch_that_became_symbolic_is_kept_and_its_target_survives(w: NR) -> None:
    rec = w.made("--name", "one", "--detach")  # detached: the branch is not the worktree's HEAD
    assert rec["branch"] is None
    w.g(["branch", "plain", "main"], w.solo)
    # a created branch is needed: use a real one
    rec2 = w.made("--name", "two")
    tree = wt_of(rec2)
    w.g(["checkout", "-q", "--detach"], tree)  # the branch is free to be replaced
    w.g(["update-ref", "-d", f"refs/heads/{rec2['branch']}"], w.solo)
    w.g(["symbolic-ref", f"refs/heads/{rec2['branch']}", "refs/heads/plain"], w.solo)
    r = remove(w, rec2["id"])
    assert r.code == 0, (r.out, r.err)
    assert r.json()["branch_deleted"] is False
    assert w.g(["rev-parse", "plain"], w.solo) == w.g(["rev-parse", "main"], w.solo)
    assert w.g(["symbolic-ref", f"refs/heads/{rec2['branch']}"], w.solo) == "refs/heads/plain"


# -- the other gates are unchanged ---------------------------------------------------------


def test_untracked_and_tracked_changes_still_refuse(w: NR) -> None:
    rec = w.made("--name", "one")
    (wt_of(rec) / "new.txt").write_text("x")
    refused(w, remove(w, rec["id"]), "dirty")
    assert intact(w, rec)


def test_a_record_without_a_remote_whose_repo_has_one_now_is_still_refused(w: NR) -> None:
    rec = w.made("--name", "one")
    w.solo_cfg.update({"remote": "origin", "local_mode": False})
    w.solo_cfg.pop("base", None)
    for argv in (("status",), ("remove", "--dry-run"), ("remove", "--yes", "--force")):
        r = w.run(argv[0], rec["id"], *argv[1:], human=True)
        assert w.error(r, "remote_mismatch", 12)["details"]["cause"] == "no_remote"
    assert intact(w, rec)


def test_a_record_with_a_remote_whose_repo_became_remote_null_uses_containment(w: NR) -> None:
    """The repo had a remote when the worktree was made and is ``remote: null`` now: the recorded
    URL and the pushed test no longer apply, containment does, and no mirror is touched."""
    w.solo_cfg.update({"remote": "origin", "clone": str(w.clone), "clone_url": str(w.remote)})
    w.git_runner = None
    rec = w.made("--name", "one")
    assert rec["remote"] == "origin"
    work = w.commit("w1", wt_of(rec))
    w.g(["push", "-q", str(w.remote), f"HEAD:refs/heads/{rec['branch']}"], wt_of(rec))
    w.solo_cfg.update({"remote": None, "clone": str(w.clone)})
    w.solo_cfg.pop("clone_url")
    w.git_runner = NoNetwork()
    data = status(w, rec["id"])  # pushed, but not in the local base
    assert data["would_remove"] is False
    assert data["checks"]["unpushed_head"]["details"] == [{"sha": work, "detail": "not_reachable"}]
    assert data["checks"]["fetch"]["status"] == "skipped"
    w.g(["merge", "-q", "--no-edit", rec["branch"]], w.clone)
    assert remove(w, rec["id"]).code == 0
    assert not used_the_mirror(w)


# -- the wait --------------------------------------------------------------------------------------


def test_the_second_wait_checks_containment_again(w: NR) -> None:
    from tests.test_remove_wait_idle import Busy, Clock

    clock = Clock()
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    before = w.g(["rev-parse", "main"], w.solo)
    merge(w, rec)
    hook_ran = w.tmp / "hook-ran"
    w.top["hooks"] = {"pre-remove": [{"cmd": f"touch {hook_ran}"}]}
    scanner = Busy(lambda: hook_ran.exists() and not clock.slept)
    scanner.path = wt_of(rec).as_posix()
    w.scanner = scanner

    def reset() -> None:
        w.g(["update-ref", "refs/heads/main", before], w.solo)

    clock.on_sleep = reset
    import contextlib
    import io

    from wtctl.cli import main as cli_main
    from wtctl.context import Runtime
    from wtctl.gateway import Gateway

    out, err = io.StringIO(), io.StringIO()
    rt = Runtime(
        stdin_isatty=False,
        me_name="alice",
        gateway=Gateway(scanner=scanner, git_runner=w.git_runner, clock=clock, sleep=clock.sleep),
    )
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli_main(
            ["--config", w.config(), "--json", "--actor", "auto:tester", "remove", rec["id"],
             "--yes", "--wait-idle", "5s"],
            runtime=rt,
        )  # fmt: skip
    assert code == 20, (out.getvalue(), err.getvalue())
    assert json.loads(out.getvalue())["error"]["reason"] == "unmerged"
    assert intact(w, rec) and has_branch(w, rec)


# -- unplaced records ------------------------------------------------------------------------------


@pytest.mark.parametrize("base_gone", [True, False])
def test_an_unplaced_record_deletes_its_branch_only_when_the_base_contains_it(
    tmp_path: Path, private_home: Path, monkeypatch: pytest.MonkeyPatch, base_gone: bool
) -> None:
    from tests.test_create_unplaced import covered, db_set, made
    from tests.throwlib import TW

    t = TW(tmp_path, private_home).build()
    t.repo_cfg.update({"local_mode": True, "base": "main"})
    made(t, monkeypatch)
    [rec] = t.records()
    assert rec["base"] == "refs/heads/main"
    ref = "refs/heads/" + rec["branch"]
    covered(monkeypatch)
    if base_gone:  # nothing is contained: the branch is kept
        db_set(t, rec["id"], base="refs/heads/gone")
    r = t.run("remove", rec["id"], "--yes", human=True)
    assert r.json()["error"]["code"] == "partial", (r.out, r.err)  # the directory is left
    assert t.admin_entries() == []
    assert (ref in t.refs()) is base_gone


def test_the_local_mode_refusal_validates_against_the_error_and_status_schemas(w: NR) -> None:
    rec = w.made("--name", "one")
    w.commit("w1", wt_of(rec))
    r = remove(w, rec["id"])
    err = refused(w, r)
    validate("wtctl/cli/error.json", r.json())
    assert err["checks"]["unpushed_head"]["status"] == "fail"
    data = status(w, rec["id"])  # validated against status.json by the helper
    assert data["would_remove"] is False and data["reason"] == "unmerged"
