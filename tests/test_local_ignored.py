"""Ignored files in local mode (docs/interface.md, Local mode > Removal in local mode; issue #121).

Real git in isolated repositories (a private HOME), no network. Ignored files are not dirt and are
deleted with the worktree; everything else that blocks still does. ``test_local_removal`` has the
harness this builds on.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.schemacheck import validate
from tests.test_local_removal import (
    audit_lines,
    details,
    hook_git,
    intact,
    refused,
    remove,
    status,
    wt_of,
)
from tests.test_no_remote import NR
from wtctl import removal_content, remover
from wtctl.commands import status as status_cmd


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> NR:
    world = NR(tmp_path, private_home).build()
    (world.solo / ".gitignore").write_text("*.secret\nbuild/\nign/\n")
    world.commit("ig", world.solo)
    return world


def made(w: NR, name: str = "one") -> dict[str, Any]:
    return w.made("--name", name)


def removed(w: NR, rec: dict[str, Any], *argv: str) -> dict[str, Any]:
    r = remove(w, rec["id"], *argv)
    assert r.code == 0, (r.out, r.err)
    validate("wtctl/cli/remove.json", r.json())
    return r.json()


def gone(rec: dict[str, Any]) -> bool:
    return not wt_of(rec).exists() and not Path(rec["admin_dir"]).exists()


# -- the basic cycle -----------------------------------------------------------------------------


def test_ignored_files_and_directories_are_deleted_and_listed(w: NR) -> None:
    rec = made(w)
    wt = wt_of(rec)
    (wt / "a.secret").write_text("s")
    (wt / "ign" / "deep").mkdir(parents=True)
    (wt / "ign" / "deep" / "o.bin").write_text("o")
    (wt / "build").mkdir()  # disposable by default: deleted, not listed
    (wt / "build" / "o.bin").write_text("o")
    out = removed(w, rec)
    assert gone(rec)
    assert out["ignored_deletions"] == {"count": 2, "paths": ["a.secret", "ign/"]}
    assert out["checks"]["ignored"]["status"] == "pass"


def test_the_audit_record_holds_only_the_count(w: NR) -> None:
    rec = made(w)
    for i in range(3):
        (wt_of(rec) / f"k{i}.secret").write_text("s")
    removed(w, rec)
    entry = [a for a in audit_lines(w) if a["action"] == "remove"][-1]
    assert entry["inputs"]["ignored_deleted"] == 3
    assert "k0.secret" not in str(entry)
    validate("wtctl/audit.json", entry)


def test_count_zero_is_still_reported(w: NR) -> None:
    rec = made(w)
    out = removed(w, rec)
    assert out["ignored_deletions"] == {"count": 0, "paths": []}


def test_status_and_dry_run_list_the_paths_without_deleting(w: NR) -> None:
    rec = made(w)
    (wt_of(rec) / "a.secret").write_text("s")
    s = status(w, rec["id"])
    assert s["ignored_deletions"] == {"count": 1, "paths": ["a.secret"]}
    assert s["checks"]["ignored"]["status"] == "pass" and s["would_remove"] is True
    r = w.run("remove", rec["id"], "--dry-run")
    assert r.code == 0 and r.json()["dry_run"] is True
    validate("wtctl/cli/remove.json", r.json())
    assert r.json()["ignored_deletions"]["paths"] == ["a.secret"]
    assert (wt_of(rec) / "a.secret").exists()
    text = status_cmd.human(s)
    assert "a.secret" in text and "will be deleted (1)" in text


def test_the_listing_is_capped_at_100_and_counts_everything(w: NR) -> None:
    rec = made(w)
    for i in range(150):
        (wt_of(rec) / f"f{i:03d}.secret").write_text("s")
    s = status(w, rec["id"])
    assert s["ignored_deletions"]["count"] == 150
    assert len(s["ignored_deletions"]["paths"]) == 100
    assert s["ignored_deletions"]["paths"] == sorted(s["ignored_deletions"]["paths"])
    text = status_cmd.human(s)
    assert "(150)" in text and "50 more" in text and "f099.secret" in text
    assert "f100.secret" not in text
    assert removed(w, rec)["ignored_deletions"]["count"] == 150
    assert gone(rec)


def test_unicode_case_and_control_names(w: NR) -> None:
    rec = made(w)
    wt = wt_of(rec)
    (wt / "caf\u00e9.secret").write_text("s")
    (wt / "CAPS.SECRET.secret").write_text("s")
    (wt / "new\nline.secret").write_text("s")
    s = status(w, rec["id"])
    assert s["ignored_deletions"]["count"] == 3
    assert removed(w, rec)["ignored_deletions"]["count"] == 3
    assert gone(rec)


def test_control_characters_in_ignored_names_are_escaped_in_human_output(w: NR) -> None:
    """The listing is untrusted text: no raw ESC or newline reaches the status text or the TTY
    summary (``Remover._summary`` escapes each line the same way)."""
    rec = made(w)
    name = "bad\x1b[31mred\nnext.secret"
    (wt_of(rec) / name).write_text("s")
    s = status(w, rec["id"])
    assert s["ignored_deletions"]["count"] == 1
    for text in (
        status_cmd.human(s),
        "\n".join(
            remover._escape(x) for x in removal_content.ignored_summary(s["ignored_deletions"])
        ),
    ):
        assert "\x1b" not in text and "bad" in text
        assert not any(line.startswith("next.secret") for line in text.split("\n"))


def test_files_named_like_git_internals_are_just_ignored_files(w: NR) -> None:
    rec = made(w)
    d = wt_of(rec) / "ign"
    (d / "objects").mkdir(parents=True)
    for name in ("HEAD", "config", "index", "description"):
        (d / name).write_text("x")
    removed(w, rec)
    assert gone(rec)


def test_an_adopted_worktree_lists_and_deletes_ignored_files(w: NR) -> None:
    tree = w.tmp / "mine"
    w.g(["worktree", "add", "-q", "-b", "adb", str(tree)], w.solo)
    r = w.run("adopt", str(tree), human=True)
    assert r.code == 0, (r.out, r.err)
    rec = r.json()["record"]
    (tree / "a.secret").write_text("s")
    assert status(w, rec["id"])["ignored_deletions"]["paths"] == ["a.secret"]
    out = w.run("remove", rec["id"], "--yes", human=True)
    assert out.code == 0, (out.out, out.err)
    assert out.json()["ignored_deletions"]["count"] == 1
    assert not tree.exists()


# -- what still blocks ---------------------------------------------------------------------------


def test_an_untracked_non_ignored_file_still_refuses(w: NR) -> None:
    rec = made(w)
    (wt_of(rec) / "a.secret").write_text("s")
    (wt_of(rec) / "plain.txt").write_text("p")
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert [d["path"] for d in details(err, "untracked")] == ["plain.txt"]
    assert details(err, "ignored") == []
    assert intact(w, rec) and (wt_of(rec) / "a.secret").exists()


def test_a_tracked_change_still_refuses(w: NR) -> None:
    rec = made(w)
    (wt_of(rec) / "ig.txt").write_text("edited")
    refused(w, remove(w, rec["id"]), "dirty")
    assert intact(w, rec)


def test_a_skip_worktree_entry_still_refuses_hidden_changes(w: NR) -> None:
    rec = made(w)
    w.g(["update-index", "--skip-worktree", "ig.txt"], wt_of(rec))
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert {"path": "ig.txt", "detail": "hidden_changes"} in details(err, "tracked")
    assert intact(w, rec)


def test_a_nested_repository_under_an_ignored_path_refuses(w: NR) -> None:
    rec = made(w)
    nested = wt_of(rec) / "build" / "inner"
    nested.mkdir(parents=True)
    w.g(["init", "-q"], nested)
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert any(d["detail"] == "nested_repo" for d in details(err, "nested_repos"))
    assert intact(w, rec) and nested.is_dir()


def test_a_linked_worktree_under_an_ignored_path_refuses(w: NR) -> None:
    rec = made(w)
    inner = wt_of(rec) / "ign" / "linked"
    (wt_of(rec) / "ign").mkdir()
    w.g(["worktree", "add", "-q", "-b", "nested-b", str(inner)], w.solo)
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert any(d["detail"] == "nested_repo" for d in details(err, "nested_repos"))
    assert intact(w, rec) and inner.is_dir()


def test_a_bare_repository_under_an_ignored_path_is_deleted(w: NR) -> None:
    """Documented residual risk: a bare repository has no ``.git`` entry and is not detected."""
    rec = made(w)
    bare = wt_of(rec) / "ign" / "bare.git"
    bare.parent.mkdir()
    w.g(["init", "-q", "--bare", str(bare)], w.solo)
    removed(w, rec)
    assert gone(rec) and not bare.exists()


def test_an_unreadable_ignored_directory_never_deletes_outside(w: NR, tmp_path: Path) -> None:
    rec = made(w)
    bad = wt_of(rec) / "ign" / "locked"
    bad.mkdir(parents=True)
    (bad / "f").write_text("x")
    bad.chmod(0)
    try:
        r = remove(w, rec["id"])
        # either refused (the walk could not read it) or deleted: nothing else may change
        assert r.code in (0, 20), (r.out, r.err)
    finally:
        if bad.exists():
            bad.chmod(0o755)
        shutil.rmtree(wt_of(rec), ignore_errors=True)
    assert w.solo.is_dir() and (w.solo / ".gitignore").exists()


# -- hostile links -------------------------------------------------------------------------------


def test_a_symlink_among_ignored_files_never_deletes_outside(w: NR, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep")
    rec = made(w)
    wt = wt_of(rec)
    (wt / "ign").mkdir()
    os.symlink(outside, wt / "ign" / "dirlink")
    os.symlink(outside / "precious", wt / "ign" / "filelink")
    os.symlink(outside, wt / "link.secret")
    removed(w, rec)
    assert gone(rec)
    assert (outside / "precious").read_text() == "keep"


def test_a_symlink_loop_and_a_dangling_link_are_removed_as_links(w: NR) -> None:
    rec = made(w)
    d = wt_of(rec) / "ign"
    d.mkdir()
    os.symlink(d, d / "self")
    os.symlink("a", d / "b")
    os.symlink("b", d / "a")
    os.symlink("/nonexistent/target", d / "dangling")
    removed(w, rec)
    assert gone(rec)


def test_a_symlink_swapped_for_an_ignored_directory_after_the_check(w: NR, tmp_path: Path) -> None:
    """The deletion is fd-based: a directory swapped for a link to the outside is removed as a
    link, never followed."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious").write_text("keep")
    rec = made(w)
    d = wt_of(rec) / "build"
    d.mkdir()
    (d / "x").write_text("x")
    swap = w.tmp / "swap.sh"
    swap.write_text(f"#!/bin/sh\nrm -rf {d} || exit 1\nln -s {outside} {d}\n")
    swap.chmod(0o755)
    w.top["hooks"] = {"pre-remove": [{"cmd": str(swap)}]}
    r = remove(w, rec["id"])
    assert r.code in (0, 20), (r.out, r.err)
    assert (outside / "precious").read_text() == "keep"


