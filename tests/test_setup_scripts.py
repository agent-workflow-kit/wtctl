"""The script runner of worktree setup (issue #130): environment, process group, timeouts,
output caps and masking, logs, materialised and saved copies, and no-follow reads. Runs processes
but needs no repository, so it is fast; every test that starts a background process reaps it by
its recorded pid."""

from __future__ import annotations

import json
import os
import signal
import stat
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests.schemacheck import _registry
from tests.test_step_runner import alive, reap_pid_file, wait_gone
from wtctl import fsafe, gateway, setupscripts
from wtctl.bootstrapper import Worktree
from wtctl.gitsetup import tmp_root
from wtctl.setupscripts import (
    CopyStore,
    ScriptRefused,
    private_script_dir,
    read_worktree_script,
    run_event,
    script_env,
)

RID = "wt-aaaaaaaa"
PY = sys.executable


def valid_result(obj: dict[str, Any]) -> None:
    schema = {"$ref": "wtctl/defs.json#/$defs/setup_result"}
    Draft202012Validator(schema, registry=_registry()).validate(obj)


def cfg(tokens: tuple[str, ...] = ("GH_TOKEN",), mask: tuple[str, ...] = ()) -> NS:
    return NS(
        hosts={f"h{i}": NS(token_env=t) for i, t in enumerate(tokens)} | {"x": NS(token_env=None)},
        mask_env=list(mask),
    )


def settings(pass_env: tuple[str, ...] = (), env: dict[str, str] | None = None) -> NS:
    return NS(bootstrap=NS(steps=[], pass_env=list(pass_env), env=dict(env or {})))


def env_of(caller: dict[str, str], **kw: Any) -> dict[str, str]:
    args: dict[str, Any] = {
        "config": cfg(),
        "settings": settings(),
        "event": "post-create",
        "record_id": RID,
        "repo": "o/r",
        "path": "/w/x",
        "main_checkout": "/m",
        "strip_names": [],
        "values": [],
    }
    args.update(kw)
    return script_env(args.pop("config"), args.pop("settings"), caller, **args)


# -- the environment -----------------------------------------------------------------------


def test_the_environment_drops_tokens_git_variables_and_names_the_main_env_files_assign() -> None:
    env = env_of(
        {
            "GH_TOKEN": "t",
            "GIT_DIR": "/x",
            "GIT_SSH_COMMAND": "evil",
            "DATABASE_URL": "postgres://main",
            "KEEP": "k",
            "PATH": "/usr/bin",
        },
        strip_names=["DATABASE_URL"],
    )
    assert env["KEEP"] == "k"
    for gone in ("GH_TOKEN", "GIT_DIR", "GIT_SSH_COMMAND", "DATABASE_URL"):
        assert gone not in env


def test_pass_env_and_bootstrap_env_keep_a_stripped_name_the_user_listed() -> None:
    env = env_of(
        {"DATABASE_URL": "caller", "GH_TOKEN": "t", "OTHER": "o", "PATH": "/usr/bin"},
        strip_names=["DATABASE_URL", "OTHER"],
        settings=settings(pass_env=("DATABASE_URL", "GH_TOKEN"), env={"OTHER": "cfg"}),
    )
    assert env["DATABASE_URL"] == "caller" and env["GH_TOKEN"] == "t" and env["OTHER"] == "cfg"


def test_pass_env_keeps_a_git_variable_the_user_listed_and_drops_the_others() -> None:
    env = env_of(
        {"GIT_DIR": "/x", "GIT_SSH_COMMAND": "evil", "PATH": "/usr/bin"},
        settings=settings(pass_env=("GIT_SSH_COMMAND",)),
    )
    assert env["GIT_SSH_COMMAND"] == "evil" and "GIT_DIR" not in env


