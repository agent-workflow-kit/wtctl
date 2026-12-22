"""End to end, worktree setup: two worktrees of one project side by side, as a hook drives them.

The real ``wtctl`` command runs in child processes (stdin /dev/null, JSON, ``auto:hook``), against
real git and the project's own shell scripts, with a private HOME and XDG tree and no network
(docs/interface.md, Worktree setup and Unattended use). The fixture project declares two variables
(a port from a range of exactly two, and a database name), a file database and a long-lived server
(a ``sleep``) that its scripts create and stop.

Each test builds its own world under ``tmp_path``, so the tests are independent and parallel-safe.
Every process the scripts start is stopped by its exact, re-verified PID.
"""

from __future__ import annotations

import os
import signal
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.schemacheck import validate
from tests.test_local_e2e import E2E, REPO

pytestmark = pytest.mark.skipif(not Path("/proc/self/environ").exists(), reason="reads /proc")

HUMAN = ("--actor", "human:tester")
PORTS = {"3100", "3101"}  # the whole generated range: a third live worktree has no value
SERVER = ["sleep", "3000"]

DECLARATION = """\
version: 1
variables:
  - {name: PORT, file: .env.local, integer: {min: 3100, max: 3101}}
  - {name: DB_NAME, file: .env.local, identifier: {min_length: 12}}
scripts:
  pre-create: {run: [scripts/pre-create.sh], timeout: 8}
  post-create: {run: [scripts/post-create.sh], timeout: 30}
  pre-remove: {run: [scripts/pre-remove.sh], timeout: 60}
  post-remove: {run: [scripts/post-remove.sh], timeout: 30}
"""

# The scripts take every per-worktree value from the environment and log one line per run to the
# file the caller names (the caller's environment reaches them); pre-create and post-remove run in
# a private directory, so they are self-contained.
LOG_LINE = (
    'echo "$WTCTL_EVENT|$WTCTL_ID|$PORT|$DB_NAME|$(pwd)|$WTCTL_PATH|$WTCTL_MAIN_CHECKOUT'
    '|$WTCTL_REPO" >> "$EVENT_LOG"'
)
SCRIPTS = {
    "pre-create": LOG_LINE,
    "post-create": (
        'mkdir -p .data .run\necho "seeded $DB_NAME" > ".data/db-$DB_NAME"\n'
        "sleep 3000 </dev/null >/dev/null 2>&1 &\n" + "echo $! > .run/pid\n" + LOG_LINE
    ),
    "pre-remove": (
        LOG_LINE + "\n"
        'if [ -f .run/pid ]; then kill "$(cat .run/pid)" 2>/dev/null || true; fi\n'
        'rm -f ".data/db-$DB_NAME"\n'
        "n=0\n"
        'while [ -f .run/pid ] && kill -0 "$(cat .run/pid)" 2>/dev/null && [ $n -lt 300 ]; do\n'
        "  n=$((n+1)); sleep 0.1\ndone\n"
    ),
    "post-remove": LOG_LINE,
}


def _cmdline(pid: int) -> list[str]:
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return []
    return [p.decode() for p in raw.split(b"\0") if p]


def _environ(pid: int) -> dict[str, str]:
    raw = Path(f"/proc/{pid}/environ").read_bytes()
    pairs = (p.decode().partition("=") for p in raw.split(b"\0") if p)
    return {k: v for k, _, v in pairs}