# -- the step 9 re-check ---------------------------------------------------------------------------


def test_a_nested_repository_made_in_an_ignored_directory_after_step_6_refuses_even_forced(
    w: NR,
) -> None:
    rec = made(w)
    (wt_of(rec) / "build").mkdir()
    hook_git(w, ["init", "-q", str(wt_of(rec) / "build" / "late")])
    err = refused(w, remove(w, rec["id"], "--force", human=True), "dirty")
    assert any(d["detail"] == "nested_repo" for d in details(err, "nested_repos"))
    assert intact(w, rec)


def test_an_untracked_file_made_after_step_6_refuses(w: NR) -> None:
    rec = made(w)
    script = w.tmp / "late.sh"
    script.write_text(f"#!/bin/sh\necho x > {wt_of(rec)}/late.txt\n")
    script.chmod(0o755)
    w.top["hooks"] = {"pre-remove": [{"cmd": str(script)}]}
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert [d["path"] for d in details(err, "untracked")] == ["late.txt"]
    assert intact(w, rec)


def test_a_new_ignored_file_after_step_6_is_listed_from_the_recheck(w: NR) -> None:
    rec = made(w)
    (wt_of(rec) / "a.secret").write_text("s")
    script = w.tmp / "late.sh"
    script.write_text(f"#!/bin/sh\necho x > {wt_of(rec)}/b.secret\n")
    script.chmod(0o755)
    w.top["hooks"] = {"pre-remove": [{"cmd": str(script)}]}
    out = removed(w, rec)
    assert out["ignored_deletions"]["paths"] == ["a.secret", "b.secret"]
    assert gone(rec)


