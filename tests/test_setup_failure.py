"""The cleanup after a failed setup (issue #131): the teardown a failed create runs, what it keeps
and releases, the refusal when its values do not match, and the retry rule. The scripts themselves
are covered by ``test_setup_scripts.py`` and ``test_setup_create_scripts.py``; each test here builds
one world (a template cache makes that cheap)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW
from tests.schemacheck import validate
from tests.test_setup_create_scripts import (
    DOWN,
    ENV,
    POST,
    PRE,
    VARS,
    out_dir,
    push_scripts,
    reserved,
    script,
)
from tests.test_setup_create_validate import opt_in
from tests.test_step_runner import wait_gone
from wtctl import setupcreate, setupenv
from wtctl.commands.create import Creator

REPORT = """#!/bin/sh
{{
echo "event=$WTCTL_EVENT"
echo "port=$PORT"
echo "db=$DB_NAME"
echo "cwd=$(pwd -P)"
echo "exists=$([ -e "$WTCTL_PATH" ] && echo yes || echo no)"
echo "ls=$(ls -A | tr '\\n' ' ')"
}} > {out}/$WTCTL_EVENT.txt
{extra}
"""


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


def down_body(out: Path, extra: str = "") -> str:
    return REPORT.format(out=out, extra=extra)


def decl_with(**scripts: Any) -> dict[str, Any]:
    return {"version": 1, "variables": VARS, "scripts": scripts}


def teardown_decl(**more: Any) -> dict[str, Any]:
    both = {"pre-remove": script(DOWN), "post-remove": script(DOWN)}
    return decl_with(**{**both, **more})


def kv(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def details(r: Any) -> dict[str, Any]:
    validate("wtctl/cli/error.json", r.json())
    return r.json()["error"]["details"]


def reservation(w: CW) -> dict[str, Any]:
    rows = w.rows("SELECT * FROM setup_reservations")
    assert len(rows) == 1, [dict(x) for x in rows]
    return dict(rows[0])


# -- the teardown after a failed post-create ---------------------------------------------------


def test_a_failed_post_create_runs_both_teardown_events_with_the_reserved_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"post-create": script(POST)}),
        {POST: "#!/bin/sh\nexit 4\n", DOWN: down_body(out)},
    )
    r = w.create(capsys, "--name", "bad", "--holder", "agent:1")
    assert r.code == 12, r.out
    d = details(r)
    assert (d["cause"], d["stage"]) == ("setup_failed", "post-create")
    assert d["teardown"]["state"] == "done"
    assert [x["event"] for x in d["teardown"]["results"]] == ["pre-remove", "post-remove"]
    vals = reserved(w)
    pre, post = kv(out / "pre-remove.txt"), kv(out / "post-remove.txt")
    assert (pre["port"], pre["db"]) == (vals["PORT"], vals["DB_NAME"]) == (post["port"], post["db"])
    # stored commands run from a private directory that holds only the saved copy of the script
    assert pre["cwd"] != d["record"]["path"] and pre["ls"] == "scripts "
    assert pre["exists"] == "yes"  # the worktree is kept
    held = reservation(w)
    assert (held["setup_state"], held["teardown"], held["started"]) == ("failed", "done", 1)
    assert Path(d["record"]["path"]).is_dir() and d["record"]["state"] == "active"
    # the retry never returns it as reused: it refuses and names the record
    again = w.create(capsys, "--name", "bad", "--holder", "agent:1")
    assert again.code == 20
    err = again.json()["error"]
    assert err["reason"] in ("branch_in_use", "path_exists")
    assert err["holder_id"] == d["record"]["id"]


def test_a_failing_pre_remove_is_reported_without_hiding_the_original_error(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"post-create": script(POST)}),
        {POST: "#!/bin/sh\necho post-create-broke\nexit 4\n", DOWN: down_body(out, "exit 9")},
    )
    r = w.create(capsys, "--name", "bad")
    d = details(r)
    assert d["stage"] == "post-create" and d["script"]["exit"] == 4  # the original error
    assert d["teardown"]["state"] == "failed"
    assert [(x["event"], x["exit"]) for x in d["teardown"]["results"]] == [("pre-remove", 9)]
    assert not (out / "post-remove.txt").exists()  # a failed pre-remove stops the teardown
    assert "the teardown failed" in r.json()["error"]["message"]
    assert "post-create script failed" in r.json()["error"]["message"]
    held = reservation(w)
    assert (held["teardown"], held["setup_state"]) == ("failed", "failed")


def test_a_hung_teardown_script_is_stopped_at_its_timeout_and_its_group_is_signalled(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    pidfile = tmp_path / "td.pid"
    body = f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 30\n"
    push_scripts(
        w,
        decl_with(
            **{
                "post-create": script(POST),
                "pre-remove": script(DOWN, timeout=1),
            }
        ),
        {POST: "#!/bin/sh\nexit 1\n", DOWN: body},
    )
    r = w.create(capsys, "--name", "hung")
    d = details(r)
    assert d["stage"] == "post-create" and d["teardown"]["state"] == "failed"
    res = d["teardown"]["results"][0]
    assert res["event"] == "pre-remove" and res["timed_out"] is True and res["exit"] is None
    assert wait_gone(int(pidfile.read_text()))  # only the recorded group was signalled
    assert reservation(w)["teardown"] == "failed"


def test_a_teardown_that_does_not_start_is_a_failed_teardown_not_a_crash(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_scripts(
        w,
        decl_with(
            **{
                "post-create": script(POST),
                "pre-remove": {"run": ["wtctl-no-such-teardown-command"]},
            }
        ),
        {POST: "#!/bin/sh\nexit 1\n"},
    )
    r = w.create(capsys, "--name", "nostart")
    d = details(r)
    assert d["teardown"]["state"] == "failed" and d["teardown"]["results"][0]["exit"] is None
    assert d["stage"] == "post-create"


# -- refusals: the teardown acts only on reserved values ---------------------------------------


def test_a_main_checkout_that_now_holds_a_reserved_value_refuses_the_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    steal = (
        '#!/bin/sh\nprintf "PORT=%s\\nDB_NAME=maindb\\n" "$PORT"'
        ' > "$WTCTL_MAIN_CHECKOUT/.env.local"\nexit 1\n'
    )
    push_scripts(
        w,
        teardown_decl(**{"post-create": script(POST)}),
        {POST: steal, DOWN: down_body(out)},
    )
    r = w.create(capsys, "--name", "bad")
    d = details(r)
    assert d["stage"] == "post-create"
    assert d["teardown"] == {"state": "failed", "results": []}
    assert "value_in_main" in r.json()["error"]["message"]
    assert not list(out.glob("*.txt"))  # no teardown script ran
    assert reservation(w)["teardown"] == "failed"


def test_an_env_file_edited_after_the_write_refuses_the_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    edit = "#!/bin/sh\nprintf 'PORT=1\\nDB_NAME=x\\n' > .env.local\nexit 1\n"
    push_scripts(
        w,
        teardown_decl(**{"post-create": script(POST)}),
        {POST: edit, DOWN: down_body(out)},
    )
    r = w.create(capsys, "--name", "bad")
    d = details(r)
    assert d["teardown"] == {"state": "failed", "results": []}
    assert "env_mismatch" in r.json()["error"]["message"]
    assert not list(out.glob("*.txt"))
    assert reservation(w)["env_ready"] == 1


def test_altered_reservation_values_refuse_the_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    alter = (
        f'#!/bin/sh\n{sys.executable} -c "import sqlite3,sys;c=sqlite3.connect(sys.argv[1]);'
        "c.execute(\\\"UPDATE setup_values SET value='4999' WHERE name='PORT'\\\");c.commit()\" "
        f"{w.db}\nexit 1\n"
    )
    push_scripts(
        w,
        teardown_decl(**{"post-create": script(POST)}),
        {POST: alter, DOWN: down_body(out)},
    )
    r = w.create(capsys, "--name", "bad")
    d = details(r)
    assert d["teardown"] == {"state": "failed", "results": []}
    assert "env_mismatch" in r.json()["error"]["message"]
    assert not list(out.glob("*.txt"))


# -- the env-file stage keeps the worktree -----------------------------------------------------


def test_a_failed_env_write_keeps_the_worktree_and_tears_down_the_reserved_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})

    def boom(*a: Any, **k: Any) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(setupenv, "_create_dest", boom)
    r = w.create(capsys, "--name", "late")
    d = details(r)
    assert (d["cause"], d["stage"]) == ("setup_failed", "env-files")
    assert d["teardown"]["state"] == "done" and len(d["teardown"]["results"]) == 2
    assert d["record"]["state"] == "active"
    assert Path(d["record"]["path"]).is_dir()
    assert w.rows("SELECT baseline_digest FROM records")[0]["baseline_digest"]
    held = reservation(w)
    assert (held["started"], held["env_ready"], held["setup_state"]) == (1, 0, "failed")
    assert kv(out / "pre-remove.txt")["port"] == reserved(w)["PORT"]
    # a retry refuses with the record id
    again = w.create(capsys, "--name", "late", "--holder", "h")
    assert again.code == 20


# -- unwound creates: release only after a successful teardown ---------------------------------


def test_a_failed_pre_create_tears_down_and_releases_the_reservation(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"pre-create": script(PRE)}),
        {PRE: "#!/bin/sh\nexit 3\n", DOWN: down_body(out)},
    )
    r = w.create(capsys, "--name", "bad")
    d = details(r)
    assert (d["stage"], d["unwound"]) == ("pre-create", True)
    assert d["teardown"]["state"] == "done"
    assert w.count("records") == 0
    assert w.count("setup_reservations") == 0 and w.count("setup_values") == 0
    assert not (Path(w.home) / ".local/state/wtctl/setup-scripts").exists() or not list(
        (Path(w.home) / ".local/state/wtctl/setup-scripts").iterdir()
    )
    assert kv(out / "pre-remove.txt")["exists"] == "no"


def test_a_failed_teardown_after_pre_create_keeps_the_reservation_and_never_reissues_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"pre-create": script(PRE)}),
        {PRE: "#!/bin/sh\nexit 3\n", DOWN: down_body(out, "exit 5")},
    )
    seen: set[str] = set()
    for n in range(3):  # repeated failed creates: each keeps its own values, none is issued twice
        r = w.create(capsys, "--name", f"bad{n}")
        d = details(r)
        assert d["teardown"]["state"] == "failed" and d["unwound"] is True
        assert w.count("records") == 0
        assert w.count("setup_reservations") == n + 1
        seen = {x["value"] for x in w.rows("SELECT value FROM setup_values")}
        assert len(seen) == 2 * (n + 1)
    assert {x["teardown"] for x in w.rows("SELECT teardown FROM setup_reservations")} == {"failed"}


def test_an_interrupt_of_pre_create_runs_no_teardown_and_keeps_the_reservation(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"pre-create": script(PRE)}),
        {PRE: "#!/bin/sh\nexit 0\n", DOWN: down_body(out)},
    )

    def interrupted(self: Any, record: Any, on_tick: Any) -> Any:
        self.state.mark_setup_started(record["id"])
        raise KeyboardInterrupt

    monkeypatch.setattr(setupcreate.CreateScripts, "pre_create", interrupted)
    with pytest.raises(KeyboardInterrupt):
        w.create(capsys, "--name", "stop")
    assert not list(out.glob("*.txt"))
    held = reservation(w)
    assert (held["started"], held["teardown"], held["setup_state"]) == (1, "none", "interrupted")
    assert w.count("records") == 0


def test_an_interrupt_during_bootstrap_keeps_the_record_and_marks_setup_interrupted(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"post-create": script(POST)}),
        {POST: "#!/bin/sh\nexit 0\n", DOWN: down_body(out)},
    )

    def interrupted(*a: Any, **k: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr("wtctl.bootstrapper.run_bootstrap", interrupted)
    with pytest.raises(KeyboardInterrupt):
        w.create(capsys, "--name", "stop")
    assert not list(out.glob("*.txt"))  # an interrupt runs no teardown
    assert reservation(w)["setup_state"] == "interrupted"
    assert [x["state"] for x in w.records()] == ["creating"]
    # the retry refuses and names the record, however the interrupted record ends up
    again = w.create(capsys, "--name", "stop", "--holder", "h")
    assert again.code == 20
    err = again.json()["error"]
    assert err["reason"] in ("path_exists", "branch_in_use")
    assert err["holder_id"] == w.records()[0]["id"]


def test_a_lost_record_lease_runs_no_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"post-create": script(POST)}),
        {POST: "#!/bin/sh\nexit 1\n", DOWN: down_body(out)},
    )
    real = setupcreate.CreateScripts.post_create
    real_tick = Creator._script_tick
    leases: list[Any] = []

    def spy_tick(self: Any, rlease: Any, clone_lease_: Any) -> Any:
        leases.append(rlease)
        return real_tick(self, rlease, clone_lease_)

    def then_lose(self: Any, record: Any, wt: Any, on_tick: Any) -> Any:
        result = real(self, record, wt, on_tick)
        leases[-1].lost = True  # another invocation owns the record now
        return result

    monkeypatch.setattr(Creator, "_script_tick", spy_tick)

    monkeypatch.setattr(setupcreate.CreateScripts, "post_create", then_lose)
    r = w.create(capsys, "--name", "lost")
    # the lease is lost right after post-create ran, so the bootstrap stores nothing and the create
    # fails with create_failed (the worktree was added); the record stays `creating`
    err = r.json()["error"]
    assert (r.code, err["code"]) == (12, "create_failed"), r.out
    assert "lease" in err["message"] and "lost during bootstrap" in err["message"]
    assert not list(out.glob("*.txt"))  # no teardown: another invocation owns the record
    held = reservation(w)
    assert held["teardown"] == "none" and held["started"] == 1
    assert held["setup_state"] == "pending"
    assert [x["state"] for x in w.records()] == ["creating"]


# -- the baseline stage: pre-remove before the unwind, post-remove after -----------------------


def test_a_baseline_failure_runs_pre_remove_before_the_unwind_and_post_remove_after(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})
    monkeypatch.setattr(Creator, "_baseline", _failing_baseline)
    r = w.create(capsys, "--name", "late")
    d = details(r)
    assert (d["cause"], d["stage"], d["unwound"]) == ("baseline_incomplete", "baseline", True)
    assert d["teardown"]["state"] == "done"
    assert kv(out / "pre-remove.txt")["exists"] == "yes"
    assert kv(out / "post-remove.txt")["exists"] == "no"
    assert w.count("records") == 0 and w.count("setup_reservations") == 0


def test_a_failing_pre_remove_keeps_the_worktree_of_a_baseline_failure(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out, "exit 2")})
    monkeypatch.setattr(Creator, "_baseline", _failing_baseline)
    r = w.create(capsys, "--name", "late")
    d = details(r)
    assert d["unwound"] is False and d["teardown"]["state"] == "failed"
    assert Path(d["path"]).is_dir()  # what pre-remove failed to stop may be using it
    assert not (out / "post-remove.txt").exists()
    assert [x["state"] for x in w.records()] == ["partial"]
    assert reservation(w)["teardown"] == "failed"


def _failing_baseline(self: Any, record: Any, plan: Any, rlease: Any) -> None:
    raise self._unwind_added(
        record,
        rlease,
        what="a later step failed",
        details={"cause": "baseline_incomplete", "stage": "baseline"},
        message=lambda text: text,
        step="the baseline step",
    )


def test_a_baseline_unwind_with_scripts_disabled_releases_the_started_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})
    monkeypatch.setattr(Creator, "_baseline", _failing_baseline)
    r = w.create(capsys, "--name", "late", "--no-bootstrap")
    assert details(r)["unwound"] is True
    assert not list(out.glob("*.txt"))  # --no-bootstrap: no script runs, ever
    assert w.count("setup_reservations") == 0


# -- bootstrap steps ---------------------------------------------------------------------------


def test_a_failed_bootstrap_step_fails_the_create_and_tears_down(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from tests.test_bootstrap_cmd import pystep  # noqa: PLC0415

    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})
    w.repo_cfg["bootstrap"] = {"steps": [pystep("raise SystemExit(3)")]}
    r = w.create(capsys, "--name", "step")
    assert r.code != 0
    err = r.json()["error"]
    assert err["code"] == "bootstrap_failed"
    validate("wtctl/cli/error.json", r.json())
    assert err["details"]["stage"] == "bootstrap" and err["details"]["teardown"]["state"] == "done"
    assert [x["state"] for x in w.records()] == ["active"]
    held = reservation(w)
    assert (held["setup_state"], held["teardown"]) == ("failed", "done")


# -- the success path and a repo that is not opted in ------------------------------------------


def test_a_successful_create_is_ok_and_a_retry_with_the_holder_is_reused(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = out_dir(tmp_path)
    count = tmp_path / "runs"
    push_scripts(
        w,
        decl_with(**{"post-create": script(POST)}),
        {POST: f"#!/bin/sh\necho x >> {count}\n"},
    )
    first = w.create(capsys, "--name", "fine", "--holder", "h")
    assert first.code == 0, first.out
    assert reservation(w)["setup_state"] == "ok"
    again = w.create(capsys, "--name", "fine", "--holder", "h")
    assert again.code == 0 and again.json()["reused"] is True
    assert count.read_text() == "x\n"  # a reused record runs nothing
    assert not list(out.glob("*"))


def test_a_repo_that_is_not_opted_in_behaves_as_before(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.test_bootstrap_cmd import pystep  # noqa: PLC0415

    del w.repo_cfg["setup"]
    w.repo_cfg["bootstrap"] = {"steps": [pystep("raise SystemExit(3)")]}
    r = w.create(capsys, "--name", "plain", "--holder", "h")
    err = r.json()["error"]
    assert err["code"] == "bootstrap_failed"
    assert "teardown" not in err["details"] and "stage" not in err["details"]
    assert w.count("setup_reservations") == 0
    # an active record with a failed bootstrap is reused for its holder, as always
    again = w.create(capsys, "--name", "plain", "--holder", "h")
    assert again.code == 0 and again.json()["reused"] is True


# -- the state layer ---------------------------------------------------------------------------


def test_setup_state_is_a_compare_and_set_and_a_release_is_exact(tmp_path: Path) -> None:
    from tests.test_setup_values import insert, make_state, request  # noqa: PLC0415

    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", request([("P", ".env", "3100")]))
    assert st.reservation("wt-aaaaaaaa")["setup_state"] == "pending"  # type: ignore[index]
    assert st.set_setup_state("wt-aaaaaaaa", "failed", only_from=("pending",))
    assert not st.set_setup_state("wt-aaaaaaaa", "ok", only_from=("pending",))  # never back to ok
    assert st.reservation("wt-aaaaaaaa")["setup_state"] == "failed"  # type: ignore[index]
    with pytest.raises(ValueError):
        st.set_setup_state("wt-aaaaaaaa", "bogus")
    with pytest.raises(ValueError):
        st.set_teardown("wt-aaaaaaaa", "bogus")
    assert st.set_teardown("wt-aaaaaaaa", "failed", [{"event": "pre-remove"}])
    got = st.reservation("wt-aaaaaaaa")
    assert (
        got is not None
        and got["teardown"] == "failed"
        and got["results"] == [{"event": "pre-remove"}]
    )
    assert not st.set_setup_state("wt-nonexist", "failed")
    assert st.release_reservation("wt-aaaaaaaa") and not st.release_reservation("wt-aaaaaaaa")
    assert st.reservation("wt-aaaaaaaa") is None and not st.reserved_value("3100")


def test_migration_5_backfills_the_setup_state_of_reservations_made_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3  # noqa: PLC0415

    from tests.statehelpers import FakeProcs, fake_gateway, make_state, rec  # noqa: PLC0415
    from tests.test_setup_values import request  # noqa: PLC0415
    from wtctl import state as state_mod  # noqa: PLC0415
    from wtctl.state import MIGRATIONS, State  # noqa: PLC0415

    monkeypatch.setattr(state_mod, "MIGRATIONS", MIGRATIONS[:4])
    st = make_state(tmp_path)
    rows = {
        "wt-aaaaaaaa": ("active", True, "3101"),
        "wt-bbbbbbbb": ("creating", True, "3102"),
        "wt-cccccccc": ("partial", True, "3103"),
        "wt-dddddddd": ("creating", False, "3104"),
        "wt-eeeeeeee": ("active", False, "3105"),
    }
    for rid, (state, started, port) in rows.items():
        st.reserve_id(rid)
        _r, lease = st.insert_record_leased(
            rec(rid, state=state, path=f"/w/{rid}", name=rid[3:]),
            reserve=request([("PORT", ".env", port)]),  # type: ignore[arg-type]
        )
        lease.release()
        if started:
            st.mark_setup_started(rid)
    st.close()
    monkeypatch.setattr(state_mod, "MIGRATIONS", MIGRATIONS)

    def snapshot() -> dict[str, tuple[str, int]]:
        c = sqlite3.connect(st.path)
        try:
            return {
                r[0]: (r[1], r[2])
                for r in c.execute(
                    "SELECT record_id, setup_state, env_ready FROM setup_reservations"
                )
            }
        finally:
            c.close()

    new = State(st.path, fake_gateway(procs=FakeProcs({1: "s1"})), pid=1)
    new.close()
    want = {
        "wt-aaaaaaaa": ("ok", 1),  # a successful create of the old version
        "wt-bbbbbbbb": ("interrupted", 0),
        "wt-cccccccc": ("interrupted", 0),
        "wt-dddddddd": ("interrupted", 0),  # never started, but a creating record is a cut-off one
        "wt-eeeeeeee": ("pending", 0),  # active and never started: nothing says it was set up
    }
    assert snapshot() == want
    State(st.path, fake_gateway(procs=FakeProcs({1: "s1"})), pid=1).close()  # a reopen: no-op
    assert snapshot() == want


# -- round 1 of the review of #131 ---------------------------------------------------------------


def _lose_lease_at(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Collect the record lease of the create that runs (it is the last one in the list)."""
    leases: list[Any] = []
    real = Creator._check_setup_start

    def spy(self: Any, record: Any, plan: Any, rlease: Any) -> Any:
        leases.append(rlease)
        return real(self, record, plan, rlease)

    monkeypatch.setattr(Creator, "_check_setup_start", spy)
    return leases


