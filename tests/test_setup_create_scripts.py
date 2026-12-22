"""The scripts of ``create`` (issue #130): ``pre-create`` in a private directory before the worktree
exists, ``post-create`` in the worktree after the bootstrap steps, the saved copies, failures, and
nothing running for a repo that is not opted in or a record made with ``--no-bootstrap``. The
runner itself is covered by ``test_setup_scripts.py``; each test here builds one world."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW
from tests.schemacheck import validate
from tests.test_bootstrap_cmd import pystep
from tests.test_setup_create_validate import opt_in
from tests.test_step_runner import wait_gone
from wtctl.commands.create import Creator

ENV = "# main\nPORT=3000\nDB_NAME='maindb'\nMAIN_ONLY_SECRET=hunter2-main\n"
VARS = [
    {"name": "PORT", "file": ".env.local", "integer": {"min": 3100, "max": 3200}},
    {"name": "DB_NAME", "file": ".env.local", "identifier": {}},
]
POST = "scripts/post.sh"
PRE = "scripts/pre.sh"
DOWN = "scripts/down.sh"


def decl(**scripts: Any) -> dict[str, Any]:
    return {"version": 1, "variables": VARS, "scripts": scripts}


def script(path: str, **kw: Any) -> dict[str, Any]:
    return {"run": ["./" + path], **kw}


def push_scripts(w: CW, declaration: dict[str, Any] | str, files: dict[str, str]) -> None:
    """Commit ``.worktree``, a ``.gitignore`` and the executable ``files`` to the remote's main."""
    text = declaration if isinstance(declaration, str) else json.dumps(declaration)
    everything = {".worktree": text, ".gitignore": ".env.local\n*.ignored\n", **files}
    for name, body in everything.items():
        target = w.work / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
        target.chmod(0o755 if name.startswith("scripts/") else 0o644)
    w.g(["add", "-f", "."], w.work)
    w.g(["commit", "-q", "-m", "setup scripts"], w.work)
    w.g(["push", "-q", str(w.remote), "main"], w.work)


@pytest.fixture
def w(tmp_path: Path, private_home: Path, monkeypatch: pytest.MonkeyPatch) -> CW:
    world = CW(tmp_path, private_home).build()
    (world.clone / ".env.local").write_text(ENV)
    with (world.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.local\n")
    world.top["lease_wait"] = "120s"  # the default pre-create timeout (60 s) is at most half of it
    opt_in(world)
    monkeypatch.setenv("MAIN_ONLY_SECRET", "hunter2-from-the-callers-shell")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "caller-git-variable")
    return world


def out_dir(tmp_path: Path) -> Path:
    d = tmp_path / "out"
    d.mkdir(exist_ok=True)
    return d


def state_dir(w: CW) -> Path:
    return w.home / ".local" / "state" / "wtctl"


