"""End to end: ``remove`` with a real process whose cwd is the worktree (docs/interface.md, In-use
detection, Waiting). Linux only: the scanner reads ``/proc``.

The process is a shell that writes a marker file and then blocks reading its stdin, so it exits
when the test closes the pipe: no sleeps decide the outcome, only markers and generous bounds.
Every process is recorded at launch and only that exact process is ended on teardown.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.test_local_e2e import E2E, HOOK

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="/proc scanner")


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> E2E:
    return E2E(tmp_path, private_home)


SCRIPT = 'echo up > "$1"; read _'


class Holder:
    def __init__(self, w: E2E, cwd: Path, marker: Path, name: str = "holder") -> None:
        sh = shutil.which("sh")
        assert sh
        bindir = marker.parent / f"{marker.name}-bin"  # one directory per holder: names never clash
        bindir.mkdir()
        exe = bindir / name  # the basename is what /proc/<pid>/comm shows (first 15 bytes)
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


def start_remove(w: E2E, *argv: str) -> subprocess.Popen[str]:
    """``wtctl remove ...`` as a hook runs it (argv and env as in ``E2E.wtctl``); not waited for."""
    w.write_config()
    return subprocess.Popen(
        [sys.executable, "-m", "wtctl", "--config", str(w.cfg), "--json", *HOOK, "remove", *argv],
        env=w.env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    )  # fmt: skip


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
    # a hook is not a human: --force is refused up front (exit 2), which says nothing about in_use
    w.refused(2, "remove", rec["id"], "--yes", "--force")
    # with a human actor --force is accepted, and in_use is still refused: nothing overrides it
    human = w.refused(20, "remove", rec["id"], "--yes", "--force", actor=("--actor", "human:t"))
    assert human["reason"] == "in_use" and wt.is_dir()
    assert h.proc.poll() is None  # wtctl never signals it


def test_wait_idle_clears_when_the_process_exits_within_the_wait(
    w: E2E, holders: list[Holder]
) -> None:
    rec = w.made("--name", "clears")
    wt = Path(rec["path"])
    h = hold(w, holders, wt)
    first = start_remove(w, rec["id"], "--yes", "--wait-idle", "120s")
    try:
        # A second call on the record exiting 12 `busy` proves only that the first remove holds
        # the record lease and is past process start-up. The lease is taken before the integrity,
        # baseline and mirror steps, so it does not prove the wait has begun. The 1.5 s dwell below
        # then makes it overwhelmingly likely, though not provable from outside, that the first
        # scan has happened. The guard after the dwell fails loudly if the first remove finished
        # before the release. The probe changes nothing: it only fails to take the lease.
        deadline = time.monotonic() + 60
        while True:
            code, _ = w.wtctl("remove", rec["id"], "--yes", "--lease-wait", "1s")
            if code == 12:
                break
            assert first.poll() is None, f"first remove ended early (probe exit {code})"
            assert time.monotonic() < deadline, f"first remove never held the lease ({code})"
        time.sleep(1.5)  # the wait spans several scans while the process is still there
        assert h.proc.poll() is None and first.poll() is None, "wait not exercised"
        h.release()
        out, err = first.communicate(timeout=120)
        assert first.returncode == 0, (out, err)
        assert json.loads(out)["record"]["state"] == "removed" and not wt.exists()
    finally:
        if first.poll() is None:  # only the process this test started
            first.terminate()
            try:
                first.wait(timeout=10)
            except subprocess.TimeoutExpired:
                first.kill()
                first.wait(timeout=10)
            first.communicate(timeout=10)  # drain and close the pipes: no ResourceWarning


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
    # a cwd whose name has an escape sequence and a newline, inside the worktree
    sub = wt / "d\x1b[31m\nx"
    sub.mkdir()
    # comm is the symlink's basename cut to 15 bytes, and the scanner strips one trailing newline,
    # so the name must not end in one: the newline sits in the middle
    name = "a\x1b[31mred\nb"
    assert len(name.encode()) <= 15 and not name.endswith("\n")
    h = hold(w, holders, sub, name=name)
    err = w.refused(20, "remove", rec["id"], "--yes")  # parses as JSON and matches the schema
    mine = [p for p in err["processes"] if p["pid"] == h.proc.pid]
    assert len(mine) == 1
    # both texts arrive escaped: no raw control byte reaches a terminal or a model
    assert mine[0]["command"] == "a\\x1b[31mred\\x0ab"
    assert mine[0]["path"] == str(sub.resolve()).replace("\x1b", "\\x1b").replace("\n", "\\x0a")
    for field in ("command", "path"):
        assert all(c.isprintable() for c in mine[0][field])
    assert "\x1b" not in w.last_stderr  # the human message is not an escape-injection channel