def _activation_busy(monkeypatch: pytest.MonkeyPatch, leases: list[Any], lose: bool) -> None:
    from wtctl.errors import WtctlError  # noqa: PLC0415
    from wtctl.state import State  # noqa: PLC0415

    real = State.transition

    def transition(self: Any, record_id: str, expected: Any, new: str, **kw: Any) -> Any:
        if new == "active":
            if lose:
                leases[-1].lost = True
            raise WtctlError("busy", f"record {record_id} changed")
        return real(self, record_id, expected, new, **kw)

    monkeypatch.setattr(State, "transition", transition)


def test_a_lost_activation_compare_and_set_tears_down_and_names_the_stage(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})
    _activation_busy(monkeypatch, _lose_lease_at(monkeypatch), lose=False)
    r = w.create(capsys, "--name", "act")
    assert r.json()["error"]["code"] == "internal", r.out
    d = details(r)
    assert d["stage"] == "activation"
    assert d["teardown"]["state"] == "done"
    assert d["record"]["state"] == "creating"
    assert (out / "pre-remove.txt").exists() and (out / "post-remove.txt").exists()
    held = reservation(w)
    assert (held["setup_state"], held["teardown"]) == ("failed", "done")
    assert [x["state"] for x in w.records()] == ["creating"]


def test_a_lost_lease_at_activation_runs_no_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})
    _activation_busy(monkeypatch, _lose_lease_at(monkeypatch), lose=True)
    r = w.create(capsys, "--name", "act")
    assert r.json()["error"]["code"] == "internal", r.out
    assert details(r)["stage"] == "activation" and "teardown" not in details(r)
    assert not list(out.glob("*.txt"))
    held = reservation(w)
    assert (held["setup_state"], held["teardown"]) == ("pending", "none")
    assert [x["state"] for x in w.records()] == ["creating"]


