"""End to end: ``remove`` with a real process whose cwd is the worktree (docs/interface.md, In-use
detection, Waiting). Linux only: the scanner reads ``/proc``.

The process is a shell that writes a marker file and then blocks reading its stdin, so it exits
when the test closes the pipe: no sleeps decide the outcome, only markers and generous bounds.
Every process is recorded at launch and only that exact process is ended on teardown.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_local_e2e import E2E

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc scanner")


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> E2E:
    return E2E(tmp_path, private_home)


SCRIPT = 'echo up > "$1"; read _'


class Holder:
    def __init__(self, w: E2E, cwd: Path, marker: Path, name: str = "holder") -> None:
        sh = shutil.which("sh")
        assert sh
        exe = marker.parent / name
        exe.symlink_to(Path(sh).resolve())
        self.proc = subprocess.Popen(
            [str(exe), "-c", SCRIPT, "sh", str(marker)], cwd=cwd, env=w.env,
            stdin=subprocess.PIPE, start_new_session=True,
        )  # fmt: skip
        deadline = time.monotonic() + 60
        while not marker.exists():
            assert time.monotonic() < deadline, "holder never started"
            time.sleep(0.05)

    def release(self) -> None:
        """Let the process exit: its stdin pipe closes."""
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()


@pytest.fixture
def holders() -> Iterator[list[Holder]]:
    made: list[Holder] = []
    yield made
    for h in made:  # exactly the processes this test launched, by their Popen handle
        h.release()
        try:
            h.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            h.proc.kill()
            h.proc.wait(timeout=10)


def hold(w: E2E, holders: list[Holder], cwd: Path, name: str = "holder") -> Holder:
    h = Holder(w, cwd, w.tmp / f"up-{len(holders)}", name)
    holders.append(h)
    return h


def test_without_wait_idle_remove_refuses_in_use_and_names_the_process(
    w: E2E, holders: list[Holder]
) -> None:
    rec = w.made("--name", "busy")
    wt = Path(rec["path"])
    h = hold(w, holders, wt)
    err = w.refused(20, "remove", rec["id"], "--yes")
    assert err["reason"] == "in_use" and wt.is_dir()
    assert h.proc.pid in [p["pid"] for p in err["processes"]]
    # --force is human-only and in_use is never overridable
    w.refused(2, "remove", rec["id"], "--yes", "--force")
    assert h.proc.poll() is None  # wtctl never signals it


def test_wait_idle_clears_when_the_process_exits_within_the_wait(
    w: E2E, holders: list[Holder]
) -> None:
    rec = w.made("--name", "clears")
    wt = Path(rec["path"])
    h = hold(w, holders, wt)
    timer = threading.Timer(1.5, h.release)
    timer.start()
    try:
        out = w.ok("remove", rec["id"], "--yes", "--wait-idle", "120s")
    finally:
        timer.cancel()
    assert out["record"]["state"] == "removed" and not wt.exists()


def test_wait_idle_is_bounded_and_still_refuses_after_it_elapses(
    w: E2E, holders: list[Holder]
) -> None:
    rec = w.made("--name", "bounded")
    wt = Path(rec["path"])
    h = hold(w, holders, wt)
    start = time.monotonic()
    err = w.refused(20, "remove", rec["id"], "--yes", "--wait-idle", "3s")
    elapsed = time.monotonic() - start
    assert err["reason"] == "in_use" and wt.is_dir()
    assert h.proc.pid in [p["pid"] for p in err["processes"]]
    assert 2.5 <= elapsed < 90  # waited about the bound; generous ceiling for a loaded machine
    assert h.proc.poll() is None


def test_process_text_is_untrusted_and_output_stays_parseable(
    w: E2E, holders: list[Holder]
) -> None:
    rec = w.made("--name", "odd")
    wt = Path(rec["path"])
    # a command name with an escape sequence and a newline; a cwd path is the worktree's own
    h = hold(w, holders, wt, name="a\x1b[31mred\nb")
    err = w.refused(20, "remove", rec["id"], "--yes")  # parses as JSON and matches the schema
    mine = [p for p in err["processes"] if p["pid"] == h.proc.pid]
    assert len(mine) == 1
    # both texts arrive escaped: no raw control byte reaches a terminal or a model
    assert mine[0]["command"] == "a\\x1b[31mred\\x0ab"
    for field in ("command", "path"):
        assert all(c.isprintable() for c in mine[0][field])
    assert "\x1b" not in w.last_stderr  # the human message is not an escape-injection channel
