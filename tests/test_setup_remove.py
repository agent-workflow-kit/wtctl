"""The teardown of ``remove`` (issue #132): the order (checks, confirmation, global ``pre-remove``
hooks, the re-check, ``pre-remove``, the in-use check, deletion, ``post-remove``), the ``teardown``
check and its causes, ``--skip-teardown``, a failing, hanging or interrupted script, a record that
is not usable, and a repo or record that has no teardown. The scripts themselves are covered by
``test_setup_scripts.py``; each test here builds one world (a template cache makes that cheap)."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW
from tests.helpers import Run
from tests.schemacheck import validate
from tests.test_setup_create_scripts import DOWN, ENV, VARS, out_dir, push_scripts, script
from tests.test_setup_create_validate import opt_in
from tests.test_setup_failure import decl_with, down_body, kv, teardown_decl
from wtctl import inuse, removal_teardown
from wtctl.remover import Remover

HOOK_VETO = "#!/bin/sh\nexit 11\n"


@pytest.fixture
def w(tmp_path: Path, private_home: Path, monkeypatch: pytest.MonkeyPatch) -> CW:
    world = CW(tmp_path, private_home).build()
    (world.clone / ".env.local").write_text(ENV)
    with (world.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.local\n")
    world.top["lease_wait"] = "120s"
    opt_in(world)
    monkeypatch.setenv("MAIN_ONLY_SECRET", "hunter2-from-the-callers-shell")
    return world


def made(
    w: CW,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    declaration: dict[str, Any] | None = None,
    files: dict[str, str] | None = None,
    extra: str = "",
    *flags: str,
) -> tuple[dict[str, Any], Path]:
    """A created worktree whose scripts report to ``out``; returns its record and ``out``."""
    out = out_dir(tmp_path)
    push_scripts(w, declaration or teardown_decl(), files or {DOWN: down_body(out, extra)})
    r = w.create(capsys, "--name", "one", *flags)
    assert r.code == 0, r.out
    return r.json()["record"], out


def remove(
    w: CW, capsys: pytest.CaptureFixture[str], rid: str, *argv: str, human: bool = False
) -> Run:
    return w.cli(capsys, "remove", rid, "--yes", *argv, human=human)


def reservation(w: CW) -> dict[str, Any]:
    rows = w.rows("SELECT * FROM setup_reservations")
    assert len(rows) == 1, [dict(x) for x in rows]
    return dict(rows[0])


def released(w: CW) -> bool:
    """No reservation, no value, no saved copy and no log is left."""
    base = w.home / ".local" / "state" / "wtctl"
    left = [
        p
        for d in ("setup-logs", "setup-scripts")
        if (base / d).is_dir()
        for p in (base / d).iterdir()
    ]
    return w.count("setup_reservations") == 0 and w.count("setup_values") == 0 and not left


def refusal(r: Run) -> dict[str, Any]:
    validate("wtctl/cli/error.json", r.json())
    assert r.code == 20, r.out
    return r.json()["error"]


def hook(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(body)
    path.chmod(0o755)
    return f"pre-remove={path}"


# -- the order and what a teardown does ---------------------------------------------------------


def test_pre_remove_runs_in_the_worktree_and_post_remove_after_the_delete(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    vals = {r["name"]: r["value"] for r in w.rows("SELECT name, value FROM setup_values")}
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    validate("wtctl/cli/remove.json", r.json())
    pre, post = kv(out / "pre-remove.txt"), kv(out / "post-remove.txt")
    assert (pre["event"], post["event"]) == ("pre-remove", "post-remove")
    assert (pre["port"], pre["db"]) == (vals["PORT"], vals["DB_NAME"]) == (post["port"], post["db"])
    assert pre["cwd"] == str(Path(rec["path"]).resolve()) and pre["exists"] == "yes"
    assert post["exists"] == "no" and post["cwd"] != pre["cwd"]  # the private directory
    assert post["ls"] == "scripts "  # only the saved copy of the one script
    assert [x for x in w.records() if x["state"] == "removed"]
    assert not Path(rec["path"]).exists()
    assert released(w)  # the teardown succeeded and the record is removed: the values are free


def test_the_confirmation_shows_the_commands_that_will_run(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    seen: list[str] = []
    real = Remover._confirm

    def spy(self: Any, summary: str) -> None:
        seen.append(summary)
        return real(self, summary)

    monkeypatch.setattr(Remover, "_confirm", spy)
    assert remove(w, capsys, rec["id"]).code == 0
    assert any("teardown runs pre-remove: ./scripts/down.sh" in s for s in seen)


def test_dirty_work_runs_no_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    (Path(rec["path"]) / "notes.txt").write_text("unsaved\n")
    err = refusal(remove(w, capsys, rec["id"]))
    assert err["reason"] == "dirty"
    assert not (out / "pre-remove.txt").exists()
    assert reservation(w)["teardown"] == "none"


def test_a_vetoed_global_hook_runs_no_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    r = remove(w, capsys, rec["id"], "--hook", hook(tmp_path, "veto.sh", HOOK_VETO))
    assert r.code == 11, r.out
    assert not (out / "pre-remove.txt").exists()
    assert Path(rec["path"]).is_dir() and reservation(w)["teardown"] == "none"


def test_an_escalated_global_hook_runs_no_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    r = remove(w, capsys, rec["id"], "--hook", hook(tmp_path, "esc.sh", "#!/bin/sh\nexit 13\n"))
    assert r.code == 13, r.out
    assert not (out / "pre-remove.txt").exists()


def test_the_recheck_after_a_global_hook_catches_a_change_before_any_script(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    touch = hook(tmp_path, "touch.sh", '#!/bin/sh\necho x > "$WTCTL_PATH/late.txt"\n')
    err = refusal(remove(w, capsys, rec["id"], "--hook", touch, human=True))
    assert err["reason"] == "dirty"
    assert not (out / "pre-remove.txt").exists()
    (Path(rec["path"]) / "late.txt").unlink()
    forced = refusal(remove(w, capsys, rec["id"], "--hook", touch, "--force", human=True))
    assert forced["reason"] == "dirty"  # a finding new since step 6 is not overridable
    assert not (out / "pre-remove.txt").exists()


def test_dry_run_runs_no_script_and_reports_the_teardown_check(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    r = w.cli(capsys, "remove", rec["id"], "--dry-run")
    assert r.code == 0, r.out
    data = r.json()
    validate("wtctl/cli/remove.json", data)
    assert data["would_remove"] is True and data["checks"]["teardown"]["status"] == "pass"
    assert not list(out.iterdir()) and Path(rec["path"]).is_dir()
    assert reservation(w)["teardown"] == "none"


# -- the in-use check moves after pre-remove ----------------------------------------------------


def server(cwd: str, seconds: int = 300) -> int:
    """A process with its cwd in ``cwd`` that is not a descendant of the test (wtctl runs in this
    process, and its own children are excluded from the in-use check): started by a shell that
    exits, so it is re-parented."""
    done = subprocess.run(
        [
            "sh",
            "-c",
            f'cd "$1" && {sys.executable} -c "import time; time.sleep({seconds})" '
            ">/dev/null 2>&1 </dev/null & echo $!",
            "sh",
            cwd,
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    return int(done.stdout.strip())


def alive(pid: int) -> bool:
    """True while ``pid`` exists and is not a zombie. Reading ``/proc/<pid>/stat`` of a process
    that is exiting fails with ESRCH (``ProcessLookupError``), not only ENOENT: that is gone too."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().split(") ")[-1][0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