def _failing_baseline_keeping(leases: list[Any]) -> Any:
    def failing(self: Any, record: Any, plan: Any, rlease: Any) -> None:
        leases.append(rlease)
        raise self._unwind_added(
            record,
            rlease,
            what="a later step failed",
            details={"cause": "baseline_incomplete", "stage": "baseline"},
            message=lambda text: text,
            step="the baseline step",
        )

    return failing


def test_a_lease_lost_between_pre_remove_and_post_remove_keeps_the_reservation(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})
    leases: list[Any] = []
    monkeypatch.setattr(Creator, "_baseline", _failing_baseline_keeping(leases))
    real = setupcreate.CreateScripts.teardown

    def teardown(self: Any, record: Any, **kw: Any) -> Any:
        result = real(self, record, **kw)
        if tuple(kw["events"]) == ("pre-remove",):
            leases[-1].lost = True  # another invocation owns the record now
        return result

    monkeypatch.setattr(setupcreate.CreateScripts, "teardown", teardown)
    r = w.create(capsys, "--name", "late")
    d = details(r)
    assert d["teardown"]["state"] == "failed"
    assert (out / "pre-remove.txt").exists() and not (out / "post-remove.txt").exists()
    assert w.count("setup_reservations") == 1 and w.count("setup_values") == 2
    assert reservation(w)["teardown"] == "failed"
    # the record is left for reconcile: another invocation may own it now
    assert [row["state"] for row in w.records()] == ["creating"]