def test_an_ignored_file_that_becomes_tracked_between_checks_refuses(w: NR) -> None:
    """``git add -f`` after step 6: the staged file is a tracked change at step 9."""
    rec = made(w)
    (wt_of(rec) / "a.secret").write_text("s")
    hook_git(w, ["-C", str(wt_of(rec)), "add", "-f", "a.secret"])
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert details(err, "tracked")
    assert intact(w, rec)


# -- submodules ----------------------------------------------------------------------------------


def test_ignored_files_inside_a_submodule_are_not_the_superprojects(w: NR) -> None:
    """Without a remote an initialized submodule refuses on its own; the ignored rule never
    reaches into it (``removal_submodules`` keeps its own ``ignored`` finding)."""
    sub = w.tmp / "subrepo"
    sub.mkdir()
    w.g(["init", "-q", "-b", "main"], sub)
    w.commit("s", sub)
    w.g(["-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "mod"], w.solo)
    w.g(["commit", "-q", "-m", "add sub"], w.solo)
    rec = made(w)
    w.g(["-c", "protocol.file.allow=always", "submodule", "update", "--init", "-q"], wt_of(rec))
    r = w.run("baseline", "accept", rec["id"], "--yes", human=True)  # a new submodule git dir
    assert r.code == 0, (r.out, r.err)
    (wt_of(rec) / "mod" / "x.secret").write_text("s")
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert any(d["detail"] == "submodule" for d in details(err, "nested_repos"))
    assert intact(w, rec)


# -- real mounts ---------------------------------------------------------------------------------


def test_a_mount_point_below_an_ignored_directory_refuses(tmp_path: Path) -> None:
    unshare, mount = shutil.which("unshare"), shutil.which("mount")
    if not (unshare and mount):
        pytest.skip("real mount tests need unshare and mount")
    probe = tmp_path / "probe"
    probe.mkdir()
    ok = subprocess.run([unshare, "-Urm", mount, "-t", "tmpfs", "none", str(probe)], check=False)
    if ok.returncode != 0:
        pytest.skip("unprivileged user+mount namespaces are unavailable here")
    inner = Path(__file__).with_name("remove_ignored_mount_inner.py")
    root = Path(__file__).resolve().parent.parent
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "HOME", "LANG", "VIRTUAL_ENV")}
    r = subprocess.run(
        [unshare, "-Urm", sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-x", str(inner)],
        capture_output=True, text=True, timeout=300, env=env, check=False, cwd=root,
    )  # fmt: skip
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-1000:]


