"""The hook contract (docs/interface.md, Hook contract): what a caller with no terminal reads from
``create`` and ``remove --yes``. Every call is a child process with stdin from /dev/null, a private
HOME and a repository with no remote (the harness of ``test_local_e2e``).

One test per row of the contract: the stdout shape, the first stderr line, the exit code and, with
``--json``, the ``outcome`` member.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW
from tests.createlib import REPO as CW_REPO
from tests.removelib import RR
from tests.schemacheck import validate
from tests.test_local_e2e import E2E, HOOK, REPO, spawn_sleeper, stop
from tests.test_setup_create_validate import opt_in, push_files
from wtctl import setupenv
from wtctl.errors import REFUSAL_REASONS, WtctlError, remove_outcome
from wtctl.gateway import system_process_identity
from wtctl.output import ERROR_LINE_MAX, error_line

LINE = re.compile(r"^wtctl: ([a-z_]+): ([^\n]*?)(?: \(([a-z_]+)\))?$")


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> E2E:
    return E2E(tmp_path, private_home)


def run(w: E2E, *argv: str, as_json: bool = False, actor: tuple[str, ...] = HOOK) -> Any:
    """The real command, no stdin; ``as_json`` adds ``--json``."""
    w.write_config()
    flags = ["--json"] if as_json else []
    return subprocess.run(
        [sys.executable, "-m", "wtctl", "--config", str(w.cfg), *flags, *actor, *argv],
        env=w.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
    )  # fmt: skip


def first_line(r: Any) -> re.Match[str]:
    line = r.stderr.split("\n", 1)[0]
    assert len(line) <= ERROR_LINE_MAX, line
    assert not re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e]", line), repr(line)
    m = LINE.match(line)
    assert m, repr(r.stderr)
    return m


def refusal(w: E2E, argv: tuple[str, ...], exit_code: int, code: str, reason: str | None,
            outcome: str) -> None:  # fmt: skip
    """The same failing call in human mode and with --json: stdout, stderr line, exit, outcome."""
    h = run(w, *argv)
    assert h.returncode == exit_code, (h.stdout, h.stderr)
    assert h.stdout == ""  # a failure prints nothing on stdout in human mode
    m = first_line(h)
    assert (m.group(1), m.group(3)) == (code, reason)
    j = run(w, *argv, as_json=True)
    assert j.returncode == exit_code and first_line(j).group(0) == m.group(0)
    doc = json.loads(j.stdout)
    validate("wtctl/cli/error.json", doc)
    assert doc["error"]["code"] == code and doc["error"].get("reason") == reason
    assert doc["error"]["outcome"] == outcome


# -- create -----------------------------------------------------------------------------------


def test_create_success_prints_exactly_the_path(w: E2E) -> None:
    r = run(w, "create", "--repo", REPO, "--no-bootstrap", "--name", "one")
    assert r.returncode == 0, r.stderr
    lines = r.stdout.split("\n")
    assert len(lines) == 2 and lines[1] == "" and Path(lines[0]).is_absolute()
    assert Path(lines[0]).is_dir()


def test_create_success_with_warnings_still_prints_only_the_path(w: E2E) -> None:
    (w.clone / "scratch.txt").write_text("uncommitted")  # --from-head warns about it
    r = run(w, "create", "--repo", REPO, "--no-bootstrap", "--from-head", "--name", "warned")
    assert r.returncode == 0, r.stderr
    assert re.fullmatch(r"/[^\n]+\n", r.stdout), r.stdout
    assert "uncommitted" in r.stderr  # the warning is on stderr, not stdout


def test_create_failure_has_empty_stdout_and_the_error_line_first(w: E2E) -> None:
    ok = run(w, "create", "--repo", REPO, "--no-bootstrap", "--name", "dup")
    assert ok.returncode == 0, ok.stderr
    r = run(w, "create", "--repo", REPO, "--no-bootstrap", "--name", "dup")
    assert r.returncode == 20 and r.stdout == "", (r.stdout, r.stderr)
    m = first_line(r)
    assert m.group(1) == "refused" and m.group(3) in REFUSAL_REASONS


def test_create_unknown_repo_is_one_line_and_empty_stdout(w: E2E) -> None:
    r = run(w, "create", "--repo", "local/nope", "--no-bootstrap")
    assert r.returncode == 10 and r.stdout == ""
    assert first_line(r).group(1) == "not_found"


def test_create_usage_error_puts_the_error_line_before_the_usage_block(w: E2E) -> None:
    r = run(w, "show")  # a missing argument: argparse adds its usage block
    assert r.returncode == 2 and r.stdout == ""
    assert first_line(r).group(1) == "usage"
    assert "usage:" in r.stderr.split("\n", 1)[1]


def test_create_hostile_name_cannot_add_lines_or_controls_to_the_error_line(w: E2E) -> None:
    r = run(w, "create", "--repo", REPO, "--no-bootstrap", "--name", "a\nb\x1b[2Jc" + "x" * 500)
    assert r.returncode == 2 and r.stdout == ""
    m = first_line(r)
    line = r.stderr.split("\n", 1)[0]
    assert m.group(1) == "usage"
    assert "a\\nb\\x1b[2Jc" in line  # escaped as text (the message quotes the name), not dropped
    assert len(line) == ERROR_LINE_MAX and line.endswith("...")  # the long name is cut exactly


def test_create_bootstrap_failure_prints_the_kept_worktree_path_and_exits_12(w: E2E) -> None:
    w.repo_cfg["bootstrap"] = {"steps": [{"argv": [sys.executable, "-c", "raise SystemExit(3)"]}]}
    r = run(w, "create", "--repo", REPO, "--name", "bf")
    assert r.returncode == 12, (r.stdout, r.stderr)
    assert re.fullmatch(r"/[^\n]+\n", r.stdout) and Path(r.stdout.strip()).is_dir()
    assert first_line(r).group(1) == "bootstrap_failed"


def test_create_env_file_failure_keeps_the_worktree_and_prints_its_path(
    tmp_path: Path,
    private_home: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,  # noqa: ANN001
) -> None:
    """In process (an env-file write cannot be made to fail from outside, short of a full disk):
    the write fails after ``worktree add``, so the worktree is kept, exit 12, its path on stdout
    in human mode and the error object (not the path) with ``--json``."""
    cw = CW(tmp_path, private_home).build()
    (cw.clone / ".env.local").write_text("DB_NAME='maindb'\n")
    with (cw.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.local\n")
    push_files(cw, {".gitignore": ".env.local\n"})
    opt_in(cw, declaration={
        "version": 1,
        "variables": [{"name": "DB_NAME", "file": ".env.local", "identifier": {}}],
    })  # fmt: skip

    def boom(*a: Any, **k: Any) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(setupenv, "_create_dest", boom)
    h = cw.cli(capsys, "create", "--repo", CW_REPO, "--name", "envf", json_out=False)
    assert h.code == 12, (h.out, h.err)
    assert re.fullmatch(r"/[^\n]+\n", h.out) and Path(h.out.strip()).is_dir()
    line = h.err.split("\n", 1)[0]
    assert line.startswith("wtctl: create_failed: ") and "env files could not be written" in line
    j = cw.cli(capsys, "create", "--repo", CW_REPO, "--name", "envf2")
    assert j.code == 12
    doc = j.json()  # with --json stdout is the object, not the path
    validate("wtctl/cli/error.json", doc)
    assert doc["error"]["details"]["stage"] == "env-files"


def test_create_post_create_script_failure_keeps_the_worktree_and_prints_its_path(w: E2E) -> None:
    w.repo_cfg["setup"] = {"declaration": {
        "version": 1, "scripts": {"post-create": {"run": ["/bin/false"]}},
    }}  # fmt: skip
    r = run(w, "create", "--repo", REPO, "--name", "pcf")
    assert r.returncode == 12, (r.stdout, r.stderr)
    assert first_line(r).group(1) == "create_failed"
    assert re.fullmatch(r"/[^\n]+\n", r.stdout) and Path(r.stdout.strip()).is_dir()
    j = run(w, "create", "--repo", REPO, "--name", "pcf2", as_json=True)
    assert j.returncode == 12
    doc = json.loads(j.stdout)
    validate("wtctl/cli/error.json", doc)
    assert doc["error"]["details"]["stage"] == "post-create"


# -- remove --yes: one test per outcome class and row -----------------------------------------


def made(w: E2E, name: str) -> dict[str, Any]:
    return w.made("--name", name, "--holder", "h")


def test_removed(w: E2E) -> None:
    rec = made(w, "gone")
    r = run(w, "remove", rec["id"], "--holder", "h", "--yes", as_json=True)
    assert r.returncode == 0, r.stderr
    doc = json.loads(r.stdout)
    validate("wtctl/cli/remove.json", doc)
    assert doc["outcome"] == "removed" and not Path(rec["path"]).exists()
    rec2 = made(w, "gone2")
    h = run(w, "remove", rec2["id"], "--holder", "h", "--yes")  # human mode
    assert h.returncode == 0 and not Path(rec2["path"]).exists()


def test_quiet_does_not_move_the_error_line(w: E2E) -> None:
    rec = made(w, "q")
    w.commit("work", Path(rec["path"]))
    r = run(w, "--quiet", "remove", rec["id"], "--holder", "h", "--yes")
    assert r.returncode == 20 and r.stdout == ""
    assert first_line(r).group(3) == "unmerged"


def test_dry_run_object_has_no_outcome(w: E2E) -> None:
    rec = made(w, "dry")
    r = run(w, "remove", rec["id"], "--holder", "h", "--dry-run", as_json=True)
    doc = json.loads(r.stdout)
    validate("wtctl/cli/remove.json", doc)
    assert r.returncode == 0 and "outcome" not in doc


def test_refused_unmerged(w: E2E) -> None:
    rec = made(w, "um")
    w.commit("work", Path(rec["path"]))
    refusal(w, ("remove", rec["id"], "--holder", "h", "--yes"), 20, "refused", "unmerged",
            "refused_unmerged")  # fmt: skip
    assert Path(rec["path"]).is_dir()


def test_refused_in_use(w: E2E) -> None:
    rec = made(w, "iu")
    wt = Path(rec["path"])
    sleeper = spawn_sleeper(w, wt, "60")
    try:
        refusal(w, ("remove", rec["id"], "--holder", "h", "--yes"), 20, "refused", "in_use",
                "refused_in_use")  # fmt: skip
    finally:
        stop(sleeper)
    assert wt.is_dir()


@pytest.mark.parametrize("reason", ["held", "locked", "dirty"])
def test_refused_in_use_class_other_reasons(w: E2E, reason: str) -> None:
    rec = made(w, reason)
    wt = Path(rec["path"])
    argv: tuple[str, ...] = ("remove", rec["id"], "--holder", "h", "--yes")
    if reason == "held":
        argv = ("remove", rec["id"], "--holder", "other", "--yes")
    elif reason == "locked":
        w.git("worktree", "lock", str(wt))
    else:
        (wt / "untracked.txt").write_text("x")
    refusal(w, argv, 20, "refused", reason, "refused_in_use")
    assert wt.is_dir()


def test_refused_in_use_class_teardown(w: E2E) -> None:
    w.repo_cfg["setup"] = {
        "declaration": {
            "version": 1,
            "scripts": {
                "post-create": {"run": ["/bin/true"]},
                "pre-remove": {"run": ["/bin/false"]},
            },
        }
    }
    rec = w.ok("create", "--repo", REPO, "--name", "td")["record"]
    refusal(w, ("remove", rec["id"], "--yes"), 20, "refused", "teardown", "refused_in_use")


def test_refused_other(w: E2E) -> None:
    rec = made(w, "oth")
    (w.clone / ".git" / "hooks" / "post-checkout").write_text("#!/bin/sh\n")
    refusal(w, ("remove", rec["id"], "--holder", "h", "--yes"), 20, "refused",
            "repo_config_changed", "refused_other")  # fmt: skip


def test_adopted_record_needs_a_human_and_is_an_error_outcome(w: E2E) -> None:
    manual = w.tmp / "manual"
    w.git("worktree", "add", "-q", "-b", "manual", str(manual))
    rec = w.ok("adopt", str(manual))["record"]
    # an auto actor cannot remove an adopted record: needs a human (exit 13, class error)
    refusal(w, ("remove", rec["id"], "--yes"), 13, "confirmation_required", None, "error")


def test_busy(w: E2E) -> None:
    w.top["lease_wait"] = "1s"
    rec = made(w, "busy")
    holder = spawn_sleeper(w, w.tmp, "60")
    try:
        start = system_process_identity().start_time(holder.pid)
        assert start is not None
        db = sqlite3.connect(w.home / ".local" / "state" / "wtctl" / "state.db", timeout=10)
        try:
            with db:
                db.execute(
                    "INSERT INTO leases(name, pid, start_time, expires) VALUES (?, ?, ?, ?)",
                    (f"record:{rec['id']}", holder.pid, start, time.time() + 600),
                )
        finally:
            db.close()
        refusal(w, ("remove", rec["id"], "--yes"), 12, "busy", None, "busy")
    finally:
        stop(holder)


def test_error_not_found_and_no_tty_confirmation(w: E2E) -> None:
    refusal(w, ("remove", "wt-missing0", "--yes"), 10, "not_found", None, "error")
    rec = made(w, "noyes")
    refusal(w, ("remove", rec["id"], "--holder", "h"), 13, "confirmation_required", None, "error")
    assert Path(rec["path"]).is_dir()


def test_force_stays_human_only_and_is_an_error_outcome(w: E2E) -> None:
    rec = made(w, "frc")
    argv = ("remove", rec["id"], "--holder", "h", "--yes", "--force")
    refusal(w, argv, 2, "usage", None, "error")


def test_refused_unpushed_at_the_cli(
    tmp_path: Path,
    private_home: Path,
    inproc,
    capsys,  # noqa: ANN001
) -> None:
    """A repo with a remote: the unpushed commit refuses with exit 20, stdout empty, the line
    ending ``(unpushed)`` first on stderr and, with --json, the class ``refused_unmerged``."""
    rr = RR(tmp_path, private_home)
    rr.start(capsys)
    rr.push_work("a")
    cfg = rr.config()
    for flags in ([], ["--json"]):
        argv = [
            sys.executable, "-m", "wtctl", "--config", cfg, *flags,
            "--actor", "auto:tester", "remove", rr.rid, "--yes",
        ]  # fmt: skip
        r = subprocess.run(
            argv, env=dict(os.environ),
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=120,
        )  # fmt: skip
        assert r.returncode == 20, (r.stdout, r.stderr)
        line = r.stderr.split("\n", 1)[0]
        assert line.startswith("wtctl: refused: ") and line.endswith(" (unpushed)"), line
        if flags:
            doc = json.loads(r.stdout)
            validate("wtctl/cli/error.json", doc)
            assert doc["error"]["outcome"] == "refused_unmerged"
        else:
            assert r.stdout == ""
    assert rr.intact()


# -- the classification itself -------------------------------------------------------------------


def test_every_refusal_reason_has_exactly_one_class() -> None:
    expected = {
        "unmerged": "refused_unmerged",
        "unpushed": "refused_unmerged",
        "in_use": "refused_in_use",
        "held": "refused_in_use",
        "locked": "refused_in_use",
        "dirty": "refused_in_use",
        "teardown": "refused_in_use",
    }
    for reason in REFUSAL_REASONS:
        assert remove_outcome("refused", reason) == expected.get(reason, "refused_other"), reason
    assert remove_outcome("refused", None) == "refused_other"
    assert remove_outcome("refused", "brand_new") == "refused_other"
    assert remove_outcome("busy") == "busy"
    for code in ("usage", "not_found", "vetoed", "confirmation_required", "ambiguous", "partial",
                 "internal", "create_failed", "fetch_failed"):  # fmt: skip
        assert remove_outcome(code) == "error", code


def test_error_line_is_bounded_escaped_and_keeps_code_and_reason() -> None:
    err = WtctlError("refused", "bad\n\x1b[2J\u202e" + "y" * 1000, reason="dirty")
    line = error_line(err)
    assert len(line) <= ERROR_LINE_MAX and "\n" not in line
    assert line.startswith("wtctl: refused: bad\\x0a\\x1b[2J\\u202e")
    assert line.endswith("... (dirty)")
    plain = error_line(WtctlError("not_found", "no such record"))
    assert plain == "wtctl: not_found: no such record"