def test_wtctl_variables_win_over_the_caller_and_reserved_values_win_over_everything() -> None:
    env = env_of(
        {"WTCTL_EVENT": "evil", "WTCTL_PATH": "evil", "PORT": "3000", "PATH": "/usr/bin"},
        settings=settings(env={"PORT": "from-config", "WTCTL_ID": "evil"}),
        values=[{"name": "PORT", "file": ".env", "value": "3141"}],
    )
    assert env["PORT"] == "3141"
    assert (env["WTCTL_EVENT"], env["WTCTL_ID"], env["WTCTL_REPO"]) == ("post-create", RID, "o/r")
    assert (env["WTCTL_PATH"], env["WTCTL_MAIN_CHECKOUT"]) == ("/w/x", "/m")


def test_relative_path_entries_are_dropped_and_a_path_is_never_left_empty() -> None:
    assert env_of({"PATH": ".:/usr/bin::bin:./x"})["PATH"] == "/usr/bin"
    safe = env_of({"PATH": ".:bin"})["PATH"]
    assert safe and all(p.startswith("/") for p in safe.split(":"))
    assert all(p.startswith("/") for p in env_of({})["PATH"].split(":"))


def test_an_unknown_event_is_refused() -> None:
    with pytest.raises(ValueError):
        env_of({}, event="pre-everything")


# -- running ---------------------------------------------------------------------------------


def run(code: str, tmp_path: Path, **kw: Any) -> setupscripts.ScriptResult:
    args: dict[str, Any] = {
        "timeout": 20,
        "env": {"PATH": os.environ["PATH"]},
        "cwd": str(tmp_path),
        "record_id": RID,
        "mask": [],
        "term_grace": 0.3,
        "logs_root": tmp_path / "state",
    }
    args.update(kw)
    return run_event(kw.pop("event", "post-create"), [PY, "-c", code], **args)


def test_success_is_exit_zero_with_a_log_of_mode_0600(tmp_path: Path) -> None:
    r = run("print('hello')", tmp_path)
    assert r.ok and r.exit == 0 and r.output_tail == "hello\n"
    assert r.log == str(tmp_path / "state" / "setup-logs" / RID / "post-create.log")
    assert r.log is not None
    assert Path(r.log).read_bytes() == b"hello\n"
    assert stat.S_IMODE(Path(r.log).stat().st_mode) == 0o600
    valid_result(r.as_dict())


def test_the_next_run_of_an_event_overwrites_its_log(tmp_path: Path) -> None:
    run("print('first')", tmp_path)
    r = run("print('second')", tmp_path)
    assert r.log is not None and Path(r.log).read_bytes() == b"second\n"


def test_any_non_zero_exit_is_a_failure_and_13_does_not_escalate(tmp_path: Path) -> None:
    for code in (1, 11, 13, 255):
        r = run(f"import sys; sys.exit({code})", tmp_path)
        assert not r.ok and r.exit == code and not r.timed_out


def test_a_signal_death_has_no_exit_and_is_a_failure(tmp_path: Path) -> None:
    r = run("import os, signal; os.kill(os.getpid(), signal.SIGTERM)", tmp_path)
    assert not r.ok and r.exit is None and r.signal == signal.SIGTERM
    assert "signal" in r.reason()


def test_a_command_that_cannot_start_is_a_failure(tmp_path: Path) -> None:
    r = run_event(
        "pre-create",
        [str(tmp_path / "missing")],
        timeout=5,
        env={"PATH": "/usr/bin"},
        cwd=str(tmp_path),
        record_id=RID,
        mask=[],
        logs_root=tmp_path / "state",
    )
    assert not r.ok and r.exit is None and r.start_error and r.pgid is None
    assert "could not be started" in r.reason()
    valid_result(r.as_dict())


