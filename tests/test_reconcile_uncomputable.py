"""reconcile of a `creating` record whose baseline cannot be recorded (issue #77): it settles it
as `partial` (reconcile never deletes a file or a branch); `remove` then finishes it."""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.reclib import RC
from tests.schemacheck import validate
from tests.test_reconcile_creating import crash_after_add
from wtctl import baselinesvc, repobaseline, worktrees

pytestmark = pytest.mark.skipif(not os.path.isdir("/dev/shm"), reason="needs /dev/shm")


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(baselinesvc, "RUNNER", repobaseline.inproc)


@pytest.fixture
def short_root() -> Iterator[Path]:
    """A world root with a short path. reconcile caps the positions in the `last_error` note at 120
    characters, cutting the path from its end, so a long pytest basetemp (xdist's `popen-gwN`, a
    three-digit `pytest-N`, a long user name, PYTEST_DEBUG_TEMPROOT or TMPDIR) would cut
    `post-commit` out of the message these tests assert on. `/tmp` is used when it exists."""
    root = Path(tempfile.mkdtemp(prefix="rcu-", dir="/tmp" if os.path.isdir("/tmp") else None))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


REMEDY = "or finish with `wtctl remove`"
CAP = 120  # reconcile's cap on the positions text of the note
MARGIN = 100  # the short-root tests keep the path well under the cap


@pytest.fixture
def w(short_root: Path, private_home: Path) -> RC:
    world = RC(short_root, private_home).build()
    if os.stat("/dev/shm").st_dev == os.stat(short_root).st_dev:
        pytest.skip("/dev/shm shares the device")
    # the margin guard: the tests assert `post-commit` survives, so the path must stay uncut
    assert len(str(world.clone / ".git" / "hooks" / "post-commit")) < MARGIN
    return world


@pytest.fixture
def shm() -> Iterator[Path]:
    d = Path("/dev/shm") / f"wtctl-rcu-{os.getpid()}-{os.urandom(4).hex()}"
    d.mkdir()
    try:
        yield d
    finally:
        shutil.rmtree(d, ignore_errors=True)


def bad_hook(w: RC, shm: Path) -> Path:
    (shm / "h").write_text("#!/bin/sh\n")
    link = w.clone / ".git" / "hooks" / "post-commit"
    os.symlink(shm / "h", link)
    return link


def old_stuck(w: RC) -> dict:
    """What 0.27 left: `creating`, the worktree intact, dir_id and head recorded, no baseline."""
    rec = w.wt()
    w.update("UPDATE records SET state='creating', baseline_digest=NULL WHERE id=?", rec["id"])
    w.update("DELETE FROM baseline_items WHERE record_id=?", rec["id"])
    return rec


def test_the_old_stuck_shape_becomes_partial_and_stays_settled(w: RC, shm: Path) -> None:
    rec = old_stuck(w)
    bad_hook(w, shm)
    data = w.reconciled()
    assert w.actions(data) == [(rec["id"], "creating", "partial", "abandon_uncomputable_baseline")]
    rep = data["reports"][0]
    assert rep["kind"] == "abandoned" and rep["id"] == rec["id"]
    assert "post-commit" in rep["message"] and REMEDY in rep["message"]
    row = w.row(rec["id"])
    assert row["state"] == "partial" and "post-commit" in row["last_error"]
    assert REMEDY in row["last_error"] and "..." not in row["last_error"]
    assert Path(rec["path"], ".git").exists()  # nothing deleted
    assert w.reconciled()["changes"] == []  # converges: no loop in `creating`


def test_a_long_world_root_cuts_the_path_tail_but_keeps_the_root_and_the_remedy(
    short_root: Path, private_home: Path, shm: Path
) -> None:
    long_root = short_root.joinpath(*["long-segment-" + "x" * 12] * 6)
    long_root.mkdir(parents=True)
    w = RC(long_root, private_home).build()
    if os.stat("/dev/shm").st_dev == os.stat(long_root).st_dev:
        pytest.skip("/dev/shm shares the device")
    rec = old_stuck(w)
    hook = bad_hook(w, shm)
    assert len(str(hook)) > CAP  # the path alone is past the cap
    w.reconciled()
    note = w.row(rec["id"])["last_error"]
    prefix = "the repo-config baseline could not be recorded at "
    assert note.startswith(prefix + str(w.clone)[:40])  # the front of the path is kept
    where = note[len(prefix) : note.index(": ", len(prefix))]
    assert where.endswith("...") and len(where) == CAP  # cut at the end, at exactly the cap
    assert "post-commit" not in where  # the tail is what is lost
    assert REMEDY in note


def test_a_partial_leftover_is_finished_by_a_human_remove(w: RC, shm: Path, capsys) -> None:  # noqa: ANN001
    rec = old_stuck(w)
    link = bad_hook(w, shm)
    w.reconciled()
    # the baseline is still refused at that position, but the record was never baselined, so
    # `remove` has nothing to compare and finishes it
    r = w.run("remove", rec["id"], "--yes", human=True)
    assert r.code == 0, (r.out, r.err)
    assert not Path(rec["path"]).exists() and w.row(rec["id"])["state"] == "removed"
    assert link.is_symlink()  # the user's link is untouched
    assert w.admin_entries() == []


