"""``--lease-wait`` on every lease-taking command and ``status --no-refresh`` (issue #189).

The busy cases run the real ``wtctl`` in a child process while another real process (a
``sleep`` the test started and records the PID of) is named as the lease holder in ``state.db``.
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.removallib import RW
from tests.test_local_e2e import E2E, REPO, spawn_sleeper, stop
from wtctl.config import Config
from wtctl.gateway import run_git, system_process_identity
from wtctl.state import clone_lease

# -- a real second process holding a lease ------------------------------------------------------


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> E2E:
    return E2E(tmp_path, private_home)


@pytest.fixture
def holders(w: E2E) -> Iterator[Any]:
    """``hold(lease_name)``: a live process the test started owns that lease. Teardown stops
    exactly those processes (the Popen objects, by the PIDs recorded at launch)."""
    procs: list[Any] = []

    def hold(name: str) -> int:
        proc = spawn_sleeper(w, w.tmp, "120")
        procs.append(proc)
        start = system_process_identity().start_time(proc.pid)
        assert start is not None
        db = sqlite3.connect(w.home / ".local" / "state" / "wtctl" / "state.db", timeout=10)
        try:
            with db:
                db.execute(
                    "INSERT OR REPLACE INTO leases(name, pid, start_time, expires) "
                    "VALUES (?, ?, ?, ?)",
                    (name, proc.pid, start, time.time() + 600),
                )
        finally:
            db.close()
        return proc.pid

    yield hold
    for proc in procs:
        stop(proc)


def timed(w: E2E, *argv: str) -> tuple[float, dict[str, Any]]:
    t0 = time.monotonic()
    err = w.refused(12, *argv)
    return time.monotonic() - t0, err


# -- acceptance: a live holder, a short flag, exit 12 within the bound --------------------------


def test_remove_with_a_short_flag_is_busy_within_the_bound(w: E2E, holders: Any) -> None:
    w.top["lease_wait"] = "10m"
    rec = w.made("--name", "r1")
    holders(f"record:{rec['id']}")
    took, err = timed(w, "remove", rec["id"], "--yes", "--lease-wait", "2s")
    assert err["code"] == "busy" and Path(rec["path"]).is_dir()
    assert 1.5 <= took < 30  # it waited for the flag's duration, not for lease_wait


def test_create_with_a_short_flag_is_busy_within_the_bound(w: E2E, holders: Any) -> None:
    w.top["lease_wait"] = "10m"
    w.made("--name", "seed")  # records the clone, so its lease name is known
    holders(f"clone:{os.path.realpath(w.clone)}")
    took, err = timed(w, "create", "--repo", REPO, "--no-bootstrap", "--name", "r2",
                      "--lease-wait", "2s")  # fmt: skip
    assert err["code"] == "busy"
    assert 1.5 <= took < 30


def test_the_flag_is_accepted_before_the_command_too(w: E2E, holders: Any) -> None:
    rec = w.made("--name", "r3")
    holders(f"record:{rec['id']}")
    code, data = w.wtctl("--lease-wait", "1s", "remove", rec["id"], "--yes")
    assert code == 12 and data["error"]["code"] == "busy"


def test_the_flag_never_steals_a_live_lease(w: E2E, holders: Any) -> None:
    rec = w.made("--name", "r4")
    pid = holders(f"record:{rec['id']}")
    for _ in range(2):
        timed(w, "remove", rec["id"], "--yes", "--lease-wait", "1s")
    db = sqlite3.connect(w.home / ".local" / "state" / "wtctl" / "state.db", timeout=10)
    try:
        row = db.execute(
            "SELECT pid FROM leases WHERE name = ?", (f"record:{rec['id']}",)
        ).fetchone()
    finally:
        db.close()
    assert row == (pid,) and Path(rec["path"]).is_dir()


def test_a_dead_holder_is_taken_over_at_once_whatever_the_flag(w: E2E) -> None:
    rec = w.made("--name", "r5")
    db = sqlite3.connect(w.home / ".local" / "state" / "wtctl" / "state.db", timeout=10)
    try:
        with db:  # a PID that cannot be alive: the lease is stale
            db.execute(
                "INSERT INTO leases(name, pid, start_time, expires) VALUES (?, ?, ?, ?)",
                (f"record:{rec['id']}", 2**22 + 12345, "x", time.time() + 600),
            )
    finally:
        db.close()
    t0 = time.monotonic()
    out = w.ok("remove", rec["id"], "--yes", "--lease-wait", "300s")
    assert out["record"]["state"] == "removed" and time.monotonic() - t0 < 30


# -- precedence: flag > env > config > default --------------------------------------------------


def test_flag_beats_env_and_config(w: E2E, holders: Any) -> None:
    w.top["lease_wait"] = "10m"
    w.env["WTCTL_LEASE_WAIT"] = "10m"
    rec = w.made("--name", "p1")
    holders(f"record:{rec['id']}")
    took, _ = timed(w, "remove", rec["id"], "--yes", "--lease-wait", "3s")
    assert 2.5 <= took < 30  # the flag's 3s, not the 10m of env and config


def test_flag_can_lengthen_a_short_config(w: E2E, holders: Any) -> None:
    """The flag also wins when it is longer: the call waits past the 1s config value."""
    w.top["lease_wait"] = "1s"
    rec = w.made("--name", "p2")
    holders(f"record:{rec['id']}")
    took, _ = timed(w, "remove", rec["id"], "--yes", "--lease-wait", "4s")
    assert took >= 3.5


def test_env_beats_config_without_the_flag(w: E2E, holders: Any) -> None:
    w.top["lease_wait"] = "10m"
    w.env["WTCTL_LEASE_WAIT"] = "1s"
    rec = w.made("--name", "p3")
    holders(f"record:{rec['id']}")
    took, _ = timed(w, "remove", rec["id"], "--yes")
    assert 0.8 <= took < 30  # the env's 1s, not the config's 10m


def test_config_lease_wait_flows_through_with_no_flag(w: E2E, holders: Any) -> None:
    w.top["lease_wait"] = "2s"
    rec = w.made("--name", "p4")
    holders(f"record:{rec['id']}")
    took, err = timed(w, "remove", rec["id"], "--yes")
    assert err["code"] == "busy" and 1.5 <= took < 30


def test_label_add_honours_flag_env_and_config(w: E2E, holders: Any) -> None:
    w.top["lease_wait"] = "10m"
    rec = w.made("--name", "l1")
    holders(f"record:{rec['id']}")
    took, err = timed(w, "label", "add", rec["id"], "k=v", "--lease-wait", "2s")
    assert err["code"] == "busy" and 1.5 <= took < 30  # flag over config
    w.env["WTCTL_LEASE_WAIT"] = "1s"
    took, err = timed(w, "label", "add", rec["id"], "k=v")
    assert err["code"] == "busy" and 0.8 <= took < 30  # env over config
    del w.env["WTCTL_LEASE_WAIT"]
    w.top["lease_wait"] = "2s"
    took, err = timed(w, "label", "add", rec["id"], "k=v")
    assert err["code"] == "busy" and 1.5 <= took < 30  # config alone


@pytest.mark.parametrize(
    "bad", ["0s", "10", "-5s", "1x", "1.5m", "", "53w", "99999999999w", "1s\n"]
)
def test_a_bad_duration_is_a_usage_error(w: E2E, bad: str) -> None:
    err = w.refused(2, "list", "--lease-wait", bad)
    assert err["code"] == "usage"


def test_the_largest_accepted_value_is_52w(w: E2E) -> None:
    w.ok("list", "--lease-wait", "52w")


def test_an_over_cap_env_value_is_config_invalid_even_with_the_flag(w: E2E) -> None:
    w.env["WTCTL_LEASE_WAIT"] = "53w"
    err = w.refused(2, "reconcile", "--lease-wait", "1s")
    assert err["code"] == "config_invalid"
    assert "WTCTL_LEASE_WAIT" in err["message"] and "52w" in err["message"]


# -- the declaration rule keeps using the configured lease_wait ---------------------------------


def test_the_flag_changes_the_wait_not_the_configured_value() -> None:
    cfg = Config(lease_wait="10m")
    assert cfg.lease_wait_s == cfg.declared_lease_wait_s == 600
    cfg.set_lease_wait_flag(7)
    assert cfg.lease_wait_s == 7 and cfg.declared_lease_wait_s == 600


# -- status --no-refresh ------------------------------------------------------------------------


@pytest.fixture
def rw(tmp_path: Path, private_home: Path, inproc) -> RW:  # noqa: ANN001
    return RW(tmp_path, private_home)


def spy_runner(calls: list[list[str]]) -> Any:
    def runner(argv, **kw):  # noqa: ANN001, ANN202
        calls.append(list(argv))
        return run_git(argv, **kw)

    return runner


def is_network(argv: list[str]) -> bool:
    return any(a in ("fetch", "ls-remote", "clone") for a in argv)


def test_status_without_the_flag_still_refreshes(rw: RW, capsys) -> None:  # noqa: ANN001
    rw.start(capsys)
    calls: list[list[str]] = []
    rw.git_runner = spy_runner(calls)
    d = rw.st(capsys)
    assert d["checks"]["fetch"]["status"] == "pass"
    assert any(is_network(c) for c in calls)


def test_no_refresh_makes_no_network_call_and_skips_the_fetch(rw: RW, capsys) -> None:  # noqa: ANN001
    rw.start(capsys)
    calls: list[list[str]] = []
    rw.git_runner = spy_runner(calls)
    d = rw.st(capsys, "--no-refresh")
    assert not any(is_network(c) for c in calls), [c for c in calls if is_network(c)]
    assert d["checks"]["fetch"] == {"status": "skipped", "details": []}
    assert d["checks"]["unpushed_head"]["status"] == "skipped"
    assert d["would_remove"] is None and d["reason"] is None
    assert any("--no-refresh" in x for x in d["warnings"])


def hold_clone_lease(rw: RW) -> Iterator[Any]:
    """A real child process owns the clone's lease (recorded PID, stopped in teardown)."""
    env = {"PATH": os.environ["PATH"], "HOME": str(rw.home)}
    proc = subprocess.Popen(
        ["sleep", "120"], cwd=rw.tmp, env=env, stdin=subprocess.DEVNULL, start_new_session=True
    )
    try:
        start = system_process_identity().start_time(proc.pid)
        assert start is not None
        rw.db_exec(
            "INSERT INTO leases(name, pid, start_time, expires) VALUES (?, ?, ?, ?)",
            clone_lease(os.path.realpath(rw.clone)), proc.pid, start, time.time() + 600,
        )  # fmt: skip
        yield proc
    finally:
        stop(proc)


