"""Two callers on one repo, repeated ``create`` with one name, and a caller ended by SIGTERM.

Scenarios of "Unattended use > Concurrent and repeated calls" in docs/interface.md. The concurrent
ones run real ``wtctl`` processes (an in-process baseline, as in ``test_create_concurrency``)
synchronised by marker files, never by sleeps alone. Every process is recorded at launch; the
fixture's teardown signals exactly those PIDs, and only if they are still running.

``WTCTL_LEASE_WAIT`` sets how long the second caller waits. TODO: ``--lease-wait`` is the shorter
per-call form once #189 is merged; the environment variable stays valid.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.createlib import CW, REPO
from tests.test_create import refused

LAUNCH = """
import os, sys, time
from wtctl import baselinesvc, repobaseline
baselinesvc.RUNNER = repobaseline.inproc
from wtctl.state import State


def wait_for(path, limit=120):
    end = time.time() + limit
    while not os.path.exists(path) and time.time() < end:
        time.sleep(0.02)


hold, release = os.environ.get("HOLD_MARK"), os.environ.get("HOLD_RELEASE")
if hold:  # stop inside the create transaction, i.e. while the clone lease is held
    def wrap(orig):
        def hooked(self, *a, **k):
            open(hold, "w").close()
            wait_for(release)
            return orig(self, *a, **k)
        return hooked
    State.insert_record = wrap(State.insert_record)
    State.insert_record_leased = wrap(State.insert_record_leased)

probe = os.environ.get("LEASE_MARK")
if probe:  # note that this process asked for the per-clone lease (it may then wait for it)
    orig_lease = State.lease
    def lease(self, name, **kw):
        if name.startswith("clone:"):
            open(probe, "w").close()
        return orig_lease(self, name, **kw)
    State.lease = lease