def test_post_remove_is_refused_when_pre_remove_made_the_main_checkout_hold_a_value(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    steal = (
        'if [ "$WTCTL_EVENT" = pre-remove ]; then\n'
        'printf "PORT=%s\\nDB_NAME=maindb\\n" "$PORT" > "$WTCTL_MAIN_CHECKOUT/.env.local"\nfi'
    )
    push_scripts(w, teardown_decl(), {DOWN: down_body(out, steal)})
    monkeypatch.setattr(Creator, "_baseline", _failing_baseline_keeping([]))
    r = w.create(capsys, "--name", "late")
    d = details(r)
    assert d["teardown"]["state"] == "failed"
    assert "value_in_main" in r.json()["error"]["message"]
    assert (out / "pre-remove.txt").exists() and not (out / "post-remove.txt").exists()
    assert w.count("setup_reservations") == 1
    assert reservation(w)["teardown"] == "failed"


def test_an_interrupt_in_the_teardown_of_a_failed_pre_create_still_unwinds(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"pre-create": script(PRE)}),
        {PRE: "#!/bin/sh\nexit 3\n", DOWN: down_body(out)},
    )
    refs = w.refs()

    def interrupted(*a: Any, **k: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(setupcreate.CreateScripts, "teardown", interrupted)
    with pytest.raises(KeyboardInterrupt):
        w.create(capsys, "--name", "stop")
    assert w.count("records") == 0 and w.refs() == refs
    held = reservation(w)  # an interrupt keeps the reservation
    assert (held["started"], held["setup_state"]) == (1, "interrupted")


def test_an_interrupt_in_the_teardown_of_a_failed_worktree_add_still_unwinds(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl import worktrees  # noqa: PLC0415
    from wtctl.errors import WtctlError  # noqa: PLC0415

    out = out_dir(tmp_path)
    push_scripts(
        w,
        teardown_decl(**{"pre-create": script(PRE)}),
        {PRE: "#!/bin/sh\nexit 0\n", DOWN: down_body(out)},
    )
    refs = w.refs()

    def add_fails(*a: Any, **k: Any) -> Any:
        raise WtctlError("create_failed", "git worktree add failed")

    def interrupted(*a: Any, **k: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(worktrees, "worktree_add", add_fails)
    monkeypatch.setattr(setupcreate.CreateScripts, "teardown", interrupted)
    with pytest.raises(KeyboardInterrupt):
        w.create(capsys, "--name", "stop")
    assert w.count("records") == 0 and w.refs() == refs
    assert reservation(w)["setup_state"] == "interrupted"


def test_a_teardown_crash_keeps_the_results_already_stored(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json  # noqa: PLC0415

    out = out_dir(tmp_path)
    push_scripts(w, teardown_decl(), {DOWN: down_body(out)})
    monkeypatch.setattr(Creator, "_baseline", _failing_baseline_keeping([]))
    real = setupcreate.CreateScripts.teardown

    def teardown(self: Any, record: Any, **kw: Any) -> Any:
        if tuple(kw["events"]) == ("post-remove",):
            raise RuntimeError("wtctl bug")
        return real(self, record, **kw)

    monkeypatch.setattr(setupcreate.CreateScripts, "teardown", teardown)
    r = w.create(capsys, "--name", "late")
    assert details(r)["teardown"]["state"] == "failed"
    held = reservation(w)
    assert held["teardown"] == "failed"
    assert [x["event"] for x in json.loads(held["results"])] == ["pre-remove"]


def test_the_adoption_of_a_crashed_create_sets_the_setup_state_in_the_same_transaction(
    tmp_path: Path,
) -> None:
    from tests.statehelpers import make_state  # noqa: PLC0415
    from tests.test_setup_values import insert, request  # noqa: PLC0415
    from wtctl.errors import WtctlError  # noqa: PLC0415

    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", request([("P", ".env", "3100")]))
    with pytest.raises(WtctlError):  # a lost compare-and-set changes neither
        st.transition("wt-aaaaaaaa", "active", "active", setup_state_if_pending="interrupted")
    assert st.reservation("wt-aaaaaaaa")["setup_state"] == "pending"  # type: ignore[index]
    st.transition("wt-aaaaaaaa", "creating", "active", setup_state_if_pending="interrupted")
    got = st.get_record("wt-aaaaaaaa")
    assert got is not None and got["state"] == "active"
    assert st.reservation("wt-aaaaaaaa")["setup_state"] == "interrupted"  # type: ignore[index]
    st.set_setup_state("wt-aaaaaaaa", "failed")  # only a pending one is moved
    st.transition("wt-aaaaaaaa", "active", "active", setup_state_if_pending="interrupted")
    assert st.reservation("wt-aaaaaaaa")["setup_state"] == "failed"  # type: ignore[index]