@pytest.fixture
def clone_held(rw: RW, capsys) -> Iterator[Any]:  # noqa: ANN001
    rw.start(capsys)
    yield from hold_clone_lease(rw)


def test_plain_status_hits_the_busy_path_on_the_planted_lease(rw: RW, clone_held, capsys) -> None:  # noqa: ANN001
    """Control: the planted lease name is the real one, so plain status sees it busy."""
    d = rw.st(capsys)
    assert d["checks"]["fetch"]["status"] == "skipped"
    assert any("per-clone lease is held elsewhere" in x for x in d["warnings"])


def test_no_refresh_takes_no_clone_lease(rw: RW, clone_held, capsys) -> None:  # noqa: ANN001
    """A clone lease held by another process is irrelevant to it: no wait, no busy warning."""
    d = rw.st(capsys, "--no-refresh")
    assert d["checks"]["fetch"] == {"status": "skipped", "details": []}
    assert not any("per-clone lease" in x for x in d["warnings"])
    assert [x for x in d["warnings"] if "--no-refresh" in x] == [
        "the mirror refresh was skipped: --no-refresh"
    ]
    assert d["force_overrides"] == [] and d["would_remove"] is None


def test_no_refresh_still_reports_a_local_refusal(rw: RW, capsys) -> None:  # noqa: ANN001
    rw.start(capsys)
    (rw.wt / "dirty.txt").write_text("x")
    d = rw.st(capsys, "--no-refresh")
    assert (d["would_remove"], d["reason"]) == (False, "dirty")


def test_remove_dry_run_does_not_take_no_refresh(rw: RW, capsys) -> None:  # noqa: ANN001
    rw.start(capsys)
    r = rw.status(capsys, "--dry-run", "--no-refresh", cmd=("remove",))
    assert r.code == 2


def test_no_refresh_changes_nothing_in_local_mode(w: E2E) -> None:
    rec = w.made("--name", "n1")
    plain = w.ok("status", rec["id"], schema="wtctl/cli/status.json")
    flagged = w.ok("status", rec["id"], "--no-refresh", schema="wtctl/cli/status.json")
    for key in ("would_remove", "reason", "checks"):  # warnings carry volatile process counts
        assert plain[key] == flagged[key], key
    assert flagged["checks"]["fetch"]["status"] == "skipped"
    assert not any("--no-refresh" in x for x in flagged["warnings"])