def test_a_hung_script_times_out_and_its_whole_group_dies(tmp_path: Path) -> None:
    pidfile = tmp_path / "child.pid"
    code = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([{PY!r}, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    with reap_pid_file(pidfile):
        r = run(code, tmp_path, timeout=0.6)
        assert r.timed_out and r.exit is None and not r.ok and "timed out" in r.reason()
        child = int(pidfile.read_text())
        assert wait_gone(child)  # the group got the signal, not just the leader
        assert r.pgid is not None and r.pgid != os.getpgrp()
        valid_result(r.as_dict())


def test_a_script_that_ignores_sigterm_is_killed_after_the_grace(tmp_path: Path) -> None:
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    r = run(code, tmp_path, timeout=0.4, term_grace=0.4)
    assert r.timed_out and r.duration_ms < 15000


def test_a_script_that_exits_leaves_its_background_process_alone(tmp_path: Path) -> None:
    pidfile = tmp_path / "bg.pid"
    code = (
        "import subprocess, sys\n"
        f"p = subprocess.Popen([{PY!r}, '-c', 'import time; time.sleep(30)'],\n"
        "    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
    )
    with reap_pid_file(pidfile):
        r = run(code, tmp_path)
        assert r.ok
        assert alive(int(pidfile.read_text()))  # a script that exits leaves them alone


def test_stdin_is_closed(tmp_path: Path) -> None:
    r = run("import sys; print(repr(sys.stdin.read()))", tmp_path)
    assert r.ok and r.output_tail == "''\n"


def test_the_script_starts_in_the_given_directory(tmp_path: Path) -> None:
    where = tmp_path / "here"
    where.mkdir()
    r = run("import os; print(os.getcwd())", tmp_path, cwd=str(where))
    assert r.output_tail.strip() == str(where.resolve())


def test_the_environment_is_exactly_the_given_one(tmp_path: Path) -> None:
    r = run(
        "import os; print(sorted(k for k in os.environ if k in ('HOME', 'SECRET', 'MINE')))",
        tmp_path,
        env={"PATH": os.environ["PATH"], "MINE": "1"},
    )
    assert r.output_tail.strip() == "['MINE']"


def test_the_log_keeps_the_last_64_kib_and_the_tail_the_last_4096_bytes(tmp_path: Path) -> None:
    r = run("import sys; sys.stdout.write('a' * 200000 + 'END')", tmp_path)
    assert r.ok
    log = Path(r.log or "").read_bytes()
    assert len(log) == 64 * 1024 and log.endswith(b"END")
    assert len(r.output_tail.encode()) == 4096 and r.output_tail.endswith("END")


def test_output_flooding_does_not_block_the_script(tmp_path: Path) -> None:
    r = run("import sys; [sys.stdout.write('x' * 65536) for _ in range(160)]", tmp_path)
    assert r.ok  # ~10 MiB read and discarded; the child never blocks on a full pipe


def test_reserved_values_and_tokens_are_masked_in_the_log_and_the_tail(tmp_path: Path) -> None:
    config = cfg(("GH_TOKEN",), mask=("MASKED",))
    caller = {"GH_TOKEN": "tok-12345", "MASKED": "hide-me-67890"}
    env = {"PATH": os.environ["PATH"], "MASKED": "hide-me-67890", "DB": "dbname12345"}
    values = [{"name": "DB", "file": ".env", "value": "dbname12345"}]
    r = run(
        "import os; print(os.environ['MASKED'], os.environ['DB'], 'tok-12345', 'ab')",
        tmp_path,
        env=env,
        mask=setupscripts.mask_list(config, caller, env, values + [{"name": "S", "value": "ab"}]),
    )
    text = r.output_tail + Path(r.log or "").read_text()
    assert "hide-me" not in text and "dbname12345" not in text and "tok-12345" not in text
    assert "***" in r.output_tail
    assert "ab" in r.output_tail  # under 4 characters: not masked


def test_a_secret_that_straddles_the_end_of_the_log_is_not_half_shown(tmp_path: Path) -> None:
    secret = "S3CR3T-VALUE-XYZ"
    r = run(
        f"import sys; sys.stdout.write('z' * (64 * 1024 - 5) + {secret!r} + 'tail')",
        tmp_path,
        mask=[secret],
    )
    text = Path(r.log or "").read_text()
    assert secret not in text and "S3CR3T" not in text.replace("***", "")[-40:]


def test_a_secret_straddling_the_64_kib_cut_is_masked_whole(tmp_path: Path) -> None:
    secret = "S3CR3T-VALUE-XYZ"
    # 8 bytes of the secret fall before the cut of the last 64 KiB: it straddles it
    r = run(
        f"import sys; sys.stdout.write('z' * 1000 + {secret!r} + 'y' * (64 * 1024 - 8))",
        tmp_path,
        mask=[secret],
    )
    log = Path(r.log or "").read_bytes()
    assert len(log) == 64 * 1024 and b"S3CR3T" not in log and b"-XYZ" not in log
    assert b"***" in log[:100]  # the whole secret was masked before the cut was taken


def test_terminal_escapes_and_invalid_utf8_in_output_are_data_not_a_crash(tmp_path: Path) -> None:
    r = run(
        r"import sys; sys.stdout.buffer.write(b'\x1b[2J\x1b]0;pwn\x07\xff\xfe end')",
        tmp_path,
    )
    assert r.ok
    json.dumps(r.as_dict(), ensure_ascii=True)  # the JSON encoder escapes ESC and friends
    assert "\x1b" not in json.dumps(r.as_dict())
    valid_result(r.as_dict())


TRAP = (
    "import signal, sys, time\n"
    "def h(*_):\n"
    "    open({marker!r}, 'w').write('term'); sys.exit(0)\n"
    "signal.signal(signal.SIGTERM, h)\n"
    "print('ready', flush=True)\n"
    "time.sleep(60)\n"
)


def test_a_lost_lease_gives_the_script_sigterm_before_sigkill(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    r = run(TRAP.format(marker=str(marker)), tmp_path, on_tick=lambda: True, term_grace=5)
    assert r.stopped and marker.read_text() == "term"
    assert r.duration_ms < 4000  # it left on SIGTERM, not at the end of the grace


def test_an_interrupt_gives_the_script_sigterm_before_sigkill(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    seen: list[int] = []
    calls = {"n": 0}

    def tick() -> bool:
        calls["n"] += 1
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run(
            TRAP.format(marker=str(marker)),
            tmp_path,
            on_tick=tick,
            on_start=seen.append,
            term_grace=5,
        )
    assert marker.read_text() == "term" and not alive(seen[0])


def test_a_script_that_ignores_sigterm_is_killed_at_the_end_of_the_grace_after_a_stop(
    tmp_path: Path,
) -> None:
    code = "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
    r = run(code, tmp_path, on_tick=lambda: True, term_grace=0.5)
    assert r.stopped and r.duration_ms < 10000


def test_a_second_signal_during_the_grace_still_kills_the_group(tmp_path: Path) -> None:
    ready = tmp_path / "ready"
    code = (
        "import signal, time, pathlib; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({str(ready)!r}).write_text('x'); time.sleep(60)"
    )
    seen: list[int] = []
    done = threading.Event()

    def signaller() -> None:
        # The script now ignores SIGTERM: stop wtctl, then signal it again mid-grace.
        while not ready.exists() and not done.is_set():
            time.sleep(0.05)
        for _ in range(2):
            os.kill(os.getpid(), signal.SIGTERM)
            if done.wait(0.5):
                return

    thread = threading.Thread(target=signaller, daemon=True)
    thread.start()
    t0 = time.monotonic()
    try:
        with pytest.raises(SystemExit):
            run(code, tmp_path, on_start=seen.append, term_grace=30)
    finally:
        done.set()
        thread.join(5)
    assert not alive(seen[0])
    assert time.monotonic() - t0 < 15  # killed by the second signal, not left to the 60 s sleep


def test_a_bootstrap_style_run_step_still_kills_at_once_on_a_stop(tmp_path: Path) -> None:
    marker = tmp_path / "marker"
    res = gateway.run_step(
        [PY, "-c", TRAP.format(marker=str(marker))],
        env={"PATH": os.environ["PATH"]},
        on_tick=lambda: True,
        term_grace=5,
        timeout=30,
    )
    assert not marker.exists() and res.signal == signal.SIGKILL


def test_the_tick_can_stop_a_script_and_that_is_a_failure(tmp_path: Path) -> None:
    r = run("import time; time.sleep(60)", tmp_path, on_tick=lambda: True, timeout=30)
    # on_tick is polled about once a second; the group is killed when it returns True
    assert r.stopped and not r.ok and r.exit is None and "lease" in r.reason()


def test_the_launch_pid_is_reported_and_exactly_that_group_is_signalled(tmp_path: Path) -> None:
    seen: list[int] = []
    r = run("print('x')", tmp_path, on_start=seen.append)
    assert seen and r.pgid == seen[0]
    assert not alive(seen[0])


def test_an_event_or_record_id_that_could_name_another_path_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        setupscripts.log_path(RID, "../x", tmp_path)
    with pytest.raises(Exception):  # noqa: B017 - _check_id raises a WtctlError or ValueError
        setupscripts.log_path("../../etc", "post-create", tmp_path)
    with pytest.raises(ValueError):
        run_event("nope", ["x"], timeout=1, env={}, cwd=str(tmp_path), record_id=RID, mask=[])


def test_an_unwritable_log_is_a_warning_not_a_failure(tmp_path: Path) -> None:
    blocker = tmp_path / "state"
    blocker.write_text("a file where the log directory should be")
    warns: list[str] = []
    r = run("print('x')", tmp_path, warn=warns.append)
    assert r.ok and r.log is None and warns


# -- the private directory --------------------------------------------------------------------


def test_the_private_directory_holds_only_the_script_and_is_removed(tmp_path: Path) -> None:
    with private_script_dir("scripts/run.sh", b"#!/bin/sh\necho ok\n") as d:
        assert Path(d).parent == tmp_root()
        assert sorted(p.relative_to(d).as_posix() for p in Path(d).rglob("*")) == [
            "scripts",
            "scripts/run.sh",
        ]
        assert stat.S_IMODE(Path(d).stat().st_mode) == 0o700
        assert stat.S_IMODE((Path(d) / "scripts/run.sh").stat().st_mode) == 0o700
        r = run_event(
            "pre-create",
            ["./scripts/run.sh"],
            timeout=10,
            env={"PATH": os.environ["PATH"]},
            cwd=d,
            record_id=RID,
            mask=[],
            logs_root=tmp_path / "state",
        )
        assert r.ok and r.output_tail == "ok\n"
    assert not Path(d).exists()


def test_the_private_directory_is_removed_when_the_run_raises(tmp_path: Path) -> None:
    seen: list[str] = []
    with pytest.raises(RuntimeError), private_script_dir("a", b"x") as d:
        seen.append(d)
        raise RuntimeError("boom")
    assert not Path(seen[0]).exists()


@pytest.mark.parametrize("rel", ["../x", "a/../../x", "/abs", "a//b", "", "a/", "./x", "a/./b"])
def test_a_script_path_that_could_escape_the_private_directory_is_refused(rel: str) -> None:
    with pytest.raises(ScriptRefused), private_script_dir(rel, b"x"):
        pass


def test_a_script_over_one_mebibyte_is_refused() -> None:
    with pytest.raises(ScriptRefused), private_script_dir("a", b"x" * (1024 * 1024 + 1)):
        pass


# -- reading a script of a worktree -------------------------------------------------------------


@pytest.fixture
def wt(tmp_path: Path) -> Iterator[Worktree]:
    root = tmp_path / "wt"
    root.mkdir()
    anchor = fsafe.open_anchor(str(root), expected=None)
    yield Worktree(str(root), str(tmp_path / "admin"), anchor)
    anchor.close()


def test_a_regular_script_is_read(wt: Worktree) -> None:
    (Path(wt.path) / "scripts").mkdir()
    (Path(wt.path) / "scripts" / "a.sh").write_bytes(b"#!/bin/sh\n")
    assert read_worktree_script(wt, "scripts/a.sh") == b"#!/bin/sh\n"


def test_a_symlinked_script_is_refused_even_to_a_file_inside_the_worktree(wt: Worktree) -> None:
    (Path(wt.path) / "real.sh").write_text("x")
    (Path(wt.path) / "link.sh").symlink_to("real.sh")
    with pytest.raises(ScriptRefused):
        read_worktree_script(wt, "link.sh")


def test_a_symlinked_directory_on_the_way_is_never_followed(wt: Worktree, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.sh").write_text("evil")
    (Path(wt.path) / "scripts").symlink_to(outside)
    with pytest.raises(ScriptRefused):
        read_worktree_script(wt, "scripts/evil.sh")


@pytest.mark.parametrize("rel", ["../x", "a/../b", "/etc/passwd", "a//b", ""])
def test_an_escaping_script_path_is_refused_before_anything_is_opened(
    wt: Worktree, rel: str
) -> None:
    with pytest.raises(ScriptRefused):
        read_worktree_script(wt, rel)


def test_a_directory_a_missing_file_and_an_oversized_file_are_refused(wt: Worktree) -> None:
    (Path(wt.path) / "d").mkdir()
    (Path(wt.path) / "big.sh").write_bytes(b"x" * (1024 * 1024 + 1))
    for rel in ("d", "missing.sh", "big.sh"):
        with pytest.raises(ScriptRefused):
            read_worktree_script(wt, rel)


def test_a_refused_script_carries_the_kind_of_the_refusal_not_only_a_message(
    wt: Worktree,
) -> None:
    root = Path(wt.path)
    (root / "d").mkdir()
    (root / "big.sh").write_bytes(b"x" * (1024 * 1024 + 1))
    (root / "real.sh").write_text("x")
    (root / "link.sh").symlink_to("real.sh")
    expected = {
        "missing.sh": "missing",
        "link.sh": "symlink",
        "d": "not_regular",
        "big.sh": "oversize",
        "../x": "name",
    }
    for rel, kind in expected.items():
        with pytest.raises(ScriptRefused) as raised:
            read_worktree_script(wt, rel)
        assert raised.value.kind == kind, rel
    # the kind does not depend on the wording of the message
    assert ScriptRefused("anything at all (missing)", kind="symlink").kind == "symlink"
    assert ScriptRefused("no kind given").kind is None


def test_a_fifo_is_not_opened(wt: Worktree) -> None:
    os.mkfifo(Path(wt.path) / "pipe.sh")
    with pytest.raises(ScriptRefused):  # refused by type, so this does not block
        read_worktree_script(wt, "pipe.sh")


# -- the saved copies ----------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> CopyStore:
    return CopyStore(tmp_path / "state")


def test_a_saved_copy_round_trips_and_is_replaced(store: CopyStore) -> None:
    assert store.load(RID, "post-remove", "s/down.sh") is None
    store.save(RID, "post-remove", "s/down.sh", b"one")
    assert store.load(RID, "post-remove", "s/down.sh") == b"one"
    store.save(RID, "post-remove", "s/down.sh", b"two")
    assert store.load(RID, "post-remove", "s/down.sh") == b"two"
    assert store.load(RID, "pre-remove", "s/down.sh") is None  # per event
    path = store.root / RID / "post-remove" / "s" / "down.sh"
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    assert stat.S_IMODE(store.root.stat().st_mode) == 0o700
    assert [p.name for p in (store.root / RID).iterdir()] == ["post-remove"]  # no temp left


def test_a_replacement_that_fails_keeps_the_old_copy(store: CopyStore) -> None:
    store.save(RID, "pre-remove", "d.sh", b"old")
    with pytest.raises(ScriptRefused):
        store.save(RID, "pre-remove", "d.sh", b"x" * (1024 * 1024 + 1))
    with pytest.raises(ScriptRefused):
        store.save(RID, "pre-remove", "../d.sh", b"new")
    assert store.load(RID, "pre-remove", "d.sh") == b"old"


def test_removing_a_record_deletes_its_copies_only(store: CopyStore) -> None:
    store.save(RID, "pre-remove", "d.sh", b"a")
    store.save("wt-bbbbbbbb", "pre-remove", "d.sh", b"b")
    store.remove(RID)
    assert store.load(RID, "pre-remove", "d.sh") is None
    assert store.load("wt-bbbbbbbb", "pre-remove", "d.sh") == b"b"


def test_removing_a_record_also_deletes_an_aside_copy(store: CopyStore) -> None:
    store.save(RID, "pre-remove", "d.sh", b"a")
    base = store.root / RID
    os.rename(base / "pre-remove", base / ".pre-remove.old")
    store.remove(RID)
    assert not base.exists()


def test_a_planted_symlink_in_a_saved_copy_is_not_followed(
    store: CopyStore, tmp_path: Path
) -> None:
    store.save(RID, "post-remove", "d.sh", b"real")
    secret = tmp_path / "secret"
    secret.write_text("secret")
    target = store.root / RID / "post-remove" / "d.sh"
    target.unlink()
    target.symlink_to(secret)
    with pytest.raises(ScriptRefused):
        store.load(RID, "post-remove", "d.sh")
    # and a symlinked event directory
    other = tmp_path / "other"
    other.mkdir()
    (other / "d.sh").write_text("other")
    (store.root / RID / "pre-remove").symlink_to(other)
    with pytest.raises(ScriptRefused):
        store.load(RID, "pre-remove", "d.sh")


@pytest.mark.parametrize("record_id", ["../x", "wt-", "", "x" * 300, "wt-aaaaaaaa/../b"])
def test_a_record_id_that_is_not_an_id_never_names_a_directory(
    store: CopyStore, record_id: str
) -> None:
    with pytest.raises(Exception):  # noqa: B017
        store.save(record_id, "post-remove", "d.sh", b"x")
    with pytest.raises(Exception):  # noqa: B017
        store.remove(record_id)


def test_a_replacement_whose_second_rename_fails_keeps_the_old_copy(
    store: CopyStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save(RID, "pre-remove", "d.sh", b"old")
    real = os.rename
    calls = {"n": 0}

    def flaky(src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 2:  # the fresh copy into place
            raise OSError("boom")
        real(src, dst)

    monkeypatch.setattr(os, "rename", flaky)
    with pytest.raises(OSError):
        store.save(RID, "pre-remove", "d.sh", b"new")
    monkeypatch.setattr(os, "rename", real)
    assert store.load(RID, "pre-remove", "d.sh") == b"old"
    assert sorted(p.name for p in (store.root / RID).iterdir()) == ["pre-remove"]


def test_a_save_that_fails_after_a_crash_left_only_the_aside_copy_restores_it(
    store: CopyStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.save(RID, "pre-remove", "d.sh", b"old")
    base = store.root / RID
    os.rename(base / "pre-remove", base / ".pre-remove.old")  # crash; no load happens first
    real = os.rename

    def flaky(src: Any, dst: Any) -> None:
        if Path(src).name == ".pre-remove.new":  # the fresh copy into place
            raise OSError("boom")
        real(src, dst)

    monkeypatch.setattr(os, "rename", flaky)
    with pytest.raises(OSError):
        store.save(RID, "pre-remove", "d.sh", b"new")
    monkeypatch.setattr(os, "rename", real)
    assert (base / "pre-remove" / "d.sh").read_bytes() == b"old"
    assert sorted(p.name for p in base.iterdir()) == ["pre-remove"]


def test_a_copy_left_aside_by_a_crashed_replacement_is_still_loaded_and_replaced(
    store: CopyStore,
) -> None:
    store.save(RID, "pre-remove", "d.sh", b"old")
    base = store.root / RID
    os.rename(base / "pre-remove", base / ".pre-remove.old")  # died between the two renames
    assert store.load(RID, "pre-remove", "d.sh") == b"old"
    store.save(RID, "pre-remove", "d.sh", b"new")
    assert store.load(RID, "pre-remove", "d.sh") == b"new"
    assert sorted(p.name for p in base.iterdir()) == ["pre-remove"]