class Project(E2E):
    """The local-mode world of test_local_e2e plus a committed declaration and its scripts."""

    def __init__(self, tmp: Path, home: Path, *, opted_in: bool = True) -> None:
        super().__init__(tmp, home)
        self.log = tmp / "events.log"
        self.top["lease_wait"] = "20s"  # pre-create timeout * 2 must fit in it
        self.servers: list[int] = []
        # a caller that has the main checkout's names loaded must not leak them to the scripts
        self.env.update({"EVENT_LOG": str(self.log), "PORT": "1", "DB_NAME": "from-caller"})
        if opted_in:
            self.repo_cfg["setup"] = {"enabled": True}
        (self.clone / ".gitignore").write_text(".env.local\n.data/\n.run/\n")
        (self.clone / ".worktree").write_text(DECLARATION)
        (self.clone / "scripts").mkdir()
        for event, body in SCRIPTS.items():
            script = self.clone / "scripts" / f"{event}.sh"
            script.write_text("#!/bin/sh\n" + body + "\n")
            script.chmod(0o755)
        self.main_env = self.clone / ".env.local"
        self.main_env.write_text("# the main checkout\nPORT=3000\nDB_NAME=app\nKEEP=1\n")
        self.commit("setup")

    @property
    def state(self) -> Path:
        return self.home / ".local" / "state" / "wtctl"

    def made(self, *argv: str) -> dict[str, Any]:  # setup scripts only run without --no-bootstrap
        rec = self.ok("create", "--repo", REPO, *argv, schema="wtctl/cli/create.json")["record"]
        pid_file = Path(rec["path"]) / ".run" / "pid"
        if pid_file.is_file():
            self.servers.append(int(pid_file.read_text()))
        return rec

    def events(self) -> list[dict[str, str]]:
        if not self.log.exists():
            return []
        keys = ["event", "id", "port", "db", "cwd", "path", "main", "repo"]
        rows = [line.split("|") for line in self.log.read_text().splitlines()]
        return [dict(zip(keys, r, strict=True)) for r in rows]

    def of(self, event: str, rec: dict[str, Any]) -> dict[str, str]:
        rows = [e for e in self.events() if e["event"] == event and e["id"] == rec["id"]]
        assert len(rows) == 1, (event, rows)
        return rows[0]

    def reservations(self) -> int:
        db = sqlite3.connect(self.state / "state.db", timeout=10)
        try:
            return int(db.execute("SELECT COUNT(*) FROM setup_reservations").fetchone()[0])
        finally:
            db.close()

    def is_server(self, pid: int, wt: Path | None = None) -> bool:
        """True while ``pid`` is still the server a script started (never a reused PID)."""
        if _cmdline(pid) != SERVER:
            return False
        try:
            cwd = Path(os.readlink(f"/proc/{pid}/cwd"))
        except OSError:
            return False
        return cwd == wt if wt else self.tmp in cwd.parents

    def stop_servers(self, pids: list[int] | None = None) -> None:
        """Stop servers by exact, re-verified PID: the given ones, else every one this world has.

        Every ``.run/pid`` under the worktree root counts too, so a create that failed after its
        post-create script started the server (before ``made`` recorded it) does not leak it.
        """
        if pids is None:
            found: set[int] = set()
            for f in self.root.rglob("pid"):
                if f.parent.name != ".run":
                    continue
                try:
                    text = f.read_text().strip()
                except OSError:
                    continue
                if text.isdigit():  # an empty or partial pid file is skipped
                    found.add(int(text))
            pids = sorted({*self.servers, *found})
        for pid in pids:
            if self.is_server(pid):  # command and a cwd under tmp_path
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    continue
        deadline = time.monotonic() + 30
        while any(self.is_server(p) for p in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        for pid in pids:
            if self.is_server(pid):
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    continue
        deadline = time.monotonic() + 5
        while any(self.is_server(p) for p in pids) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not [p for p in pids if self.is_server(p)], "a setup server is still running"

    def wait_gone(self, pid: int) -> None:
        deadline = time.monotonic() + 30
        while _cmdline(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _cmdline(pid)


@pytest.fixture
def p(tmp_path: Path, private_home: Path) -> Iterator[Project]:
    proj = Project(tmp_path, private_home)
    try:
        yield proj
    finally:
        proj.stop_servers()


def values(rec: dict[str, Any]) -> dict[str, str]:
    return {v["name"]: v["value"] for v in rec["setup"]["values"]}


def env_lines(rec: dict[str, Any]) -> list[str]:
    return (Path(rec["path"]) / ".env.local").read_text().splitlines()


def removed(p: Project, rec: dict[str, Any], *extra: str, **kw: Any) -> dict[str, Any]:
    code, out = p.wtctl("remove", rec["id"], "--yes", *extra, **kw)
    assert code == 0, (out, p.last_stderr)
    validate("wtctl/cli/remove.json", out)
    assert out["record"]["state"] == "removed" and not Path(rec["path"]).exists()
    return out


# -- side by side ------------------------------------------------------------------------------


def test_two_worktrees_get_distinct_values_and_their_scripts_see_only_their_own(p: Project) -> None:
    t0 = time.monotonic()
    main_before = p.main_env.read_bytes()
    a = p.made("--name", "a")
    b = p.made("--name", "b")
    va, vb = values(a), values(b)

    assert {va["PORT"], vb["PORT"]} == PORTS and va["DB_NAME"] != vb["DB_NAME"]
    assert all(len(v["DB_NAME"]) >= 12 and v["DB_NAME"] != "app" for v in (va, vb))
    assert a["setup"]["state"] == "ok" and a["setup"]["scripts"] is True
    assert {r["event"] for r in a["setup"]["results"]} == {"pre-create", "post-create"}

    # each env file holds its own values, the listed lines only are rewritten
    for rec, v in ((a, va), (b, vb)):
        assert env_lines(rec) == [
            "# the main checkout", f"PORT={v['PORT']}", f"DB_NAME={v['DB_NAME']}", "KEEP=1",
        ]  # fmt: skip
    assert p.main_env.read_bytes() == main_before  # the main checkout is only read

    # the scripts ran with the documented environment and saw their own values only
    for rec, v in ((a, va), (b, vb)):
        post = p.of("post-create", rec)
        assert (post["port"], post["db"]) == (v["PORT"], v["DB_NAME"])  # not the caller's
        assert post["cwd"] == post["path"] == rec["path"]
        assert post["main"] == str(p.clone) and post["repo"] == REPO
        pre = p.of("pre-create", rec)
        assert (pre["port"], pre["db"]) == (v["PORT"], v["DB_NAME"])
        assert pre["cwd"].startswith(str(p.state / "tmp")) and pre["cwd"] != rec["path"]
        # the file database is the worktree's own; the server was started with its own values
        dbs = sorted(f.name for f in (Path(rec["path"]) / ".data").iterdir())
        assert dbs == [f"db-{v['DB_NAME']}"]
        db_file = Path(rec["path"]) / ".data" / dbs[0]
        assert db_file.read_text() == f"seeded {v['DB_NAME']}\n"
    for rec, v in ((a, va), (b, vb)):
        pid = int((Path(rec["path"]) / ".run" / "pid").read_text())
        assert p.is_server(pid, Path(rec["path"]))
        env = _environ(pid)
        assert (env["PORT"], env["DB_NAME"]) == (v["PORT"], v["DB_NAME"])

    # show and status report the values and the results, and validate against the schemas
    for rec, v in ((a, va), (b, vb)):
        shown = p.ok("show", rec["id"], schema="wtctl/cli/show.json")
        assert values(shown) == v
        st = p.ok("status", rec["id"], schema="wtctl/cli/status.json")
        assert values(st) == v and st["would_remove"] is False  # its server runs
        got = {r["event"]: r for r in shown["setup"]["results"]}
        assert got["post-create"]["exit"] == 0 and got["post-create"]["timed_out"] is False
    listed = p.ok("list", schema="wtctl/cli/list.json")
    assert {values(r)["PORT"] for r in listed["records"]} == PORTS
    print(f"setup e2e side by side: {time.monotonic() - t0:.2f}s")


# -- removal of one leaves the other ------------------------------------------------------------


def test_removing_one_tears_down_only_it_and_values_are_reused_only_after_release(
    p: Project,
) -> None:
    t0 = time.monotonic()
    a = p.made("--name", "a")
    b = p.made("--name", "b")
    va, vb = values(a), values(b)
    b_pid = int((Path(b["path"]) / ".run" / "pid").read_text())
    a_pid = int((Path(a["path"]) / ".run" / "pid").read_text())
    b_env = (Path(b["path"]) / ".env.local").read_bytes()

    # the range is spent: a third create fails cleanly and leaves nothing behind
    err = p.refused(12, "create", "--repo", REPO, "--name", "c")
    assert err["code"] == "create_failed" and err["details"]["cause"] == "values_exhausted"
    assert not (p.root / "c").exists() and p.reservations() == 2

    out = removed(p, a)
    assert "setup" not in out["record"]  # the values were released with the teardown
    assert p.reservations() == 1
    # pre-remove and post-remove ran with a's own values; post-remove from the private directory
    pre, post = p.of("pre-remove", a), p.of("post-remove", a)
    for ev in (pre, post):
        assert (ev["port"], ev["db"]) == (va["PORT"], va["DB_NAME"])
        assert ev["path"] == a["path"]
    assert pre["cwd"] == a["path"] and post["cwd"].startswith(str(p.state / "tmp"))
    assert not [e for e in p.events() if e["id"] == b["id"] and e["event"].endswith("remove")]
    p.wait_gone(a_pid)

    # b is untouched: files, record, and its server (still running with b's values)
    assert Path(b["path"]).is_dir() and (Path(b["path"]) / ".env.local").read_bytes() == b_env
    assert p.is_server(b_pid, Path(b["path"]))
    assert (_environ(b_pid)["PORT"], _environ(b_pid)["DB_NAME"]) == (vb["PORT"], vb["DB_NAME"])
    assert values(p.ok("show", b["id"], schema="wtctl/cli/show.json")) == vb

    # the value is reusable now that it was released, and not before: c gets a's port
    c = p.made("--name", "c")
    vc = values(c)
    assert vc["PORT"] == va["PORT"] and vc["DB_NAME"] not in (va["DB_NAME"], vb["DB_NAME"])
    assert (_environ(p.servers[-1])["PORT"]) == vc["PORT"]

    removed(p, b)
    assert not p.is_server(b_pid)
    removed(p, c)
    assert p.reservations() == 0
    for kept in ("setup-scripts", "setup-logs"):
        assert not list((p.state / kept).glob("*")), kept  # saved copies and logs are gone
    assert p.ok("list", schema="wtctl/cli/list.json")["records"] == []
    assert [d for d in p.root.rglob("*") if d.is_file()] == []  # no worktree file is left
    assert not any(p.is_server(pid) for pid in p.servers)
    assert p.git("worktree", "list", "--porcelain").count("worktree ") == 1
    print(f"setup e2e removal and reuse: {time.monotonic() - t0:.2f}s")


# -- a refused teardown ------------------------------------------------------------------------


def test_a_teardown_mismatch_refuses_removal_even_forced_and_a_retry_clears_it(p: Project) -> None:
    a = p.made("--name", "a")
    b = p.made("--name", "b")
    vb = values(b)
    pid = int((Path(b["path"]) / ".run" / "pid").read_text())
    env_file = Path(b["path"]) / ".env.local"
    good = env_file.read_text()
    env_file.write_text(good.replace(f"PORT={vb['PORT']}", "PORT=3000"))  # edited by hand

    err = p.refused(20, "remove", b["id"], "--yes")
    assert err["reason"] == "teardown" and err["details"]["cause"] == "env_mismatch"
    # neither --force nor --skip-teardown is available to a hook, and --force does not help a human
    p.refused(2, "remove", b["id"], "--yes", "--force")
    p.refused(2, "remove", b["id"], "--yes", "--skip-teardown")
    forced = p.refused(20, "remove", b["id"], "--yes", "--force", actor=HUMAN)
    assert forced["reason"] == "teardown" and forced["details"]["cause"] == "env_mismatch"
    st = p.ok("status", b["id"], schema="wtctl/cli/status.json")
    assert st["would_remove"] is False

    # nothing ran and nothing was lost: the worktree, its server and the other worktree stand
    assert not [e for e in p.events() if e["id"] == b["id"] and e["event"].endswith("remove")]
    assert Path(b["path"]).is_dir() and p.is_server(pid, Path(b["path"]))
    assert env_file.read_text() == good.replace(f"PORT={vb['PORT']}", "PORT=3000")  # untouched
    assert Path(a["path"]).is_dir() and p.reservations() == 2

    env_file.write_text(good)  # the cause is fixed: the retry goes through
    removed(p, b)
    assert p.of("pre-remove", b)["port"] == vb["PORT"] and p.reservations() == 1
    assert Path(a["path"]).is_dir()


# -- release -----------------------------------------------------------------------------------


def test_release_is_human_only_and_frees_values_a_skipped_teardown_kept(p: Project) -> None:
    a = p.made("--name", "a")
    b = p.made("--name", "b")
    va = values(a)
    # a human skips the teardown (the server has to be stopped by hand first)
    a_pid = int((Path(a["path"]) / ".run" / "pid").read_text())
    p.stop_servers([a_pid])  # only a's server; the fixture stops b's
    p.wait_gone(a_pid)
    out = removed(p, a, "--skip-teardown", actor=HUMAN)
    assert out["record"]["setup"]["teardown"] == "skipped" and values(out["record"]) == va
    assert any("reserved" in w for w in out["warnings"])
    assert not [e for e in p.events() if e["id"] == a["id"] and e["event"].endswith("remove")]
    assert p.reservations() == 2

    # the values stay reserved: no third create
    assert p.refused(12, "create", "--repo", REPO, "--name", "c")["details"]["cause"] == (
        "values_exhausted"
    )
    # release refuses a live record, an unknown id and an auto actor
    live = p.refused(20, "release", b["id"], actor=HUMAN)
    assert live["reason"] == "teardown" and live["details"]["cause"] == "record_live"
    assert p.refused(13, "release", a["id"])["code"] == "confirmation_required"
    assert p.reservations() == 2
    dry = p.wtctl("release", a["id"], "--dry-run", actor=HUMAN)[1]
    validate("wtctl/cli/release.json", dry)
    assert dry["dry_run"] is True and p.reservations() == 2

    code, rel = p.wtctl("release", a["id"], actor=HUMAN)
    assert code == 0, (rel, p.last_stderr)
    validate("wtctl/cli/release.json", rel)
    assert sorted(rel["released"]) == ["DB_NAME", "PORT"]
    assert rel["dry_run"] is False and p.reservations() == 1
    assert p.refused(10, "release", a["id"], actor=HUMAN)["code"] == "not_found"

    c = p.made("--name", "c")  # only now may the port be handed out again
    assert values(c)["PORT"] == va["PORT"]


# -- a repo that is not opted in -----------------------------------------------------------------


def test_a_repo_that_is_not_opted_in_is_unchanged(tmp_path: Path, private_home: Path) -> None:
    proj = Project(tmp_path, private_home, opted_in=False)  # .worktree is committed, not enabled
    try:
        rec = proj.made("--name", "plain")
        wt = Path(rec["path"])
        assert "setup" not in rec and rec["state"] == "active"
        assert not (wt / ".env.local").exists() and not (wt / ".data").exists()
        assert proj.events() == [] and proj.reservations() == 0
        assert "setup" not in proj.ok("show", rec["id"], schema="wtctl/cli/show.json")
        out = removed(proj, rec)
        assert "setup" not in out["record"] and proj.events() == []  # no script ran
        assert proj.refused(10, "release", rec["id"], actor=HUMAN)["code"] == "not_found"
    finally:
        proj.stop_servers()