def test_a_fixed_hook_lets_reconcile_adopt_it_again(w: RC, shm: Path) -> None:
    rec = old_stuck(w)
    link = bad_hook(w, shm)
    link.unlink()
    data = w.reconciled()
    assert w.actions(data) == [(rec["id"], "creating", "active", "adopt_after_crash")]


def test_a_crash_between_add_and_baseline_still_reclaims_normally(w: RC) -> None:
    rec = w.wt()
    crash_after_add(w, rec)
    assert w.actions(w.reconciled()) == [(rec["id"], "creating", "active", "adopt_after_crash")]


def test_a_crash_shape_with_an_uncomputable_baseline_is_partial_with_identity(
    w: RC, shm: Path
) -> None:
    rec = w.wt()
    crash_after_add(w, rec)
    bad_hook(w, shm)
    data = w.reconciled()
    assert w.actions(data)[0][2] == "partial"
    row = w.row(rec["id"])
    assert row["admin_dir"] == rec["admin_dir"] and row["dir_id"] == rec["dir_id"]
    validate("wtctl/cli/reconcile.json", data)


def test_a_dry_run_reports_what_a_real_run_does(w: RC, shm: Path) -> None:
    rec = old_stuck(w)
    bad_hook(w, shm)
    dry = w.reconciled("--dry-run")
    assert w.actions(dry) == [(rec["id"], "creating", "partial", "abandon_uncomputable_baseline")]
    assert dry["reports"][0]["kind"] == "abandoned"
    assert "post-commit" in dry["reports"][0]["message"]
    assert REMEDY in dry["reports"][0]["message"]
    assert w.row(rec["id"])["state"] == "creating"  # read-only
    real = w.reconciled()
    assert w.actions(real) == w.actions(dry)
    assert real["reports"] == dry["reports"]


def test_a_dry_run_of_a_computable_crash_still_reports_the_adoption(w: RC) -> None:
    rec = w.wt()
    crash_after_add(w, rec)
    dry = w.reconciled("--dry-run")
    assert w.actions(dry) == [(rec["id"], "creating", "active", "adopt_after_crash")]
    assert w.row(rec["id"])["state"] == "creating"


def test_a_crash_shape_settles_with_every_recorded_identity(
    w: RC, shm: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec = w.wt()
    crash_after_add(w, rec)
    w.update(
        "INSERT INTO bootstrap_paths(record_id, path, kind, digest) VALUES (?, 'x', 'file', 'd')",
        rec["id"],
    )
    bad_hook(w, shm)
    oid = "a" * 40
    monkeypatch.setattr(worktrees, "_stash_ids", lambda git, common: [oid])
    w.reconciled()
    row = w.row(rec["id"])
    assert row["state"] == "partial" and row["bootstrap_state"] == "interrupted"
    assert row["reflog_start_ts"] and row["head_at_create"]
    assert w.rows("SELECT * FROM bootstrap_paths WHERE record_id=?", rec["id"]) == []
    assert [r["oid"] for r in w.rows("SELECT oid FROM stash_ids WHERE record_id=?", rec["id"])] == [
        oid
    ]


def test_a_failure_while_settling_a_crash_shape_leaves_no_half_settled_partial(
    w: RC, shm: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl import state

    rec = w.wt()
    crash_after_add(w, rec)
    w.update(
        "INSERT INTO bootstrap_paths(record_id, path, kind, digest) VALUES (?, 'x', 'file', 'd')",
        rec["id"],
    )
    bad_hook(w, shm)
    monkeypatch.setattr(worktrees, "_stash_ids", lambda git, common: ["b" * 40])

    def boom(*a: object, **k: object) -> None:
        raise RuntimeError("disk gone")

    monkeypatch.setattr(state.State, "_write_stash_ids", staticmethod(boom))
    try:
        w.rc()
    except RuntimeError:
        pass
    row = w.row(rec["id"])
    assert row["state"] == "creating" and row["bootstrap_state"] != "interrupted"
    assert len(w.rows("SELECT * FROM bootstrap_paths WHERE record_id=?", rec["id"])) == 1
    assert w.rows("SELECT * FROM stash_ids WHERE record_id=?", rec["id"]) == []


def test_a_lost_race_writes_nothing_else(w: RC, shm: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from wtctl import reconciler

    rec = w.wt()
    crash_after_add(w, rec)
    w.update(
        "INSERT INTO bootstrap_paths(record_id, path, kind, digest) VALUES (?, 'x', 'file', 'd')",
        rec["id"],
    )
    bad_hook(w, shm)
    monkeypatch.setattr(reconciler.Reconciler, "move", lambda self, *a, **k: False)
    w.reconciled()
    row = w.row(rec["id"])
    assert row["state"] == "creating" and row["admin_dir"] is None and row["dir_id"] is None
    assert len(w.rows("SELECT * FROM bootstrap_paths WHERE record_id=?", rec["id"])) == 1