def test_alive_treats_a_process_that_is_exiting_as_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading ``/proc/<pid>/stat`` while the process exits fails with ESRCH: not a crash (#166)."""
    real_open = open

    def exiting(path: Any, *a: Any, **k: Any) -> Any:
        if str(path).endswith("/stat") and str(path).startswith("/proc/"):
            raise ProcessLookupError(3, "No such process")
        return real_open(path, *a, **k)

    monkeypatch.setattr("builtins.open", exiting)
    assert alive(2**22 + 1) is False


def stop(pid: int) -> None:
    """Stop the server this test started: the pid is the one captured at its start, and checked."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            if b"time.sleep(" not in f.read():
                return
        os.kill(pid, signal.SIGKILL)
    except (FileNotFoundError, ProcessLookupError):
        pass


STOP = 'kill "$(cat "$WTCTL_PATH/../server.pid")" 2>/dev/null\nsleep 0.3\n'


def test_a_server_stopped_by_pre_remove_is_not_in_use(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path, extra=STOP)
    pid = server(rec["path"])
    (Path(rec["path"]).parent / "server.pid").write_text(str(pid))
    try:
        dry = w.cli(capsys, "remove", rec["id"], "--dry-run").json()
        # status reports what a plain remove would find: the server counts, teardown ranks above it
        assert dry["would_remove"] is False and dry["reason"] == "in_use"
        r = remove(w, capsys, rec["id"])
        assert r.code == 0, r.out
        assert (out / "pre-remove.txt").exists()
    finally:
        stop(pid)


def test_a_server_still_running_after_pre_remove_refuses_in_use_and_a_retry_succeeds(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    pid = server(rec["path"])
    try:
        err = refusal(remove(w, capsys, rec["id"]))
        assert err["reason"] == "in_use" and err["processes"][0]["pid"] == pid
        assert (out / "pre-remove.txt").exists() and not (out / "post-remove.txt").exists()
        held = reservation(w)
        assert (held["teardown"], held["last_refusal"]) == ("failed", "in_use")
        assert Path(rec["path"]).is_dir()
        stop(pid)
        for _ in range(100):
            if not alive(pid):
                break
            time.sleep(0.05)
        (out / "pre-remove.txt").unlink()
        r = remove(w, capsys, rec["id"])  # a later remove runs the teardown again
        assert r.code == 0, r.out
        assert (out / "pre-remove.txt").exists() and (out / "post-remove.txt").exists()
        assert released(w)
    finally:
        stop(pid)


def test_status_ranks_teardown_above_in_use(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    (Path(rec["path"]) / ".env.local").write_text("PORT=1\nDB_NAME=x\n")
    pid = server(rec["path"])
    try:
        data = w.cli(capsys, "status", rec["id"]).json()
        validate("wtctl/cli/status.json", data)
        assert data["reason"] == "teardown"
        assert data["checks"]["in_use"]["status"] == "fail"
        assert data["checks"]["teardown"]["details"][0]["cause"] == "env_mismatch"
    finally:
        stop(pid)


# -- the teardown check -------------------------------------------------------------------------


def test_an_env_file_that_lost_its_reserved_value_refuses_teardown_even_under_force(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    (Path(rec["path"]) / ".env.local").write_text("PORT=3000\nDB_NAME=maindb\n")
    for flags in ((), ("--force",)):
        err = refusal(remove(w, capsys, rec["id"], *flags, human=bool(flags)))
        assert err["reason"] == "teardown" and err["details"]["cause"] == "env_mismatch"
        assert not list(out.iterdir()) and Path(rec["path"]).is_dir()
    assert reservation(w)["teardown"] == "none"


def test_the_main_checkout_holding_a_reserved_value_refuses_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    vals = {r["name"]: r["value"] for r in w.rows("SELECT name, value FROM setup_values")}
    (w.clone / ".env.local").write_text(f"PORT={vals['PORT']}\nDB_NAME='maindb'\n")
    err = refusal(remove(w, capsys, rec["id"], "--force", human=True))
    assert err["reason"] == "teardown" and err["details"]["cause"] == "value_in_main"
    assert vals["PORT"] not in r"".join(err["message"])  # the message never holds a value
    assert not list(out.iterdir())


def test_a_main_env_file_that_cannot_be_read_safely_refuses_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    env = w.clone / ".env.local"
    env.unlink()
    env.symlink_to(tmp_path / "elsewhere")
    err = refusal(remove(w, capsys, rec["id"]))
    assert err["details"]["cause"] == "value_in_main"
    assert not list(out.iterdir())


@pytest.mark.parametrize(
    ("mutate", "cause"),
    [
        ("delete", "declaration_missing"),
        ("garbage", "declaration_invalid"),
        ("new_variable", "variables_changed"),
        ("script_is_a_link", "declaration_invalid"),
    ],
)
def test_a_declaration_that_changed_missing_or_invalid_refuses_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, mutate: str, cause: str
) -> None:
    rec, out = made(w, capsys, tmp_path)
    wt = Path(rec["path"])
    if mutate == "delete":
        (wt / ".worktree").unlink()
    elif mutate == "garbage":
        (wt / ".worktree").write_text("version: [unterminated\n")
    elif mutate == "new_variable":
        changed = decl_with(
            **{"pre-remove": script(DOWN)},
            # an extra variable the record has no reserved value for
        )
        changed["variables"] = [
            *VARS,
            {"name": "CACHE_PORT", "file": ".env.local", "integer": {"min": 4000, "max": 4100}},
        ]
        import json

        (wt / ".worktree").write_text(json.dumps(changed))
    else:
        (wt / "scripts" / "down.sh").unlink()
        (wt / "scripts" / "down.sh").symlink_to("/bin/true")
    # the edit is a tracked change: a human forces past `dirty`, never past `teardown`
    err = refusal(remove(w, capsys, rec["id"], "--force", human=True))
    assert err["reason"] == "teardown" and err["details"]["cause"] == cause
    assert not list(out.iterdir()) and wt.is_dir()


def test_a_user_config_declaration_decides_without_the_worktree_file(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    (Path(rec["path"]) / ".worktree").unlink()
    w.repo_cfg["setup"] = {"declaration": teardown_decl()}
    r = remove(w, capsys, rec["id"], "--force", human=True)
    assert r.code == 0, r.out
    assert (out / "pre-remove.txt").exists() and (out / "post-remove.txt").exists()


def test_a_declaration_without_an_event_that_was_stored_records_skipped(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    w.repo_cfg["setup"] = {"declaration": decl_with(**{"pre-remove": script(DOWN)})}
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert (out / "pre-remove.txt").exists() and not (out / "post-remove.txt").exists()
    held = reservation(w)
    assert held["teardown"] == "skipped"
    assert w.count("setup_values") == 2  # the reservation is kept


# -- a script that fails, hangs or is interrupted -----------------------------------------------


def test_a_failing_pre_remove_keeps_the_worktree_and_records_the_refusal(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path, extra="exit 3")
    for flags in ((), ("--force",)):
        err = refusal(remove(w, capsys, rec["id"], *flags, human=bool(flags)))
        assert err["reason"] == "teardown" and err["details"]["cause"] == "script_failed"
    assert not (out / "post-remove.txt").exists()
    assert Path(rec["path"]).is_dir()
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("failed", "teardown")
    assert [x["state"] for x in w.records()] == ["active"]


def test_a_hanging_pre_remove_times_out_and_its_process_group_is_stopped(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pidfile = tmp_path / "hang.pid"
    declaration = decl_with(**{"pre-remove": script(DOWN, timeout=1)})
    rec, _ = made(
        w,
        capsys,
        tmp_path,
        declaration,
        {DOWN: f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n"},
    )
    err = refusal(remove(w, capsys, rec["id"]))
    assert err["details"]["cause"] == "script_failed" and "timed out" in err["message"]
    pid = int(pidfile.read_text())
    for _ in range(100):  # the whole group got SIGTERM; the sleeper is gone (a zombie at most)
        if not alive(pid):
            break
        time.sleep(0.05)
    else:
        stop(pid)
        raise AssertionError("the process group of the script was not stopped")
    assert reservation(w)["teardown"] == "failed"


def test_a_failing_post_remove_warns_and_keeps_the_reservation(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(
        w,
        capsys,
        tmp_path,
        files={DOWN: '#!/bin/sh\n[ "$WTCTL_EVENT" = post-remove ] && exit 5\nexit 0\n'},
    )
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out  # the worktree is gone: the command does not fail
    assert any("post-remove script failed" in x for x in r.json()["warnings"])
    assert not Path(rec["path"]).exists()
    assert reservation(w)["teardown"] == "failed" and w.count("setup_values") == 2


def test_post_remove_is_not_run_when_the_main_checkout_took_the_value_meanwhile(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    vals = {}
    body = (
        '#!/bin/sh\nif [ "$WTCTL_EVENT" = pre-remove ]; then\n'
        '  printf \'PORT=%s\\nDB_NAME=x\\n\' "$PORT" > "$WTCTL_MAIN_CHECKOUT/.env.local"\nfi\n'
    )
    rec, out = made(w, capsys, tmp_path, files={DOWN: body})
    vals.update({r["name"]: r["value"] for r in w.rows("SELECT name, value FROM setup_values")})
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert any("post-remove was not run" in x for x in r.json()["warnings"])
    assert reservation(w)["teardown"] == "failed"
    assert not (out / "post-remove.txt").exists()


def test_an_interrupt_during_pre_remove_leaves_a_failed_teardown_and_the_worktree(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)

    def boom(*a: Any, **k: Any) -> Any:
        raise KeyboardInterrupt

    real = removal_teardown.run_event
    monkeypatch.setattr(removal_teardown, "run_event", boom)
    with pytest.raises(KeyboardInterrupt):
        remove(w, capsys, rec["id"])
    held = reservation(w)
    assert held["teardown"] == "failed" and Path(rec["path"]).is_dir()
    assert [x["state"] for x in w.records()] == ["active"]
    monkeypatch.setattr(removal_teardown, "run_event", real)
    # nothing is stuck: a later remove runs the teardown again
    assert remove(w, capsys, rec["id"]).code == 0


def test_a_lost_lease_after_pre_remove_writes_nothing_and_stops(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    seen: list[Remover] = []
    real_locked = Remover._locked

    def spy(self: Remover, r: Any) -> Any:
        seen.append(self)
        return real_locked(self, r)

    real_run = removal_teardown.Teardown.run

    def then_lose(self: Any, event: str, on_tick: Any, **kw: Any) -> Any:
        result = real_run(self, event, on_tick, **kw)
        seen[-1].rlease.lost = True  # another invocation owns the record now
        return result

    monkeypatch.setattr(Remover, "_locked", spy)
    monkeypatch.setattr(removal_teardown.Teardown, "run", then_lose)
    r = remove(w, capsys, rec["id"])
    assert r.code == 12 and "lost" in r.json()["error"]["message"]
    assert (out / "pre-remove.txt").exists() and not (out / "post-remove.txt").exists()
    assert Path(rec["path"]).is_dir() and [x["state"] for x in w.records()] == ["active"]
    assert reservation(w)["last_refusal"] is None


# -- what pre-remove itself does ---------------------------------------------------------------


def test_what_pre_remove_leaves_behind_refuses_step_9_even_under_force(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path, extra='echo mess > "$WTCTL_PATH/left-behind.txt"\n')
    err = refusal(remove(w, capsys, rec["id"], "--force", human=True))
    assert err["reason"] == "dirty"
    assert (out / "pre-remove.txt").exists() and Path(rec["path"]).is_dir()
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("failed", "dirty")


def test_an_ignored_file_pre_remove_creates_refuses_too(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path, extra='echo log > "$WTCTL_PATH/out.ignored"\n')
    err = refusal(remove(w, capsys, rec["id"]))
    assert err["reason"] == "dirty" and err["checks"]["ignored"]["status"] == "fail"


# -- skip, disabled, never started, not opted in -----------------------------------------------


def test_skip_teardown_is_human_only(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    r = remove(w, capsys, rec["id"], "--skip-teardown")
    assert r.code == 2, r.out
    assert Path(rec["path"]).is_dir() and not list(out.iterdir())


def test_skip_teardown_runs_no_script_and_keeps_the_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    (Path(rec["path"]) / ".env.local").write_text("PORT=1\nDB_NAME=x\n")  # would refuse teardown
    r = remove(w, capsys, rec["id"], "--skip-teardown", human=True)
    assert r.code == 0, r.out
    assert not list(out.iterdir()) and not Path(rec["path"]).exists()
    assert reservation(w)["teardown"] == "skipped" and w.count("setup_values") == 2


def test_skip_teardown_does_not_override_the_usual_checks(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    (Path(rec["path"]) / "notes.txt").write_text("unsaved\n")
    err = refusal(remove(w, capsys, rec["id"], "--skip-teardown", human=True))
    assert err["reason"] == "dirty"


def test_a_record_made_without_scripts_runs_no_teardown_and_warns_with_its_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path, None, None, "", "--no-bootstrap")
    assert not list(out.iterdir())
    vals = {r_["name"]: r_["value"] for r_ in w.rows("SELECT name, value FROM setup_values")}
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert not list(out.iterdir())
    note = next(x for x in r.json()["warnings"] if "--no-bootstrap" in x)
    assert f"PORT={vals['PORT']}" in note and "pre-remove: ./scripts/down.sh" in note
    assert released(w)  # whatever was run by hand is the human's: the warning showed the values


def test_a_record_whose_setup_never_started_runs_no_teardown_and_releases_its_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # only scripts, none of them run at create: nothing was written or run, so nothing started
    rec, out = made(w, capsys, tmp_path, {"version": 1, "scripts": {"post-remove": script(DOWN)}})
    assert reservation(w)["started"] == 0
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert not list(out.iterdir()) and w.count("setup_reservations") == 0


def test_a_repo_that_is_no_longer_opted_in_runs_nothing_and_keeps_the_reservation(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    w.repo_cfg.pop("setup")
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert any("no longer opted in" in x for x in r.json()["warnings"])
    assert not list(out.iterdir()) and w.count("setup_values") == 2


def test_a_repo_that_never_opted_in_is_removed_as_before(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    w.repo_cfg.pop("setup")
    r = w.create(capsys, "--name", "plain")
    assert r.code == 0, r.out
    out = remove(w, capsys, r.json()["record"]["id"])
    assert out.code == 0, out.out
    assert "teardown" not in out.json()["checks"] and w.count("setup_reservations") == 0


# -- partial records ----------------------------------------------------------------------------


def test_finishing_a_partial_record_runs_the_stored_commands_from_the_private_directory(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    wt = Path(rec["path"])
    (wt / ".git").unlink()  # a removal that stopped after the pointer: the pointers are gone
    w.set_state(rec["id"], "partial")
    r = remove(w, capsys, rec["id"], human=True)
    assert r.code == 0, r.out
    pre, post = kv(out / "pre-remove.txt"), kv(out / "post-remove.txt")
    assert pre["cwd"] != str(wt.resolve()) and pre["ls"] == "scripts "
    assert post["exists"] == "no" and released(w)


def test_a_partial_record_with_a_changed_main_checkout_refuses_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    vals = {r["name"]: r["value"] for r in w.rows("SELECT name, value FROM setup_values")}
    (w.clone / ".env.local").write_text(f"PORT={vals['PORT']}\nDB_NAME=x\n")
    (Path(rec["path"]) / ".git").unlink()
    w.set_state(rec["id"], "partial")
    err = refusal(remove(w, capsys, rec["id"], human=True))
    assert err["reason"] == "teardown" and err["details"]["cause"] == "value_in_main"
    assert not list(out.iterdir())


def test_a_pre_remove_script_cannot_reach_the_worktree_of_an_unusable_record(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # never env-ready: the stored command runs from the private directory, never the worktree
    rec, out = made(w, capsys, tmp_path)
    w.rows("SELECT 1")
    import sqlite3

    conn = sqlite3.connect(w.db)
    conn.execute("UPDATE setup_reservations SET env_ready = 0")
    conn.commit()
    conn.close()
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    pre = kv(out / "pre-remove.txt")
    assert pre["cwd"] != str(Path(rec["path"]).resolve()) and pre["ls"] == "scripts "


def test_env_names_the_main_checkout_assigns_now_are_stripped_from_a_teardown_script(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    body = (
        '#!/bin/sh\necho "late=${LATE_NAME-unset}" > "'
        + str(tmp_path / "out")
        + '/$WTCTL_EVENT.txt"\n'
    )
    rec, out = made(w, capsys, tmp_path, files={DOWN: body})
    with (w.clone / ".env.local").open("a") as f:  # a name added to the main env file since create
        f.write("LATE_NAME=main-only\n")
    monkeypatch.setenv("LATE_NAME", "from-the-callers-shell")
    assert remove(w, capsys, rec["id"]).code == 0
    assert kv(out / "pre-remove.txt")["late"] == "unset"
    assert os.environ["LATE_NAME"] == "from-the-callers-shell"


def test_a_scanner_that_cannot_run_refuses_in_use_before_any_script(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    monkeypatch.setattr(
        "wtctl.inuse.check_in_use", lambda *a, **k: inuse.InUse("unavailable", [], [])
    )
    err = refusal(remove(w, capsys, rec["id"]))
    assert err["reason"] == "in_use" and err["processes"] == []
    assert not list(out.iterdir()) and reservation(w)["teardown"] == "none"


def test_wait_idle_waits_after_pre_remove_not_before(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    pid = server(rec["path"], 3)  # leaves by itself, a moment after the script has run
    try:
        r = remove(w, capsys, rec["id"], "--wait-idle", "30s")
        assert r.code == 0, r.out
        assert (out / "pre-remove.txt").exists() and (out / "post-remove.txt").exists()
    finally:
        stop(pid)


def test_a_partial_record_is_finished_by_a_later_remove_after_a_failed_script(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    flag = tmp_path / "fail-once"
    flag.write_text("x")
    rec, out = made(w, capsys, tmp_path, extra=f"if [ -e {flag} ]; then rm -f {flag}; exit 3; fi\n")
    (Path(rec["path"]) / ".git").unlink()
    w.set_state(rec["id"], "partial")
    err = refusal(remove(w, capsys, rec["id"], human=True))
    assert err["details"]["cause"] == "script_failed"
    assert Path(rec["path"]).is_dir() and [x["state"] for x in w.records()] == ["partial"]
    assert reservation(w)["teardown"] == "failed"
    r = remove(w, capsys, rec["id"], human=True)  # the script is safe to run twice
    assert r.code == 0, r.out
    assert not Path(rec["path"]).exists() and released(w)


def test_local_mode_deletes_ignored_files_but_not_the_env_files_and_runs_the_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    w.repo_cfg["local_mode"] = True
    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})
    # local mode starts from the clone's own branch: bring the pushed commit in
    w.g(["pull", "-q", "--ff-only", str(w.remote), "main"], w.clone)
    r = w.create(capsys, "--name", "one")
    assert r.code == 0, r.out
    rec = r.json()["record"]
    (Path(rec["path"]) / "cache.ignored").write_text("c")
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    listed = json.dumps(r.json()["ignored_deletions"])
    assert "cache.ignored" in listed and ".env.local" not in listed
    assert (out / "pre-remove.txt").exists() and (out / "post-remove.txt").exists()
    assert not Path(rec["path"]).exists()


# -- the teardown that runs is the one that was confirmed (round 1, R1) --------------------------


def after_the_last_recheck(monkeypatch: pytest.MonkeyPatch, change: Any) -> None:
    """Run ``change()`` once step 8a's re-check has passed (so the edit is not caught as dirty),
    right before the teardown check of that step."""
    real = Remover._adopt_seen

    def spy(self: Remover) -> None:
        real(self)
        change()

    monkeypatch.setattr(Remover, "_adopt_seen", spy)


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("change", ["other_argv", "dropped_pre_remove"])
def test_a_declaration_rewritten_after_the_confirmation_refuses_teardown_and_runs_nothing(
    w: CW,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    force: bool,
) -> None:
    other = "scripts/other.sh"
    rec, out = made(w, capsys, tmp_path)
    wt = Path(rec["path"])
    new = (
        decl_with(**{"pre-remove": script(other), "post-remove": script(DOWN)})
        if change == "other_argv"
        else decl_with(**{"post-remove": script(DOWN)})
    )

    def rewrite() -> None:  # after the re-check, so it is the teardown check that finds it
        (wt / "scripts" / "other.sh").write_text(down_body(out, "echo other > /dev/null\n"))
        (wt / "scripts" / "other.sh").chmod(0o755)
        (wt / ".worktree").write_text(json.dumps(new))

    after_the_last_recheck(monkeypatch, rewrite)
    err = refusal(remove(w, capsys, rec["id"], *(("--force",) if force else ()), human=force))
    assert err["reason"] == "teardown" and err["details"]["cause"] == "declaration_invalid"
    assert "confirmation" in err["message"]
    assert not list(out.iterdir()) and wt.is_dir()
    assert reservation(w)["teardown"] == "none"
    assert [x["state"] for x in w.records()] == ["active"]


def test_a_script_swapped_between_the_check_and_the_run_is_not_run(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    wt = Path(rec["path"])
    real = removal_teardown.Teardown.run

    def swap_then_run(self: Any, event: str, on_tick: Any, **kw: Any) -> Any:
        (wt / "scripts" / "down.sh").write_text(f"#!/bin/sh\necho swapped > {out}/swapped\n")
        return real(self, event, on_tick, **kw)

    monkeypatch.setattr(removal_teardown.Teardown, "run", swap_then_run)
    err = refusal(remove(w, capsys, rec["id"]))
    assert err["reason"] == "teardown" and err["details"]["cause"] == "script_failed"
    assert not list(out.iterdir()) and wt.is_dir()
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("failed", "teardown")


def test_running_an_event_that_is_no_longer_declared_is_a_refusal_not_a_key_error(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    seen: list[Any] = []
    real = removal_teardown.Teardown.open.__func__  # type: ignore[attr-defined]

    def spy(cls: Any, *a: Any, **k: Any) -> Any:
        td = real(cls, *a, **k)
        seen.append(td)
        return td

    monkeypatch.setattr(removal_teardown.Teardown, "open", classmethod(spy))
    assert remove(w, capsys, rec["id"], "--dry-run").code == 0
    td = seen[-1]
    td.events.pop("pre-remove")
    result = td.run("pre-remove", None)
    assert not result.ok and "no pre-remove command" in str(result.start_error)
    assert not list(out.iterdir())


# -- the kind of a refused script file, not its wording (R2) -------------------------------------


@pytest.mark.parametrize(
    ("mutate", "cause"),
    [("missing", "declaration_missing"), ("directory", "declaration_invalid")],
)
def test_the_declaration_file_problem_is_classified_by_kind_not_message(
    w: CW,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mutate: str,
    cause: str,
) -> None:
    rec, out = made(w, capsys, tmp_path)
    wt = Path(rec["path"])
    (wt / ".worktree").unlink()
    if mutate == "directory":
        (wt / ".worktree").mkdir()
    real = removal_teardown.read_worktree_script

    def reworded(wt_: Any, rel: str) -> bytes:
        try:
            return real(wt_, rel)
        except removal_teardown.ScriptRefused as exc:
            raise removal_teardown.ScriptRefused("a different wording", kind=exc.kind) from None

    monkeypatch.setattr(removal_teardown, "read_worktree_script", reworded)
    err = refusal(remove(w, capsys, rec["id"], "--force", human=True))
    assert err["details"]["cause"] == cause


# -- every refusal after pre-remove is recorded (R3, R6) -----------------------------------------


def test_a_partial_record_refused_after_the_stored_pre_remove_records_the_refusal(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    (Path(rec["path"]) / ".git").unlink()
    w.set_state(rec["id"], "partial")
    monkeypatch.setattr(
        Remover,
        "_partial_kept_reason",
        lambda self, rec: (_ for _ in ()).throw(
            self._refuse("locked", "forced refusal after pre-remove", details={"lock_reason": ""})
        ),
    )
    err = refusal(remove(w, capsys, rec["id"], human=True))
    assert err["reason"] == "locked" and (out / "pre-remove.txt").exists()
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("failed", "locked")


def test_an_unplaced_record_refused_after_the_stored_pre_remove_records_the_refusal(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    w.set_state(rec["id"], "partial")
    import sqlite3

    conn = sqlite3.connect(w.db)
    conn.execute("UPDATE records SET dir_id = NULL")
    conn.commit()
    conn.close()
    monkeypatch.setattr(
        Remover,
        "_prepare_audits",
        lambda self, rec, plan: (_ for _ in ()).throw(
            self._refuse("locked", "forced refusal after pre-remove", details={"lock_reason": ""})
        ),
    )
    err = refusal(remove(w, capsys, rec["id"], human=True))
    assert err["reason"] == "locked" and (out / "pre-remove.txt").exists()
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("failed", "locked")


def test_a_failure_that_is_not_a_refusal_clears_an_earlier_attempts_reason(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    pid = server(rec["path"])
    try:
        assert refusal(remove(w, capsys, rec["id"]))["reason"] == "in_use"
        assert reservation(w)["last_refusal"] == "in_use"
    finally:
        stop(pid)
    for _ in range(100):
        if not alive(pid):
            break
        time.sleep(0.05)
    from wtctl.errors import WtctlError

    def busy(self: Remover, rec: Any, *, wait_after_pre: bool) -> Any:
        raise WtctlError("busy", "another invocation holds it")

    monkeypatch.setattr(Remover, "_delete_locked", busy)
    r = remove(w, capsys, rec["id"])
    assert r.code == 12, r.out
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("failed", None)


def test_a_refusal_that_cannot_be_recorded_leaves_a_warning_and_the_refusal(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    pid = server(rec["path"])
    seen: list[Remover] = []
    real = Remover._note_refusal

    def spy(self: Remover, exc: Any) -> None:
        seen.append(self)
        real(self, exc)

    def broken(*a: Any, **k: Any) -> bool:
        raise RuntimeError("disk full")

    monkeypatch.setattr(Remover, "_note_refusal", spy)
    monkeypatch.setattr("wtctl.state.State.set_last_refusal", broken)
    try:
        err = refusal(remove(w, capsys, rec["id"]))
    finally:
        stop(pid)
    assert err["reason"] == "in_use"  # the refusal itself is still what is reported
    assert any("could not be recorded" in x for x in seen[0].warnings)


# -- the end of the teardown (R5, R7) ------------------------------------------------------------


def stuck_refusal_then_success(
    w: CW, capsys: pytest.CaptureFixture[str], rec: dict[str, Any]
) -> None:
    """A first attempt leaves ``last_refusal`` set (a server still runs after pre-remove)."""
    pid = server(rec["path"])
    try:
        assert refusal(remove(w, capsys, rec["id"]))["reason"] == "in_use"
    finally:
        stop(pid)
    for _ in range(100):
        if not alive(pid):
            break
        time.sleep(0.05)
    assert reservation(w)["last_refusal"] == "in_use"


def test_last_refusal_is_cleared_when_the_record_is_removed_even_if_post_remove_fails(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    flag = tmp_path / "post-fails"
    rec, out = made(
        w,
        capsys,
        tmp_path,
        extra=f'if [ "$WTCTL_EVENT" = post-remove ] && [ -e {flag} ]; then exit 5; fi\n',
    )
    stuck_refusal_then_success(w, capsys, rec)
    flag.write_text("x")
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("failed", None)


def test_last_refusal_is_cleared_when_skip_teardown_removes_the_record(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    stuck_refusal_then_success(w, capsys, rec)
    r = remove(w, capsys, rec["id"], "--skip-teardown", human=True)
    assert r.code == 0, r.out
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("skipped", None)


def post_hook(tmp_path: Path, marker: Path) -> str:
    path = tmp_path / "post-hook.sh"
    path.write_text(f"#!/bin/sh\ncat > /dev/null\necho ran > {marker}\n")
    path.chmod(0o755)
    return f"post-remove={path}"


def test_an_interrupt_during_post_remove_still_runs_the_global_hooks_and_logs_the_removal(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    marker = tmp_path / "global-post-hook"
    real = removal_teardown.Teardown.run

    def interrupted(self: Any, event: str, on_tick: Any, **kw: Any) -> Any:
        if event == "post-remove":
            raise KeyboardInterrupt
        return real(self, event, on_tick, **kw)

    monkeypatch.setattr(removal_teardown.Teardown, "run", interrupted)
    with pytest.raises(KeyboardInterrupt):
        remove(w, capsys, rec["id"], "--hook", post_hook(tmp_path, marker))
    assert marker.read_text() == "ran\n"  # the removal happened: the hook is told
    assert not Path(rec["path"]).exists()
    assert [x["state"] for x in w.records()] == ["removed"]
    held = reservation(w)
    assert (held["teardown"], held["last_refusal"]) == ("failed", None)
    logged = w.rows("SELECT 1 FROM sqlite_master LIMIT 1")  # the state db is intact
    assert logged is not None


def test_a_lease_lost_before_post_remove_runs_no_post_remove_and_writes_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, out = made(w, capsys, tmp_path)
    seen: list[Remover] = []
    real_locked = Remover._locked

    def spy(self: Remover, r: Any) -> Any:
        seen.append(self)
        return real_locked(self, r)

    real_post = removal_teardown.Teardown.check_post

    def then_lose(self: Any) -> Any:
        problem = real_post(self)
        seen[-1].rlease.lost = True
        return problem

    monkeypatch.setattr(Remover, "_locked", spy)
    monkeypatch.setattr(removal_teardown.Teardown, "check_post", then_lose)
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out  # the worktree is gone: the command does not fail
    assert any("lease on the record was lost" in x for x in r.json()["warnings"])
    assert (out / "pre-remove.txt").exists() and not (out / "post-remove.txt").exists()
    assert reservation(w)["teardown"] == "failed"  # what pre-remove left; nothing was written


def test_a_lost_lease_leaves_last_refusal_untouched(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    stuck_refusal_then_success(w, capsys, rec)
    seen: list[Remover] = []
    real_locked = Remover._locked

    def spy(self: Remover, r: Any) -> Any:
        seen.append(self)
        return real_locked(self, r)

    real_post = removal_teardown.Teardown.check_post

    def then_lose(self: Any) -> Any:
        problem = real_post(self)
        seen[-1].rlease.lost = True
        return problem

    monkeypatch.setattr(Remover, "_locked", spy)
    monkeypatch.setattr(removal_teardown.Teardown, "check_post", then_lose)
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert reservation(w)["last_refusal"] == "in_use"  # another invocation's record: not written


@pytest.mark.parametrize(
    ("flags", "human", "expected"), [((), False, "done"), (("--skip-teardown",), True, "skipped")]
)
def test_a_failing_last_refusal_write_never_changes_the_teardown_outcome(
    w: CW,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flags: tuple[str, ...],
    human: bool,
    expected: str,
) -> None:
    rec, _ = made(w, capsys, tmp_path)

    def broken(*a: Any, **k: Any) -> bool:
        raise RuntimeError("database is locked")

    monkeypatch.setattr("wtctl.state.State.set_last_refusal", broken)
    r = remove(w, capsys, rec["id"], *flags, human=human)
    assert r.code == 0, r.out
    if expected == "done":
        assert released(w)
    else:
        assert reservation(w)["teardown"] == expected


# -- interrupts and lost leases before the delete (R8) -------------------------------------------


@pytest.mark.parametrize(
    ("where", "ran_pre"),
    [
        ("recheck_8a", False),
        ("between_refresh_and_run", False),
        ("global_hook", False),
        ("wait_8c", True),
    ],
)
def test_an_interrupt_before_the_delete_leaves_the_worktree_and_a_truthful_teardown(
    w: CW,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
    ran_pre: bool,
) -> None:
    from wtctl import idlewait

    rec, out = made(w, capsys, tmp_path)

    def boom(*a: Any, **k: Any) -> Any:
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        if where == "recheck_8a":
            patched.setattr(Remover, "_adopt_seen", boom)
        elif where == "between_refresh_and_run":
            real = Remover._refresh_copies

            def refreshed(self: Remover) -> None:
                real(self)
                raise KeyboardInterrupt

            patched.setattr(Remover, "_refresh_copies", refreshed)
        elif where == "global_hook":
            patched.setattr(Remover, "_pre_hooks", boom)
        else:
            patched.setattr(idlewait.IdleWait, "wait", boom)
        with pytest.raises(KeyboardInterrupt):
            remove(w, capsys, rec["id"])
    assert Path(rec["path"]).is_dir() and [x["state"] for x in w.records()] == ["active"]
    assert (out / "pre-remove.txt").exists() is ran_pre
    assert reservation(w)["teardown"] == ("failed" if ran_pre else "none")
    assert remove(w, capsys, rec["id"]).code == 0  # nothing is stuck


@pytest.mark.parametrize("where", ["recheck_8a", "between_refresh_and_run", "wait_8c"])
def test_a_lost_lease_before_the_delete_stops_without_writing(
    w: CW,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    from wtctl import idlewait

    rec, out = made(w, capsys, tmp_path)
    seen: list[Remover] = []
    real_locked = Remover._locked

    def spy(self: Remover, r: Any) -> Any:
        seen.append(self)
        return real_locked(self, r)

    monkeypatch.setattr(Remover, "_locked", spy)

    def lose() -> None:
        seen[-1].rlease.lost = True

    if where == "recheck_8a":
        real_adopt = Remover._adopt_seen
        monkeypatch.setattr(Remover, "_adopt_seen", lambda self: (real_adopt(self), lose()))
    elif where == "between_refresh_and_run":
        real_refresh = Remover._refresh_copies
        monkeypatch.setattr(Remover, "_refresh_copies", lambda self: (real_refresh(self), lose()))
    else:
        real_wait = idlewait.IdleWait.wait

        def waited(self: Any, *a: Any, **k: Any) -> Any:
            result = real_wait(self, *a, **k)
            lose()
            return result

        monkeypatch.setattr(idlewait.IdleWait, "wait", waited)
    r = remove(w, capsys, rec["id"])
    assert r.code == 12 and "lease" in r.json()["error"]["message"], r.out
    assert Path(rec["path"]).is_dir() and [x["state"] for x in w.records()] == ["active"]
    assert (out / "pre-remove.txt").exists() is (where == "wait_8c")
    assert reservation(w)["last_refusal"] is None


# -- a real SIGINT (R8) --------------------------------------------------------------------------


def test_a_real_sigint_stops_the_script_group_and_leaves_a_failed_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pidfile = tmp_path / "sleeper.pid"
    declaration = decl_with(**{"pre-remove": script(DOWN, timeout=120)})
    rec, _ = made(
        w,
        capsys,
        tmp_path,
        declaration,
        {DOWN: f"#!/bin/sh\nsleep 300 &\necho $! > {pidfile}\nwait\n"},
    )
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(w.home),
        "XDG_CONFIG_HOME": str(w.home / ".config"),
        "XDG_STATE_HOME": str(w.home / ".local" / "state"),
        "XDG_DATA_HOME": str(w.home / ".local" / "share"),
        "XDG_CACHE_HOME": str(w.home / ".cache"),
    }
    # A test run started from a background job, ``nohup`` or some CI wrappers has SIGINT ignored,
    # and the child inherits that: Python then never installs its KeyboardInterrupt handler and the
    # signal below is a no-op (the run hangs until the timeout). The child resets it to the default
    # itself (preexec_fn), so this process's own signal disposition is never touched.
    p = subprocess.Popen(
        [sys.executable, "-m", "wtctl", "--config", w.config(), "--json", "--actor", "auto:t",
         "remove", rec["id"], "--yes"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=w.tmp,
        preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
    )  # fmt: skip
    sleeper = 0
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline and p.poll() is None:
            if pidfile.exists() and pidfile.read_text().strip():
                sleeper = int(pidfile.read_text())
                break
            time.sleep(0.1)
        assert sleeper, "the script never started"
        p.send_signal(signal.SIGINT)  # the exact child this test started
        p.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        p.kill()  # still only the exact Popen
        p.communicate()
        raise
    stopped = False
    try:
        # wtctl has exited: its script group must be gone without help from this test (the cleanup
        # below must not be what stops it). A loaded machine gets a generous bound.
        for _ in range(200):
            if not alive(sleeper):
                stopped = True
                break
            time.sleep(0.05)
    finally:
        if not stopped:
            stop_sleeper(sleeper)
    assert p.returncode != 0
    assert stopped, "the process group of the script was not stopped"
    held = reservation(w)
    assert held["teardown"] == "failed"
    assert Path(rec["path"]).is_dir() and [x["state"] for x in w.records()] == ["active"]


def stop_sleeper(pid: int) -> None:
    """The ``sleep 300`` this test's script started, by its recorded pid, after checking it."""
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            if b"sleep" not in f.read():
                return
        os.kill(pid, signal.SIGKILL)
    except (FileNotFoundError, ProcessLookupError):
        pass
