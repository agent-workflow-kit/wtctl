"""Run inside ``unshare -Urm`` by ``test_local_ignored.py`` (not collected by itself): a real file
system mounted below an ignored directory of a local-mode worktree. Removal refuses ``dirty``
(``nested_repos`` detail ``mount_point``) and nothing is deleted, in the check and in the step 9
window."""

from __future__ import annotations

import subprocess
from pathlib import Path

from tests.test_local_ignored import made, w  # noqa: F401
from tests.test_local_removal import details, intact, refused, remove, status, wt_of
from tests.test_no_remote import NR


def mount(path: Path) -> None:
    subprocess.run(["mount", "-t", "tmpfs", "none", str(path)], check=True)


def test_a_mount_inside_an_ignored_directory_refuses(w: NR) -> None:  # noqa: F811
    rec = made(w)
    mnt = wt_of(rec) / "build" / "mnt"
    mnt.mkdir(parents=True)
    mount(mnt)
    (mnt / "inside").write_text("precious")
    assert status(w, rec["id"])["would_remove"] is False
    err = refused(w, remove(w, rec["id"]), "dirty")
    assert any(d["detail"] == "mount_point" for d in details(err, "nested_repos"))
    assert intact(w, rec) and (mnt / "inside").read_text() == "precious"


def test_a_mount_inside_a_disposable_looking_ignored_file_tree_made_after_step_6_refuses(
    w: NR,  # noqa: F811
) -> None:
    rec = made(w)
    mnt = wt_of(rec) / "ign" / "mnt"
    mnt.mkdir(parents=True)
    script = w.tmp / "mount.sh"
    script.write_text(f"#!/bin/sh\nmount -t tmpfs none {mnt} || exit 1\necho x > {mnt}/inside\n")
    script.chmod(0o755)
    w.top["hooks"] = {"pre-remove": [{"cmd": str(script)}]}
    err = refused(w, remove(w, rec["id"], "--force", human=True), "dirty")
    assert any(d["detail"] == "mount_point" for d in details(err, "nested_repos"))
    assert intact(w, rec) and (mnt / "inside").read_text() == "x\n"