from wtctl.cli import main
sys.exit(main(sys.argv[1:]))
"""


class Launcher:
    """Starts wtctl processes and ends exactly the ones it started."""

    def __init__(self, w: CW) -> None:
        self.w = w
        self.script = w.tmp / "launch.py"
        self.script.write_text(LAUNCH)
        self.procs: list[subprocess.Popen[bytes]] = []
        self.pids: list[int] = []  # recorded at launch
        self.hook_pidfiles: list[Path] = []  # a hook writes its own pid here, see ``hook_pid``

    def start(self, tag: str, *argv: str, **env: str) -> subprocess.Popen[bytes]:
        home = str(self.w.home)
        full = {
            "PATH": os.environ["PATH"],
            "HOME": home,
            "XDG_CONFIG_HOME": f"{home}/.config",
            "XDG_STATE_HOME": f"{home}/.local/state",
            "XDG_DATA_HOME": f"{home}/.local/share",
            "XDG_CACHE_HOME": f"{home}/.cache",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": f"{home}/.gitconfig",
            "GIT_TERMINAL_PROMPT": "0",
            **env,
        }
        with (
            open(self.w.tmp / f"{tag}.out", "wb") as out,
            open(self.w.tmp / f"{tag}.err", "wb") as err,
        ):
            p = subprocess.Popen(
                [sys.executable, str(self.script), "--config", self.w.config(), "--json",
                 "--actor", "auto:test", *argv],
                stdin=subprocess.DEVNULL, stdout=out, stderr=err, env=full,
            )  # fmt: skip
        self.procs.append(p)
        self.pids.append(p.pid)
        return p

    def result(self, tag: str, p: subprocess.Popen[bytes], timeout: float = 240) -> tuple[int, str]:
        code = p.wait(timeout=timeout)
        return code, (self.w.tmp / f"{tag}.out").read_text()

    def error(self, tag: str) -> dict:
        import json

        return json.loads((self.w.tmp / f"{tag}.out").read_text())["error"]

    def wait_mark(self, path: Path, p: subprocess.Popen[bytes], limit: float = 120) -> None:
        end = time.monotonic() + limit
        while not path.exists():
            assert p.poll() is None, "the process ended before the marker appeared"
            assert time.monotonic() < end, f"marker {path} never appeared"
            time.sleep(0.02)


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    from tests.adoptlib import world

    return world(tmp_path, private_home)


@pytest.fixture
def launcher(w: CW) -> Iterator[Launcher]:
    la = Launcher(w)
    yield la
    for pf in la.hook_pidfiles:  # a hook pid recorded by the hook itself, still the same `sleep`
        if pf.exists() and pf.read_text().strip().isdigit():
            hp = int(pf.read_text())
            try:
                cmd = Path(f"/proc/{hp}/cmdline").read_bytes().split(b"\0")[0]
            except OSError:
                continue  # already gone
            if Path(cmd.decode()).name == "sleep":
                os.kill(hp, signal.SIGKILL)
    for p, pid in zip(la.procs, la.pids, strict=True):  # only PIDs started here, still running
        if p.poll() is None:
            assert p.pid == pid
            os.kill(pid, signal.SIGKILL)
            p.wait()


def records(w: CW) -> list[tuple[str, str, str]]:
    return [(r["name"], r["state"], r["id"]) for r in w.rows("SELECT name, state, id FROM records")]


# -- (a) two concurrent creates on one clone -------------------------------------------------------


def test_the_second_create_waits_for_the_clone_lease_then_succeeds(
    w: CW, launcher: Launcher
) -> None:
    mark, release, probe = w.tmp / "held", w.tmp / "release", w.tmp / "asked"
    a = launcher.start("a", "create", "--repo", REPO, "--name", "first",
                       HOLD_MARK=str(mark), HOLD_RELEASE=str(release))  # fmt: skip
    launcher.wait_mark(mark, a)  # the first caller is inside create, holding the clone lease
    b = launcher.start("b", "create", "--repo", REPO, "--name", "second",
                       LEASE_MARK=str(probe), WTCTL_LEASE_WAIT="240s")  # fmt: skip
    launcher.wait_mark(probe, b)
    time.sleep(1.0)  # (not the ordering: B cannot finish while A holds the lease, asserted next)
    assert b.poll() is None
    assert w.count("ids") == 1  # B has allocated nothing: it is still waiting for the lease
    held = w.rows("SELECT pid FROM leases WHERE name LIKE 'clone:%'")
    assert [r["pid"] for r in held] == [a.pid]  # the lease B waits for is still A's
    release.touch()
    assert launcher.result("a", a)[0] == 0
    assert launcher.result("b", b)[0] == 0
    names = sorted((n, s) for n, s, _ in records(w))
    assert names == [("first", "active"), ("second", "active")]
    assert w.count("ids") == 2
    assert w.rows("SELECT count(*) AS n FROM leases")[0]["n"] == 0  # nothing left held


def test_a_short_lease_wait_ends_busy_and_burns_no_id(w: CW, launcher: Launcher) -> None:
    mark, release = w.tmp / "held", w.tmp / "release"
    a = launcher.start("a", "create", "--repo", REPO, "--name", "first",
                       HOLD_MARK=str(mark), HOLD_RELEASE=str(release))  # fmt: skip
    launcher.wait_mark(mark, a)
    ids_before = w.count("ids")
    b = launcher.start("b", "create", "--repo", REPO, "--name", "second", WTCTL_LEASE_WAIT="1s")
    assert launcher.result("b", b)[0] == 12
    assert launcher.error("b")["code"] == "busy"
    assert w.count("ids") == ids_before  # no record id burned
    assert ids_before == 1 and records(w) == []  # A holds only its id (its record comes after)
    release.touch()
    assert launcher.result("a", a)[0] == 0
    # the refused caller simply retries
    c = launcher.start("c", "create", "--repo", REPO, "--name", "second")
    assert launcher.result("c", c)[0] == 0
    assert sorted((n, s) for n, s, _ in records(w)) == [("first", "active"), ("second", "active")]


# -- (b), (c) the same name twice ------------------------------------------------------------------


def test_the_same_name_and_holder_twice_returns_the_record_reused(w: CW, capsys) -> None:  # noqa: ANN001
    first = w.create(capsys, "--name", "again", "--holder", "h1", "--no-bootstrap")
    assert first.code == 0, (first.out, first.err)
    rec = first.json()["record"]
    assert first.json().get("reused") in (None, False)
    ids = w.count("ids")
    before = (w.count("records"), w.g(["worktree", "list", "--porcelain"]), w.refs())
    second = w.create(capsys, "--name", "again", "--holder", "h1", "--no-bootstrap")
    assert second.code == 0, (second.out, second.err)
    data = second.json()
    assert data["reused"] is True and data["record"]["id"] == rec["id"]
    assert data["branch_action"] is None and data["bootstrap"] is None and data["dry_run"] is False
    assert (w.count("records"), w.g(["worktree", "list", "--porcelain"]), w.refs()) == before
    assert w.count("ids") == ids + 1  # the one thing a retry costs: a record id (step 5 runs first)
    # a third time, as a dry run: the same answer
    third = w.create(capsys, "--dry-run", "--name", "again", "--holder", "h1", "--no-bootstrap")
    assert third.code == 0 and third.json()["reused"] is True
    assert w.count("ids") == ids + 1  # a dry run allocates no id (it uses a preview id)


def test_the_same_name_with_another_holder_is_refused_path_exists(w: CW, capsys) -> None:  # noqa: ANN001
    first = w.create(capsys, "--name", "again", "--holder", "h1", "--no-bootstrap")
    rid = first.json()["record"]["id"]
    for holder in (["--holder", "h2"], []):
        err = refused(
            w.create(capsys, "--name", "again", *holder, "--no-bootstrap"), 20, "path_exists"
        )
        assert err["holder_id"] == rid
    assert w.count("records") == 1


def test_the_same_branch_with_another_holder_is_refused_branch_in_use(w: CW, capsys) -> None:  # noqa: ANN001
    first = w.create(capsys, "--branch", "local-b", "--holder", "h1", "--no-bootstrap")
    assert first.code == 0, (first.out, first.err)
    rid = first.json()["record"]["id"]
    err = refused(
        w.create(capsys, "--branch", "local-b", "--holder", "h2", "--no-bootstrap"),
        20,
        "branch_in_use",
    )
    assert err["holder_id"] == rid
    again = w.create(capsys, "--branch", "local-b", "--holder", "h1", "--no-bootstrap")
    assert again.code == 0 and again.json()["reused"] is True
    assert again.json()["record"]["id"] == rid


# -- (e) a caller ended by SIGTERM does not leave its lease held ----------------------


def test_a_caller_ended_by_sigterm_inside_create_does_not_block_the_next_call(
    w: CW, launcher: Launcher
) -> None:
    mark, release = w.tmp / "held", w.tmp / "release"  # (release is never touched)
    a = launcher.start("a", "create", "--repo", REPO, "--name", "first",
                       HOLD_MARK=str(mark), HOLD_RELEASE=str(release))  # fmt: skip
    launcher.wait_mark(mark, a)  # A holds the per-clone lease
    assert w.rows("SELECT count(*) AS n FROM leases WHERE name LIKE 'clone:%'")[0]["n"] == 1
    os.kill(launcher.pids[0], signal.SIGTERM)  # the PID recorded at launch
    assert a.wait(timeout=60) == -signal.SIGTERM
    # lease_wait is 4 minutes: a call that had to wait for A's lease would run into the bound below
    b = launcher.start("b", "create", "--repo", REPO, "--name", "second", WTCTL_LEASE_WAIT="240s")
    assert launcher.result("b", b, timeout=120)[0] == 0
    assert [(n, s) for n, s, _ in records(w)] == [("second", "active")]  # A left no record
    assert w.rows("SELECT count(*) AS n FROM leases")[0]["n"] == 0


def test_a_caller_ended_by_sigterm_during_a_hook_does_not_block_the_next_call(
    w: CW, launcher: Launcher
) -> None:
    hook_mark, hook_pid = w.tmp / "hook-running", w.tmp / "hook.pid"
    launcher.hook_pidfiles.append(hook_pid)
    w.top["hooks"] = {
        "pre-create": [{"cmd": f"echo $$ > {hook_pid}; touch {hook_mark}; exec sleep 30"}]
    }
    a = launcher.start("a", "create", "--repo", REPO, "--name", "first")
    launcher.wait_mark(hook_mark, a)  # the hook runs under A's per-clone lease
    hpid = int(hook_pid.read_text())
    os.kill(hpid, 0)  # alive
    held = w.rows("SELECT pid FROM leases WHERE name LIKE 'clone:%'")
    assert [r["pid"] for r in held] == [a.pid]
    os.kill(launcher.pids[0], signal.SIGTERM)  # the PID recorded at launch
    # run_step turns SIGTERM into SystemExit(128 + 15), so A unwinds and exits 143 (not by signal)
    assert a.wait(timeout=60) == 128 + signal.SIGTERM
    end = time.monotonic() + 30  # the hook's process group was killed with A
    while True:
        try:
            os.kill(hpid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < end, "the hook outlived the caller"
        time.sleep(0.05)
    # A released its leases when it unwound: nothing is left to take over
    assert w.rows("SELECT count(*) AS n FROM leases")[0]["n"] == 0
    del w.top["hooks"]
    b = launcher.start("b", "create", "--repo", REPO, "--name", "second", WTCTL_LEASE_WAIT="240s")
    assert launcher.result("b", b, timeout=120)[0] == 0
    assert [(n, s) for n, s, _ in records(w)] == [("second", "active")]
    assert w.rows("SELECT count(*) AS n FROM leases")[0]["n"] == 0
    # the same arguments again (a retry after the timeout) are the ordinary refusal for a live name
    c = launcher.start("c", "create", "--repo", REPO, "--name", "second", "--holder", "h1")
    assert launcher.result("c", c)[0] == 20
    assert launcher.error("c")["reason"] == "path_exists"
