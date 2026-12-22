"""``locate --no-clone``: never clones, whatever ``auto_clone`` says (docs/interface.md, locate)."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.helpers import run_cli
from tests.schemacheck import validate
from tests.test_locate import REPO, World, clone_cfg, row
from wtctl.state import state_path

HINT_WORD = "wtctl clone"


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> World:
    return World(tmp_path, private_home)


def _child_env(
    w: World, shim_dir: Path | None = None, extra: dict[str, str] | None = None
) -> dict[str, str]:
    path = os.environ.get("PATH", "")
    if shim_dir is not None:
        path = f"{shim_dir}{os.pathsep}{path}"
    return {
        "PATH": path,
        "HOME": str(w.home),
        "XDG_CONFIG_HOME": str(w.home / ".config"),
        "XDG_STATE_HOME": str(w.home / ".local" / "state"),
        "XDG_DATA_HOME": str(w.home / ".local" / "share"),
        "GIT_CONFIG_NOSYSTEM": "1",
        **(extra or {}),
    }


def _git_shim(tmp: Path) -> tuple[Path, Path]:
    """A ``git`` on PATH that logs its argv, then runs the real git."""
    real = shutil.which("git")
    assert real
    d = tmp / "shim"
    d.mkdir()
    log = tmp / "git-calls.log"
    sh = d / "git"
    sh.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexec "{real}" "$@"\n')
    sh.chmod(sh.stat().st_mode | stat.S_IXUSR)
    return d, log


def _child(
    w: World,
    *argv: str,
    shim: Path | None = None,
    extra: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-m", "wtctl", "--config", w.config(), *argv]
    env = _child_env(w, shim, extra)
    return subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=120, check=False)


def _db_counts() -> dict[str, int]:
    """Row counts of ``clones`` and ``leases`` (0 each when the state db was never created)."""
    path = state_path()
    if not path.exists():
        return {"clones": 0, "leases": 0}
    conn = sqlite3.connect(path)
    try:
        return {
            t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]  # noqa: S608
            for t in ("clones", "leases")
        }
    finally:
        conn.close()


def _assert_not_found_changes_nothing(
    w: World, p: subprocess.CompletedProcess[str], dest: Path, log: Path
) -> None:
    assert p.returncode == 10, (p.stdout, p.stderr)
    err = json.loads(p.stdout)["error"]
    assert err["code"] == "not_found" and HINT_WORD in err["message"]
    assert not dest.exists() and not (w.tmp / "wt" / "clones").exists()
    assert row() is None  # no record for the repo
    assert _db_counts() == {"clones": 0, "leases": 0}  # no rows, no per-repo lease left
    calls = log.read_text() if log.exists() else ""
    assert "clone" not in calls and "fetch" not in calls


@pytest.mark.parametrize("source", ["global-config", "per-repo", "env"])
def test_flag_never_clones_whichever_auto_clone_source_is_set(w: World, source: str) -> None:
    bare = w.bare()
    dest = clone_cfg(w, bare)
    extra: dict[str, str] = {}
    if source == "global-config":
        w.top["auto_clone"] = True
    elif source == "per-repo":
        w.repos[REPO]["auto_clone"] = True
    else:
        extra["WTCTL_AUTO_CLONE"] = "1"
    shim, log = _git_shim(w.tmp)

    p = _child(w, "--json", "locate", "--no-clone", REPO, shim=shim, extra=extra)
    _assert_not_found_changes_nothing(w, p, dest, log)

    # positive control: without the flag the same setting does clone
    p = _child(w, "--json", "locate", REPO, shim=shim, extra=extra)
    assert p.returncode == 0, (p.stdout, p.stderr)
    assert dest.exists() and "clone" in log.read_text()


def test_not_found_with_discovery_enabled_changes_nothing(w: World) -> None:
    dest = clone_cfg(w, w.bare())
    w.top["auto_clone"] = True
    root = w.tmp / "search"
    root.mkdir()
    w.top["search_roots"] = [str(root)]
    shim, log = _git_shim(w.tmp)
    p = _child(w, "--json", "locate", "--no-clone", REPO, shim=shim)
    _assert_not_found_changes_nothing(w, p, dest, log)


def test_not_found_human_output_and_hint(w: World) -> None:
    dest = clone_cfg(w, w.bare())
    w.top["auto_clone"] = True
    p = _child(w, "locate", "--no-clone", REPO)
    assert p.returncode == 10 and p.stdout == ""
    assert HINT_WORD in p.stderr and not dest.exists()


def test_found_clone_is_reported_exactly_as_without_the_flag(
    w: World, capsys: pytest.CaptureFixture[str]
) -> None:
    clone = w.stub(w.tmp / "mine")
    w.repos[REPO] = {"clone": str(clone), "auto_clone": True}
    w.top["auto_clone"] = True
    plain = w.cli(capsys, "locate", REPO)
    flagged = w.cli(capsys, "locate", "--no-clone", REPO)
    assert flagged.code == 0, flagged.out
    validate("wtctl/cli/locate.json", flagged.json())
    assert flagged.json() == plain.json()


def test_recorded_clone_found_with_the_flag(w: World, capsys: pytest.CaptureFixture[str]) -> None:
    clone_cfg(w, w.bare())
    w.top["auto_clone"] = True
    cloned = w.cli(capsys, "locate", REPO)
    assert cloned.json()["source"] == "cloned"
    r = w.cli(capsys, "locate", "--no-clone", REPO)
    assert r.code == 0 and r.json() == cloned.json()


def test_human_output_with_the_flag_is_the_path(
    w: World, capsys: pytest.CaptureFixture[str]
) -> None:
    clone = w.stub(w.tmp / "mine")
    w.repos[REPO] = {"clone": str(clone)}
    r = run_cli(capsys, "--config", w.config(), "locate", "--no-clone", REPO)
    assert (r.code, r.out) == (0, str(clone) + "\n")


def test_flag_position_and_repeats(w: World, capsys: pytest.CaptureFixture[str]) -> None:
    clone = w.stub(w.tmp / "mine")
    w.repos[REPO] = {"clone": str(clone)}
    for argv in (
        ("locate", REPO, "--no-clone"),
        ("locate", "--no-clone", "--no-clone", REPO),
    ):
        assert w.cli(capsys, *argv).code == 0


def test_local_no_remote_repo_never_clones_and_reports_missing(
    w: World, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = w.tmp / "nowhere"
    w.repos["local/proj"] = {
        "remote": None,
        "clone": str(missing),
        "local_mode": True,
        "base": "main",
    }
    r = w.cli(capsys, "locate", "--no-clone", "local/proj")
    assert r.code == 10 and not missing.exists()


def test_dry_run_is_not_a_locate_flag(w: World, capsys: pytest.CaptureFixture[str]) -> None:
    clone = w.stub(w.tmp / "mine")
    w.repos[REPO] = {"clone": str(clone)}
    assert w.cli(capsys, "--dry-run", "locate", "--no-clone", REPO).code == 2


def test_flag_rejected_by_other_commands(w: World, capsys: pytest.CaptureFixture[str]) -> None:
    w.repos[REPO] = {"clone": str(w.stub(w.tmp / "mine"))}
    assert w.cli(capsys, "clone", "--no-clone", REPO).code == 2


def test_missing_repo_and_unknown_value_forms_exit_2(
    w: World, capsys: pytest.CaptureFixture[str]
) -> None:
    assert w.cli(capsys, "locate", "--no-clone").code == 2
    assert w.cli(capsys, "locate", "--no-clone=1", REPO).code == 2
