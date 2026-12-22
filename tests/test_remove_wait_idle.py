"""``remove --wait-idle`` (docs/interface.md, In-use detection, Waiting).

It only waits: the verdict is the in-use check's, and every check runs after the wait.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.removallib import FakeScanner
from tests.removelib import RR
from tests.test_remove_review1 import make_partial
from tests.throwlib import TW
from wtctl import inuse
from wtctl.gateway import Gateway, ProcessInfo, ScannerUnavailable, SystemClock


class Clock(SystemClock):
    """Real time, plus what the fake ``sleep`` adds (so a wait costs a test nothing)."""

    def __init__(self) -> None:
        self.offset = 0.0
        self.slept: list[float] = []
        self.on_sleep: Callable[[], None] = lambda: None

    def monotonic(self) -> float:
        # frozen apart from the sleeps, so the number of waits is exact
        return self.offset

    def sleep(self, seconds: float) -> None:
        self.offset += seconds
        self.slept.append(seconds)
        self.on_sleep()


class Busy(FakeScanner):
    """A process inside ``path`` for as long as ``busy`` says so."""

    def __init__(self, busy: Callable[[], bool] = lambda: True) -> None:
        super().__init__()
        self.path = ""
        self.busy = busy

    def scan(self, target: str | None = None) -> list[ProcessInfo]:
        super().scan(target)
        return [ProcessInfo(999999, "leaving", self.path, ())] if self.busy() else []


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def w(tmp_path: Path, private_home: Path, inproc, capsys, clock: Clock) -> RR:  # noqa: ANN001
    world = RR(tmp_path, private_home)
    world.start(capsys)
    world.gateway_extra = {"clock": clock, "sleep": clock.sleep}
    return world


def busy_until(w: RR, clock: Clock, seconds: float) -> Busy:
    scanner = Busy(lambda: clock.offset < seconds)
    scanner.path = str(w.wt)
    w.scanner = scanner
    return scanner


# -- the worktree ------------------------------------------------------------------------------


def test_a_process_that_leaves_within_the_wait_lets_removal_proceed(w: RR, clock: Clock) -> None:
    busy_until(w, clock, 3)
    data = w.removed("--wait-idle", "10s")
    assert data["checks"]["in_use"]["status"] == "pass"
    assert clock.slept == [1.0, 1.0, 1.0]
    assert not w.wt.exists() and w.state_of() == "removed"


def test_a_process_that_stays_gives_the_usual_refusal(w: RR, clock: Clock) -> None:
    busy_until(w, clock, 10**9)
    plain = w.refused()
    assert clock.slept == []  # without the flag nothing waits
    waited = w.refused("--wait-idle", "5s")
    assert sum(clock.slept) == 5.0 and max(clock.slept) <= 1.0
    assert waited == plain and waited["reason"] == "in_use"
    assert waited["processes"][0]["pid"] == 999999
    assert w.intact()


def test_the_largest_duration_is_ten_minutes(w: RR, clock: Clock) -> None:
    busy_until(w, clock, 10**9)
    w.refused("--wait-idle", "10m")
    assert sum(clock.slept) == 600.0


def test_an_unavailable_scan_is_not_retried(w: RR, clock: Clock) -> None:
    class Gone(FakeScanner):
        def scan(self, target: str | None = None) -> list[ProcessInfo]:
            raise ScannerUnavailable("no scanner")

    w.scanner = Gone()
    err = w.refused("--wait-idle", "1m")
    assert err["reason"] == "in_use" and err["processes"] == [] and clock.slept == []
    assert w.intact()


@pytest.mark.parametrize("value", ["5s", "10m", "600s"])
def test_an_idle_tree_is_not_waited_for(w: RR, clock: Clock, value: str) -> None:
    w.removed("--wait-idle", value)
    assert clock.slept == []


@pytest.mark.parametrize(
    "value",
    [
        "11m", "601s", "1h", "1d", "0s", "10", "s", "", "1.5s", "-1s", "01s", "1s\n", " 1s",
        "1S", "\uff11s", "\u0661s", "1s;true", "9" * 30 + "s", "9" * 5000 + "s",
    ],
)  # fmt: skip
def test_a_bad_duration_is_a_usage_error(w: RR, clock: Clock, value: str) -> None:
    for extra in ([], ["--dry-run"]):
        r = w.rm(f"--wait-idle={value}", *extra)
        assert r.code == 2, (value[:20], r.out, r.err)
        assert len(r.out) < 2000
    assert clock.slept == [] and w.intact()


def test_dry_run_ignores_it(w: RR, clock: Clock) -> None:
    busy_until(w, clock, 10**9)
    r = w.rm("--wait-idle", "5s", "--dry-run")
    assert r.code == 0, r.err
    assert r.json()["checks"]["in_use"]["status"] == "fail" and clock.slept == []


def test_status_has_no_such_flag(w: RR, capsys) -> None:  # noqa: ANN001
    assert w.status(capsys, "--wait-idle", "5s").code == 2


def test_only_the_record_lease_is_held_while_waiting(w: RR, clock: Clock) -> None:
    hook_ran = w.tmp / "hook-ran"
    w.top["hooks"] = {"pre-remove": [{"cmd": f"touch {hook_ran}"}]}
    scanner = Busy(lambda: clock.offset < 2 or (hook_ran.exists() and clock.offset < 4))
    scanner.path = str(w.wt)
    w.scanner = scanner
    held: list[tuple[bool, list[str]]] = []

    def look() -> None:
        rows = w.rows("SELECT name FROM leases")
        held.append((hook_ran.exists(), [r["name"] for r in rows]))

    clock.on_sleep = look
    w.removed("--wait-idle", "5s")
    # waits twice: before step 2, and with what is left after the hooks, before step 9
    assert [after for after, _ in held] == [False, False, True, True]
    assert all(len(names) == 1 and w.rid in names[0] for _, names in held), held
    assert sum(clock.slept) == 4.0


def test_the_second_wait_only_has_what_the_first_left(w: RR, clock: Clock) -> None:
    hook_ran = w.tmp / "hook-ran"
    w.top["hooks"] = {"pre-remove": [{"cmd": f"touch {hook_ran}"}]}
    scanner = Busy(lambda: clock.offset < 3 or hook_ran.exists())
    scanner.path = str(w.wt)
    w.scanner = scanner
    err = w.refused("--wait-idle", "5s")
    assert err["reason"] == "in_use" and hook_ran.exists()
    assert sum(clock.slept) == 5.0 and w.intact()


def once(clock: Clock, action: Callable[[], object]) -> None:
    def run() -> None:
        clock.on_sleep = lambda: None
        action()

    clock.on_sleep = run


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda w: (w.wt / "late.txt").write_text("new work"), "dirty"),
        (lambda w: (w.admin / "locked").write_text("mine"), "locked"),
        (lambda w: (w.wt / ".git").unlink(), "unlinked"),
        (lambda w: w.db_exec("INSERT INTO holders VALUES (?, 'late')", w.rid), "held"),
    ],
    ids=["dirty", "locked", "unlinked", "held"],
)
def test_what_changes_during_the_wait_is_seen(
    w: RR, clock: Clock, change: Callable[[RR], object], reason: str
) -> None:
    busy_until(w, clock, 2)
    once(clock, lambda: change(w))
    err = w.refused("--wait-idle", "5s")
    assert err["reason"] == reason
    # refused by steps 2 to 4 run after the wait (or by step 6), not only by the step-9 re-check
    assert ("fetch" in err["checks"]) == (reason == "dirty"), err["checks"]
    assert clock.slept and w.wt.is_dir() and w.admin.is_dir() and w.state_of() == "active"


def test_a_tree_that_fails_integrity_is_not_waited_for(w: RR, clock: Clock) -> None:
    busy_until(w, clock, 10**9)
    (w.wt / ".git").unlink()
    assert w.refused("--wait-idle", "5s")["reason"] == "unlinked"
    assert clock.slept == []


def test_a_lost_record_lease_stops_the_wait(
    w: RR, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl import remover
    from wtctl.errors import WtctlError

    busy_until(w, clock, 10**9)

    def lost(self: remover.Remover) -> None:
        if clock.slept:
            raise WtctlError("busy", "the lease was lost during the removal")

    monkeypatch.setattr(remover.Remover, "_check_lease", lost)
    r = w.rm("--wait-idle", "1m")
    assert r.code == 12, (r.code, r.out)  # busy
    assert clock.slept == [1.0] and w.intact()


def test_a_partial_record_without_pointers_is_waited_for(w: RR, clock: Clock) -> None:
    make_partial(w)
    busy_until(w, clock, 2)
    w.removed("--wait-idle", "5s", human=True)
    assert clock.slept == [1.0, 1.0] and not w.wt.exists()


def test_a_partial_record_whose_process_stays_is_refused(w: RR, clock: Clock) -> None:
    make_partial(w)
    busy_until(w, clock, 10**9)
    assert w.refused("--wait-idle", "3s", human=True)["reason"] == "in_use"
    assert sum(clock.slept) == 3.0 and w.wt.is_dir()


def test_a_human_only_refusal_does_not_wait(w: RR, clock: Clock) -> None:
    make_partial(w)
    busy_until(w, clock, 10**9)
    w.refused("--wait-idle", "5s", code=13)
    assert clock.slept == []


# -- what the waits must not miss --------------------------------------------------------------


def test_pointers_written_back_during_a_partial_wait_run_the_content_checks(
    w: RR, clock: Clock
) -> None:
    pointer = (w.wt / ".git").read_text()
    make_partial(w)
    busy_until(w, clock, 2)

    def restore() -> None:
        (w.wt / ".git").write_text(pointer)
        (w.wt / "late.txt").write_text("new work")

    once(clock, restore)
    err = w.refused("--wait-idle", "5s", human=True)
    assert err["reason"] == "dirty"
    assert (w.wt / "late.txt").read_text() == "new work" and w.admin.is_dir()
    assert w.state_of() == "partial"


def after_hook(w: RR, clock: Clock) -> Path:
    """A process that is inside the tree for one sleep once the pre-remove hook has run."""
    hook_ran = w.tmp / "hook-ran"
    w.top["hooks"] = {"pre-remove": [{"cmd": f"touch {hook_ran}"}]}
    scanner = Busy(lambda: hook_ran.exists() and not clock.slept)
    scanner.path = str(w.wt)
    w.scanner = scanner
    return hook_ran


def nested_repo(w: RR) -> Path:
    path = w.wt / "node_modules" / "x"
    path.mkdir(parents=True)
    w.g(["init", "-q"], cwd=path)
    w.commit("only-copy", path)
    return path


def test_what_the_awaited_process_wrote_is_checked_after_the_second_wait(
    w: RR, clock: Clock
) -> None:
    after_hook(w, clock)
    once(clock, lambda: nested_repo(w))
    err = w.refused("--wait-idle", "5s")
    assert err["reason"] == "dirty" and err["checks"]["nested_repos"]["status"] == "fail"
    assert (w.wt / "node_modules" / "x" / ".git").is_dir() and w.intact()


def test_a_second_wait_with_no_change_still_removes(w: RR, clock: Clock) -> None:
    hook_ran = after_hook(w, clock)
    w.removed("--wait-idle", "5s")
    assert hook_ran.exists() and clock.slept == [1.0] and not w.wt.exists()


def test_what_force_overrode_is_not_refused_after_the_second_wait(w: RR, clock: Clock) -> None:
    after_hook(w, clock)
    (w.wt / "mine.txt").write_text("overridden")
    nested_repo(w)
    w.removed("--wait-idle", "5s", "--force", human=True)
    assert clock.slept == [1.0] and not w.wt.exists()


def slow_walk(monkeypatch: pytest.MonkeyPatch, clock: Clock, seconds: float = 7.0) -> None:
    real = inuse.collect_dir_ids

    def walk(*args: Any, **kw: Any) -> Any:
        clock.offset += seconds
        return real(*args, **kw)

    monkeypatch.setattr(inuse, "collect_dir_ids", walk)


def test_the_walk_and_the_first_scan_are_not_charged_to_the_wait(
    w: RR, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_walk(monkeypatch, clock)
    scans: list[int] = []

    def busy() -> bool:
        if not scans:
            clock.offset += 7.0  # a slow first scan
        scans.append(1)
        return not clock.slept

    scanner = Busy(busy)
    scanner.path = str(w.wt)
    w.scanner = scanner
    w.removed("--wait-idle", "5s")
    assert clock.slept == [1.0]


def test_an_idle_first_wait_leaves_the_whole_budget_for_the_second(
    w: RR, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    slow_walk(monkeypatch, clock)
    hook_ran = w.tmp / "hook-ran"
    w.top["hooks"] = {"pre-remove": [{"cmd": f"touch {hook_ran}"}]}
    scanner = Busy(lambda: hook_ran.exists() and len(clock.slept) < 2)
    scanner.path = str(w.wt)
    w.scanner = scanner
    w.removed("--wait-idle", "5s")
    assert clock.slept == [1.0, 1.0]


def test_time_between_the_waits_is_not_charged(
    w: RR, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl import remover

    hooked: list[float] = []
    real = remover.Remover._pre_hooks

    def slow_hooks(self: remover.Remover) -> None:
        real(self)
        clock.offset += 100.0
        hooked.append(clock.offset)

    monkeypatch.setattr(remover.Remover, "_pre_hooks", slow_hooks)
    scanner = Busy(lambda: not clock.slept or (bool(hooked) and clock.offset < hooked[0] + 2))
    scanner.path = str(w.wt)
    w.scanner = scanner
    w.removed("--wait-idle", "5s")
    assert clock.slept == [1.0, 1.0, 1.0]


def test_a_process_matched_only_by_its_cwd_identity_is_waited_for(w: RR, clock: Clock) -> None:
    st = w.wt.stat()

    class Sandboxed(FakeScanner):
        def scan(self, target: str | None = None) -> list[ProcessInfo]:
            if clock.offset >= 2:
                return []
            return [ProcessInfo(999999, "boxed", "/elsewhere", (), cwd_id=(st.st_dev, st.st_ino))]

    w.scanner = Sandboxed()
    w.removed("--wait-idle", "5s")
    assert clock.slept == [1.0, 1.0]


def test_the_record_is_resolved_again_after_the_wait(w: RR, clock: Clock) -> None:
    busy_until(w, clock, 2)
    once(clock, lambda: w.db_exec("UPDATE records SET owned = 0 WHERE id = ?", w.rid))
    w.refused("--wait-idle", "5s", code=13)
    assert w.intact()


def test_the_record_is_read_again_after_a_partial_wait(w: RR, clock: Clock) -> None:
    make_partial(w)
    busy_until(w, clock, 2)
    once(clock, lambda: w.db_exec("UPDATE records SET admin_dir = NULL WHERE id = ?", w.rid))
    err = w.refused("--wait-idle", "5s", human=True)
    assert err["reason"] == "main_worktree"
    assert w.wt.is_dir() and w.admin.is_dir()


def test_a_partial_record_with_pointers_is_waited_for(w: RR, clock: Clock) -> None:
    make_partial(w, drop_dotgit=False)
    busy_until(w, clock, 2)
    w.removed("--wait-idle", "5s", human=True)
    assert clock.slept == [1.0, 1.0] and not w.wt.exists()


# -- real processes ----------------------------------------------------------------------------


class Sleeper:
    """A ``sleep`` that is not our child (wtctl's own descendants are never counted, and in
    process the test is wtctl). Its PID is recorded at launch; only that process is stopped."""

    def __init__(self, cwd: Path, seconds: str) -> None:
        script = 'sleep "$1" </dev/null >/dev/null 2>&1 & echo $!'
        out = subprocess.run(
            ["/bin/sh", "-c", script, "sh", seconds],
            cwd=cwd, capture_output=True, check=True, timeout=10,
        )  # fmt: skip
        self.pid = int(out.stdout)
        self.cmdline = b"sleep\0" + seconds.encode() + b"\0"
        deadline = time.monotonic() + 5
        while not self.alive():
            assert time.monotonic() < deadline, "child did not start"
            time.sleep(0.01)

    def alive(self) -> bool:
        try:
            return Path(f"/proc/{self.pid}/cmdline").read_bytes() == self.cmdline
        except OSError:
            return False

    def stop(self) -> None:
        if self.alive():
            try:
                os.kill(self.pid, signal.SIGKILL)
            except ProcessLookupError:  # exited between alive() and the kill
                pass


@pytest.mark.skipif(not Path("/proc/self/cwd").exists(), reason="needs /proc")
def test_real_processes_are_waited_for_and_never_signalled(w: RR) -> None:
    w.gateway_extra = None  # the real clock and sleep
    w.scanner = Gateway().scanner  # type: ignore[assignment]
    stays = Sleeper(w.wt, "60")
    try:
        err = w.refused("--wait-idle", "1s")
        assert [x["pid"] for x in err["processes"]] == [stays.pid]
        assert stays.alive() and w.intact()
    finally:
        stays.stop()
    leaves = Sleeper(w.wt, "3")
    try:
        assert w.refused()["reason"] == "in_use"  # it is there before the wait
        started = time.monotonic()
        w.removed("--wait-idle", "1m")
        assert not leaves.alive() and not w.wt.exists()
        assert time.monotonic() - started < 40
    finally:
        leaves.stop()


# -- throwaways --------------------------------------------------------------------------------


class Throw:
    def __init__(self, tmp_path: Path, home: Path, clock: Clock) -> None:
        self.w = TW(tmp_path, home).build()
        self.rec: dict[str, Any] = self.w.made("--source", "local")
        self.path = Path(self.rec["path"])
        self.clock = clock

    def rm(self, *argv: str) -> Any:
        gw = Gateway(scanner=self.w.scanner, clock=self.clock, sleep=self.clock.sleep)
        return self.w.rm(self.rec["id"], *argv, gateway=gw)

    def busy_until(self, seconds: float) -> None:
        scanner = Busy(lambda: self.clock.offset < seconds)
        scanner.path = str(self.path)
        self.w.scanner = scanner


@pytest.fixture
def t(tmp_path: Path, private_home: Path, clock: Clock) -> Throw:
    return Throw(tmp_path, private_home, clock)


def test_a_throwaway_is_waited_for(t: Throw) -> None:
    t.busy_until(2)
    r = t.rm("--wait-idle", "5s")
    assert r.code == 0, r.err
    assert t.clock.slept == [1.0, 1.0] and not t.path.exists()


def test_a_busy_throwaway_is_refused_after_the_wait(t: Throw) -> None:
    t.busy_until(10**9)
    assert t.w.failed(t.rm("--wait-idle", "3s"), 20)["reason"] == "in_use"
    assert sum(t.clock.slept) == 3.0 and t.path.is_dir()
    assert t.w.state_of(t.rec["id"]) == "active" and t.w.leases() == []


def test_a_replaced_throwaway_is_not_waited_for(t: Throw) -> None:
    t.busy_until(10**9)
    t.path.rename(t.path.with_name("moved-away"))
    t.path.mkdir()
    t.w.failed(t.rm("--wait-idle", "5s"), 20)
    assert t.clock.slept == [] and t.path.is_dir()


def test_the_throwaway_record_is_read_again_after_the_wait(t: Throw) -> None:
    hook_ran = t.w.tmp / "hook-ran"
    t.w.top["hooks"] = {"pre-remove": [{"cmd": f"touch {hook_ran}"}]}
    t.busy_until(2)
    once(t.clock, lambda: t.w.set_state(t.rec["id"], "creating"))
    t.w.failed(t.rm("--wait-idle", "5s"), 12)
    assert not hook_ran.exists() and t.path.is_dir()


def test_a_throwaway_whose_directory_is_gone_is_waited_for(t: Throw) -> None:
    t.busy_until(2)
    shutil.rmtree(t.path)
    r = t.rm("--wait-idle", "5s")
    assert r.code == 0, r.err
    assert t.clock.slept == [1.0, 1.0] and t.w.state_of(t.rec["id"]) == "gone"