def kv(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def reserved(w: CW) -> dict[str, str]:
    return {r["name"]: r["value"] for r in w.rows("SELECT name, value FROM setup_values")}


REPORT = r"""#!/bin/sh
{
echo "cwd=$(pwd -P)"
echo "event=$WTCTL_EVENT"
echo "id=$WTCTL_ID"
echo "repo=$WTCTL_REPO"
echo "path=$WTCTL_PATH"
echo "main=$WTCTL_MAIN_CHECKOUT"
echo "port=$PORT"
echo "db=$DB_NAME"
echo "secret=${MAIN_ONLY_SECRET-unset}"
echo "gitvar=${GIT_AUTHOR_NAME-unset}"
echo "exists=$([ -e "$WTCTL_PATH" ] && echo yes || echo no)"
echo "ls=$(ls -A | tr '\n' ' ')"
if read x; then echo "stdin=data"; else echo "stdin=eof"; fi
} > @@OUT@@/@@NAME@@.txt
"""


def report(out: Path, name: str, extra: str = "") -> str:
    return REPORT.replace("@@OUT@@", str(out)).replace("@@NAME@@", name) + extra


# -- post-create -------------------------------------------------------------------------------


def test_post_create_runs_in_the_worktree_with_the_documented_environment(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        decl(**{"post-create": script(POST)}),
        {POST: report(out, "post", "echo built > built.ignored\n")},
    )
    r = w.create(capsys, "--name", "one")
    assert r.code == 0, r.out
    rec = r.json()["record"]
    got = kv(out / "post.txt")
    assert got["cwd"] == str(Path(rec["path"]).resolve())
    assert (got["event"], got["id"], got["repo"]) == ("post-create", rec["id"], rec["repo"])
    assert got["path"] == rec["path"] and got["main"] == str(w.clone)
    vals = reserved(w)
    assert got["port"] == vals["PORT"] != "3000"
    assert got["db"] == vals["DB_NAME"] != "maindb"
    assert got["secret"] == "unset"  # a name the main checkout's env file assigns
    assert got["gitvar"] == "unset"  # GIT_* never reaches a script
    assert got["stdin"] == "eof"
    assert got["exists"] == "yes" and ".env.local" in got["ls"]
    # setup was marked started, the log is private, and what the script made is bootstrap-created
    assert w.rows("SELECT started, scripts FROM setup_reservations")[0]["started"] == 1
    log = state_dir(w) / "setup-logs" / rec["id"] / "post-create.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    paths = w.rows("SELECT path, kind FROM bootstrap_paths WHERE record_id = ?", rec["id"])
    assert ("built.ignored", "ignored_file") in {(p["path"], p["kind"]) for p in paths}


def test_post_create_runs_after_the_bootstrap_steps_and_not_after_a_failed_one(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    body = f"#!/bin/sh\ntest -e step.ignored && echo seen > {out}/after-step.txt\n"
    push_scripts(w, decl(**{"post-create": script(POST)}), {POST: body})
    w.repo_cfg["bootstrap"] = {"steps": [pystep("open('step.ignored', 'w')")]}
    assert w.create(capsys, "--name", "ordered").code == 0
    assert (out / "after-step.txt").read_text() == "seen\n"
    # a failing step skips the script; the error is bootstrap_failed, not setup_failed
    (out / "after-step.txt").unlink()
    w.repo_cfg["bootstrap"] = {"steps": [pystep("raise SystemExit(3)")]}
    r = w.create(capsys, "--name", "stepfails")
    assert r.json()["error"]["code"] == "bootstrap_failed", r.out
    assert not (out / "after-step.txt").exists()


def test_a_failing_post_create_keeps_the_worktree_and_reports_the_script(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_scripts(
        w,
        decl(**{"post-create": script(POST)}),
        {POST: "#!/bin/sh\necho 'boom \x1b[31mred' ; exit 7\n"},
    )
    r = w.create(capsys, "--name", "bad")
    assert r.code == 12, r.out
    err = r.json()["error"]
    validate("wtctl/cli/error.json", r.json())
    assert err["code"] == "create_failed" and err["details"]["cause"] == "setup_failed"
    assert err["details"]["stage"] == "post-create"
    assert err["details"]["script"]["exit"] == 7 and not err["details"]["script"]["timed_out"]
    assert "boom" in err["details"]["script"]["output_tail"]
    assert "\x1b" not in err["message"]  # output is untrusted: only details.script carries it
    rec = err["details"]["record"]
    assert Path(rec["path"]).is_dir() and rec["state"] == "active"
    # no teardown script is declared: that counts as a successful teardown (#131)
    assert err["details"]["teardown"] == {"state": "done", "results": []}
    assert w.count("setup_reservations") == 1  # started: kept with its record
    held = w.rows("SELECT setup_state, teardown FROM setup_reservations")[0]
    assert (held["setup_state"], held["teardown"]) == ("failed", "done")


def test_a_hung_post_create_times_out_and_is_reported(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pidfile = tmp_path / "hung.pid"
    push_scripts(
        w,
        decl(**{"post-create": script(POST, timeout=1)}),
        {POST: f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 30\n"},
    )
    r = w.create(capsys, "--name", "hung")
    err = r.json()["error"]
    assert r.code == 12 and err["details"]["stage"] == "post-create"
    assert (
        err["details"]["script"]["timed_out"] is True and err["details"]["script"]["exit"] is None
    )
    assert "timed out" in err["message"]
    assert wait_gone(int(pidfile.read_text()))  # the group was signalled, by its recorded pid


def test_a_symlinked_post_create_script_is_never_run(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    marker = tmp_path / "ran"
    push_scripts(
        w,
        decl(**{"post-create": script(POST)}),
        {"scripts/real.sh": f"#!/bin/sh\ntouch {marker}\n"},
    )
    (w.work / "scripts" / "post.sh").symlink_to("real.sh")
    w.g(["add", "-f", "."], w.work)
    w.g(["commit", "-q", "-m", "link"], w.work)
    w.g(["push", "-q", str(w.remote), "main"], w.work)
    r = w.create(capsys, "--name", "link")
    assert r.code == 12 and r.json()["error"]["details"]["stage"] == "post-create"
    assert not marker.exists()


def test_a_post_create_script_replaced_by_a_symlink_before_the_run_is_not_run(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bootstrap step swaps the script for a link to a file outside; the check right before the
    run (not the one at create) sees it."""
    marker = tmp_path / "outside-ran"
    outside = tmp_path / "outside.sh"
    outside.write_text(f"#!/bin/sh\ntouch {marker}\n")
    outside.chmod(0o755)
    push_scripts(w, decl(**{"post-create": script(POST)}), {POST: "#!/bin/sh\ntrue\n"})
    w.repo_cfg["bootstrap"] = {
        "steps": [pystep(f"import os; os.unlink({POST!r}); os.symlink({str(outside)!r}, {POST!r})")]
    }
    r = w.create(capsys, "--name", "swap")
    assert r.code == 12 and r.json()["error"]["details"]["stage"] == "post-create"
    assert not marker.exists()


# -- pre-create --------------------------------------------------------------------------------


def test_pre_create_runs_in_a_private_directory_before_the_worktree_exists(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        decl(**{"pre-create": script(PRE)}),
        {PRE: report(out, "pre"), "scripts/other.sh": "#!/bin/sh\necho not-copied\n"},
    )
    r = w.create(capsys, "--name", "pre")
    assert r.code == 0, r.out
    got = kv(out / "pre.txt")
    cwd = Path(got["cwd"])
    assert cwd.parent == (state_dir(w) / "tmp").resolve()  # wtctl-owned, under the state dir
    assert (
        got["ls"].strip() == "scripts"
    )  # only the one script's own path: nothing else of the tree
    assert got["exists"] == "no" and got["event"] == "pre-create"
    assert got["id"] == r.json()["record"]["id"] and got["main"] == str(w.clone)
    assert got["port"] == reserved(w)["PORT"] and got["secret"] == "unset"
    assert got["stdin"] == "eof"
    assert not cwd.exists()  # deleted afterwards
    assert (state_dir(w) / "setup-logs" / got["id"] / "pre-create.log").is_file()


def test_pre_create_runs_nothing_of_the_main_checkout(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """A script file that exists only in the main checkout's working tree (an untracked or edited
    copy) is never run: the blob of the commit is."""
    out = out_dir(tmp_path)
    push_scripts(
        w, decl(**{"pre-create": script(PRE)}), {PRE: f"#!/bin/sh\necho blob > {out}/who\n"}
    )
    w.g(["pull", "-q", "--ff-only", str(w.remote), "main"])
    (w.clone / PRE).write_text(f"#!/bin/sh\necho main-checkout > {out}/who\n")
    r = w.create(capsys, "--name", "blob")
    assert r.code == 0, r.out
    assert (out / "who").read_text() == "blob\n"


def test_a_failing_pre_create_unwinds_and_reports_the_script(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_scripts(w, decl(**{"pre-create": script(PRE)}), {PRE: "#!/bin/sh\necho nope\nexit 3\n"})
    r = w.create(capsys, "--name", "bad")
    assert r.code == 12, r.out
    validate("wtctl/cli/error.json", r.json())
    d = r.json()["error"]["details"]
    assert (d["cause"], d["stage"], d["unwound"]) == ("setup_failed", "pre-create", True)
    assert d["script"]["exit"] == 3 and d["script"]["output_tail"] == "nope\n"
    assert w.count("records") == 0 and w.g(["branch", "--list", "wt/*"]) == ""
    assert w.g(["worktree", "list", "--porcelain"]).count("worktree ") == 1
    assert not any(w.root.rglob("*")) or all(p.is_dir() for p in w.root.rglob("*"))
    assert w.count("setup_reservations") == 0  # no teardown script: released (#131)
    # the private directory is gone
    assert list((state_dir(w) / "tmp").glob("s-*")) == []


def test_a_pre_create_stopped_by_a_lost_record_lease_is_not_unwound(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl import bootstrapper

    def ticker(lease: Any) -> Any:
        def tick() -> bool:
            lease.lost = True
            return True

        return tick

    monkeypatch.setattr(bootstrapper, "lease_ticker", ticker)
    push_scripts(w, decl(**{"pre-create": script(PRE)}), {PRE: "#!/bin/sh\nexec sleep 30\n"})
    r = w.create(capsys, "--name", "lost")
    assert r.code != 0 and r.json()["error"]["code"] == "busy", r.out
    assert "details" not in r.json()["error"] or "unwound" not in r.json()["error"]["details"]
    assert w.count("records") == 1  # the creating record stays: the lease is no longer ours


def test_a_hung_pre_create_times_out_and_leaves_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pidfile = tmp_path / "pre.pid"
    push_scripts(
        w,
        decl(**{"pre-create": script(PRE, timeout=1)}),
        {PRE: f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 30\n"},
    )
    r = w.create(capsys, "--name", "hung")
    d = r.json()["error"]["details"]
    assert r.code == 12 and d["script"]["timed_out"] is True and d["unwound"] is True
    assert wait_gone(int(pidfile.read_text()))
    assert w.count("records") == 0


def test_pre_create_that_is_slower_than_half_the_lease_wait_is_refused_up_front(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    marker = tmp_path / "ran"
    w.top["lease_wait"] = "1s"
    push_scripts(
        w, decl(**{"pre-create": script(PRE, timeout=1)}), {PRE: f"#!/bin/sh\ntouch {marker}\n"}
    )
    r = w.create(capsys, "--name", "slow")
    assert r.code == 12 and r.json()["error"]["details"]["cause"] == "setup_declaration"
    assert not marker.exists()


@pytest.mark.parametrize("run0", ["/bin/echo", "echo"])
def test_a_pre_create_command_that_is_not_a_tree_file_runs_in_an_empty_private_directory(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, run0: str
) -> None:
    out = out_dir(tmp_path)
    py = {"run": [run0, "hi"]}
    push_scripts(w, decl(**{"pre-create": py}), {"scripts/unused.sh": "#!/bin/sh\n"})
    assert w.create(capsys, "--name", "bare").code == 0
    assert not list(out.iterdir())  # nothing to check beyond success and no leftover directory
    assert list((state_dir(w) / "tmp").glob("s-*")) == []


# -- not opted in, --no-bootstrap, saved copies ---------------------------------------------


def test_a_repo_that_is_not_opted_in_runs_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    marker = tmp_path / "ran"
    body = f"#!/bin/sh\ntouch {marker}\n"
    push_scripts(
        w, decl(**{"pre-create": script(PRE), "post-create": script(POST)}), {PRE: body, POST: body}
    )
    w.repo_cfg.pop("setup")
    assert w.create(capsys, "--name", "plain").code == 0
    assert not marker.exists() and w.count("setup_reservations") == 0
    assert not (state_dir(w) / "setup-logs").exists()
    opt_in(w, enabled=False)
    assert w.create(capsys, "--name", "off").code == 0
    assert not marker.exists()


def test_no_bootstrap_runs_no_script_and_saves_no_copy(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    marker = tmp_path / "ran"
    body = f"#!/bin/sh\ntouch {marker}\n"
    push_scripts(
        w,
        decl(
            **{"pre-create": script(PRE), "post-create": script(POST), "post-remove": script(DOWN)}
        ),
        {PRE: body, POST: body, DOWN: body},
    )
    r = w.create(capsys, "--name", "nb", "--no-bootstrap")
    assert r.code == 0, r.out
    assert not marker.exists()
    row = w.rows("SELECT started, scripts FROM setup_reservations")[0]
    assert (row["scripts"], row["started"]) == (0, 1)  # env files were written: started
    assert not (state_dir(w) / "setup-scripts").exists()


def test_the_commits_script_files_are_saved_beside_the_reservation(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_scripts(
        w,
        decl(
            **{
                "pre-remove": script("scripts/stop.sh"),
                "post-remove": script(DOWN),
                "post-create": script(POST),
            }
        ),
        {
            "scripts/stop.sh": "#!/bin/sh\necho stop\n",
            DOWN: "#!/bin/sh\necho down\n",
            POST: "#!/bin/sh\n",
        },
    )
    r = w.create(capsys, "--name", "copies")
    assert r.code == 0, r.out
    base = state_dir(w) / "setup-scripts" / r.json()["record"]["id"]
    assert (base / "post-remove" / DOWN).read_text() == "#!/bin/sh\necho down\n"
    assert (base / "pre-remove" / "scripts/stop.sh").read_text() == "#!/bin/sh\necho stop\n"
    assert stat.S_IMODE((base / "post-remove" / DOWN).stat().st_mode) == 0o700
    assert not (base / "post-create").exists()  # that one is the worktree's own file


def test_an_unstarted_reservation_that_is_released_takes_its_copies_with_it(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # a declaration with no variables writes no env file, so setup never starts
    only_script = {"version": 1, "scripts": {"post-remove": script(DOWN)}}
    push_scripts(w, only_script, {DOWN: "#!/bin/sh\n"})

    def late(self: Any, record: Any, plan: Any, rlease: Any) -> None:
        raise self._unwind_added(
            record,
            rlease,
            what="a later step failed",
            details={"cause": "baseline_incomplete", "stage": "baseline"},
            message=lambda text: text,
            step="the baseline step",
        )

    monkeypatch.setattr(Creator, "_baseline", late)
    r = w.create(capsys, "--name", "early")
    assert r.code == 12 and w.count("records") == 0 and w.count("setup_reservations") == 0
    assert not (state_dir(w) / "setup-scripts").exists() or not any(
        (state_dir(w) / "setup-scripts").iterdir()
    )


# -- global hooks ------------------------------------------------------------------------------


def test_global_hooks_of_a_worktree_record_get_the_path_and_the_repo(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    w.top["hooks"] = {
        "pre-create": [{"cmd": f"echo $WTCTL_PATH $WTCTL_REPO > {out}/pre"}],
        "post-create": [{"cmd": f"echo $WTCTL_PATH $WTCTL_REPO > {out}/post"}],
    }
    r = w.create(capsys, "--name", "hooked")
    assert r.code == 0, r.out
    rec = r.json()["record"]
    assert (out / "pre").read_text().split() == [rec["path"], rec["repo"]]
    assert (out / "post").read_text().split() == [rec["path"], rec["repo"]]


def test_reserved_values_a_script_prints_are_masked_in_its_log(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    """The reserved values are masked in the log: a script that prints them leaves ``***``."""
    push_scripts(
        w,
        decl(**{"post-create": script(POST)}),
        {POST: '#!/bin/sh\necho "db=$DB_NAME port=$PORT"\n'},
    )
    r = w.create(capsys, "--name", "masked")
    assert r.code == 0, r.out
    log = state_dir(w) / "setup-logs" / r.json()["record"]["id"] / "post-create.log"
    text = log.read_text()
    assert reserved(w)["DB_NAME"] not in text and "***" in text


def test_the_private_directory_and_logs_are_owned_by_the_user_with_private_modes(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_scripts(w, decl(**{"post-create": script(POST)}), {POST: "#!/bin/sh\necho hi\n"})
    assert w.create(capsys, "--name", "modes").code == 0
    logs = state_dir(w) / "setup-logs"
    assert stat.S_IMODE(logs.stat().st_mode) == 0o700 and logs.stat().st_uid == os.geteuid()
    for d in logs.iterdir():
        assert stat.S_IMODE(d.stat().st_mode) == 0o700


# -- hostile script paths ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "run0",
    ["./../escape.sh", "scripts/../../escape.sh", "scripts//pre.sh", "scripts/"],
)
def test_a_script_path_that_leaves_the_tree_is_refused_and_nothing_runs(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, run0: str
) -> None:
    marker = tmp_path / "ran"
    (tmp_path / "escape.sh").write_text(f"#!/bin/sh\ntouch {marker}\n")
    push_scripts(
        w,
        decl(**{"pre-create": {"run": [run0]}}),
        {PRE: f"#!/bin/sh\ntouch {marker}\n"},
    )
    r = w.create(capsys, "--name", "esc")
    assert r.code == 12 and r.json()["error"]["details"]["cause"] == "setup_declaration"
    assert not marker.exists() and w.count("records") == 0 and w.count("setup_reservations") == 0


def test_a_pre_create_script_that_is_a_symlink_in_the_commit_never_runs(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    marker = tmp_path / "ran"
    push_scripts(
        w,
        decl(**{"pre-create": script(PRE)}),
        {"scripts/real.sh": f"#!/bin/sh\ntouch {marker}\n"},
    )
    (w.work / PRE).symlink_to("real.sh")
    w.g(["add", "-f", "."], w.work)
    w.g(["commit", "-q", "-m", "link"], w.work)
    w.g(["push", "-q", str(w.remote), "main"], w.work)
    r = w.create(capsys, "--name", "link")
    assert r.code == 12 and r.json()["error"]["details"]["cause"] == "setup_declaration"
    assert not marker.exists() and w.count("records") == 0