# -- the confirmation prompt and local mode off ----------------------------------------------------


def prompt_stderr(w: NR, rec: dict[str, Any]) -> str:
    """Run ``remove`` as a human on a fake TTY without ``--yes``, answer ``n``, return stderr."""
    import contextlib
    import io

    from wtctl.cli import main
    from wtctl.context import Runtime
    from wtctl.gateway import Gateway

    rt = Runtime(
        stdin_isatty=True,
        me_name="alice",
        gateway=Gateway(scanner=w.scanner, git_runner=w.git_runner),
    )
    out, err = io.StringIO(), io.StringIO()
    old_stdin = sys.stdin
    sys.stdin = io.StringIO("n\n")
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main(
                ["--config", w.config(), "--actor", "human:tester", "remove", rec["id"]],
                runtime=rt,
            )
    finally:
        sys.stdin = old_stdin
    assert wt_of(rec).exists()  # declined: nothing was deleted
    return err.getvalue()


def test_the_prompt_escapes_ignored_names_fully(w: NR) -> None:
    rec = made(w)
    name = "a\x9bb\u202ec\u2028d\x1be\nf.secret"
    (wt_of(rec) / name).write_text("s")
    text = prompt_stderr(w, rec)
    assert "Remove? [y/N]" in text
    for raw in ("\x9b", "\u202e", "\u2028", "\x1b"):
        assert raw not in text
    for esc in ("\\x9b", "\\u202e", "\\u2028", "\\x1b", "\\x0a"):
        assert esc in text
    assert not any(line.startswith("f.secret") for line in text.split("\n"))


def test_local_mode_off_has_no_ignored_deletions_key(
    tmp_path: Path,
    private_home: Path,
    inproc,
    capsys,  # noqa: ANN001
) -> None:
    from tests.removelib import RR

    r = RR(tmp_path, private_home).start(capsys)
    (r.wt / "node_modules").mkdir()
    (r.wt / "node_modules" / "x").write_text("x")
    assert "ignored_deletions" not in r.st(capsys)
    dry = r.status(capsys, "--dry-run", cmd=("remove",))
    assert dry.code == 0, (dry.out, dry.err)
    assert "ignored_deletions" not in dry.json()
    assert r.wt.exists()
