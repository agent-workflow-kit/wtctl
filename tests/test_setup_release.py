"""``release`` and the release of reserved setup values (issue #133): values are freed only when
the data using them is known to be gone (a removal whose teardown succeeded, scripts disabled, setup
never started) or by a human; every other end keeps them and ``reconcile`` reports them."""

from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW
from tests.schemacheck import validate
from tests.test_setup_create_scripts import DOWN, ENV, push_scripts, script, state_dir
from tests.test_setup_create_validate import opt_in
from tests.test_setup_failure import decl_with, teardown_decl
from tests.test_setup_remove import made, refusal, remove, reservation
from wtctl import audit, removal_teardown
from wtctl.gateway import Gateway
from wtctl.remover import Remover
from wtctl.state import State


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    world = CW(tmp_path, private_home).build()
    (world.clone / ".env.local").write_text(ENV)
    with (world.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.local\n")
    world.top["lease_wait"] = "120s"
    opt_in(world)
    return world


def release(w: CW, capsys: pytest.CaptureFixture[str], rid: str, *argv: str, human: bool = True):  # noqa: ANN201
    return w.cli(capsys, "release", rid, *argv, human=human)


def held(w: CW) -> int:
    return w.count("setup_reservations")


def audits(w: CW) -> list[dict[str, Any]]:
    path = state_dir(w) / "audit.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def leftovers(w: CW, rid: str) -> list[Path]:
    base = state_dir(w)
    return [p for p in (base / "setup-scripts" / rid, base / "setup-logs" / rid) if p.exists()]


def tombstone(w: CW, rid: str, state: str) -> None:
    """The record as ``state`` (a tombstone, or live), the way a crash or a hand edit leaves it."""
    w.set_state(rid, state)


def test_an_auto_actor_cannot_release_and_nothing_changes(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    tombstone(w, rec["id"], "gone")
    r = release(w, capsys, rec["id"], human=False)
    assert r.code == 13 and r.json()["error"]["code"] == "confirmation_required"
    assert held(w) == 1 and w.count("setup_values") == 2 and not audits(w)


@pytest.mark.parametrize("state", ["active", "creating", "partial", "missing", "unlinked"])
def test_a_live_record_refuses_release_and_keeps_its_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, state: str
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    tombstone(w, rec["id"], state)
    err = refusal(release(w, capsys, rec["id"]))
    assert err["reason"] == "teardown" and err["details"]["cause"] == "record_live"
    assert state in err["message"] and "in use" in err["message"]
    assert held(w) == 1 and w.count("setup_values") == 2 and not audits(w)


@pytest.mark.parametrize("state", ["gone", "forgotten", "removed"])
def test_a_human_release_frees_the_values_audits_it_and_cleans_copies_and_logs(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, state: str
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    vals = [r["value"] for r in w.rows("SELECT value FROM setup_values")]
    assert leftovers(w, rec["id"])  # saved copies and the create's logs
    tombstone(w, rec["id"], state)
    r = release(w, capsys, rec["id"])
    assert r.code == 0, r.out
    validate("wtctl/cli/release.json", r.json())
    assert r.json() == {"id": rec["id"], "released": ["DB_NAME", "PORT"], "dry_run": False}
    assert held(w) == 0 and w.count("setup_values") == 0 and not leftovers(w, rec["id"])
    (entry,) = audits(w)
    validate("wtctl/audit.json", entry)
    assert entry["action"] == "release_values" and entry["actor"] == "human:tester"
    assert entry["target"]["id"] == rec["id"]
    assert entry["inputs"]["variables"] == ["DB_NAME", "PORT"]
    log = (state_dir(w) / "log.jsonl").read_text()
    assert '"event":"release"' in log
    for text in (json.dumps(entry), log):  # a value is never audited or logged
        assert all(v not in text for v in vals)


def test_a_second_release_changes_nothing_and_exits_10(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    tombstone(w, rec["id"], "gone")
    assert release(w, capsys, rec["id"]).code == 0
    again = release(w, capsys, rec["id"])
    assert again.code == 10 and again.json()["error"]["code"] == "not_found"
    assert len(audits(w)) == 1


def test_release_takes_only_a_full_id_and_a_reservation_that_exists(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    tombstone(w, rec["id"], "gone")
    for bad in (rec["id"][:6], rec["path"], "../x", "", "wt-aaaaaaaa; ls"):
        assert release(w, capsys, bad).code == 2, bad
    assert release(w, capsys, "wt-aaaaaaaa").code == 10
    assert held(w) == 1


def test_a_dry_run_release_changes_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    tombstone(w, rec["id"], "gone")
    r = release(w, capsys, rec["id"], "--dry-run")
    assert (
        r.code == 0 and r.json()["dry_run"] is True and r.json()["released"] == ["DB_NAME", "PORT"]
    )
    assert held(w) == 1 and leftovers(w, rec["id"]) and not audits(w)


def test_a_worktree_deleted_by_hand_keeps_its_values_and_reconcile_reports_the_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    vals = {r["name"]: r["value"] for r in w.rows("SELECT name, value FROM setup_values")}
    shutil.rmtree(rec["path"])
    # `missing` is live: never released, never a held reservation of a dead record
    tombstone(w, rec["id"], "missing")
    r = w.cli(capsys, "reconcile", human=True)
    assert r.code == 0 and not [x for x in r.json()["reports"] if x["kind"] == "reservation_held"]
    assert held(w) == 1
    # the record becomes `gone` (reconcile after the grace period, or a human `forget`): held
    tombstone(w, rec["id"], "gone")
    r = w.cli(capsys, "reconcile")
    validate("wtctl/cli/reconcile.json", r.json())
    (rep,) = [x for x in r.json()["reports"] if x["kind"] == "reservation_held"]
    assert rep["id"] == rec["id"] and rep["teardown"] == "none" and rep["path"] == rec["path"]
    assert {v["name"]: v["value"] for v in rep["values"]} == vals
    assert rep["commands"]["pre-remove"]["run"] == ["./scripts/down.sh"]
    assert held(w) == 1  # reported on every run, released by nobody
    again = w.cli(capsys, "reconcile")
    assert [x["id"] for x in again.json()["reports"] if x["kind"] == "reservation_held"] == [
        rec["id"]
    ]
    assert release(w, capsys, rec["id"]).code == 0 and held(w) == 0
    after = w.cli(capsys, "reconcile")
    assert not [x for x in after.json()["reports"] if x["kind"] == "reservation_held"]


def test_a_forgotten_record_keeps_its_values_until_released(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    assert w.cli(capsys, "forget", rec["id"], human=True).code == 0
    assert held(w) == 1
    reports = w.cli(capsys, "reconcile").json()["reports"]
    assert [x["id"] for x in reports if x["kind"] == "reservation_held"] == [rec["id"]]
    assert release(w, capsys, rec["id"]).code == 0 and held(w) == 0


def test_a_removal_frees_the_values_after_a_finished_teardown_and_only_then(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    rid = rec["id"]
    assert leftovers(w, rid)
    assert remove(w, capsys, rid).code == 0
    assert held(w) == 0 and w.count("setup_values") == 0 and not leftovers(w, rid)
    # the values may be issued again only now: a new create gets a reservation of its own
    again = w.create(capsys, "--name", "two")
    assert again.code == 0, again.out
    assert held(w) == 1


def test_a_skipped_teardown_keeps_the_values_says_so_and_reconcile_reports_it(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, out = made(w, capsys, tmp_path)
    r = remove(w, capsys, rec["id"], "--skip-teardown", human=True)
    assert r.code == 0 and not list(out.iterdir())
    note = next(x for x in r.json()["warnings"] if "teardown skipped" in x)
    assert f"wtctl release {rec['id']}" in note
    vals = [r["value"] for r in w.rows("SELECT value FROM setup_values")]
    assert all(v not in note.replace(rec["id"], "") for v in vals)  # no value in the warning
    assert held(w) == 1
    (rep,) = [
        x for x in w.cli(capsys, "reconcile").json()["reports"] if x["kind"] == "reservation_held"
    ]
    assert rep["id"] == rec["id"] and rep["teardown"] == "skipped"
    assert release(w, capsys, rec["id"]).code == 0 and held(w) == 0


def test_a_crash_between_the_delete_and_the_release_is_finished_by_a_human_release(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    # the record is `removed` and the teardown `done`, but the process died before the release
    tombstone(w, rec["id"], "removed")
    import sqlite3

    conn = sqlite3.connect(w.db)
    conn.execute("UPDATE setup_reservations SET teardown = 'done'")
    conn.commit()
    conn.close()
    assert held(w) == 1  # still reserved: nothing reissues the values meanwhile
    assert release(w, capsys, rec["id"]).code == 0 and held(w) == 0


def test_an_unpurged_tombstone_expiry_does_not_release_a_reservation(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import sqlite3

    rec, _ = made(w, capsys, tmp_path)
    shutil.rmtree(rec["path"])
    conn = sqlite3.connect(w.db)
    conn.execute(
        "UPDATE records SET state='gone', removed_at='2000-01-01T00:00:00.000Z' WHERE id=?",
        (rec["id"],),
    )
    conn.commit()
    conn.close()
    r = w.cli(capsys, "reconcile")
    assert any(c["action"] == "tombstone_delete" for c in r.json()["changes"])
    assert w.count("records") == 0 and held(w) == 1 and w.count("setup_values") == 2
    assert [x["id"] for x in r.json()["reports"] if x["kind"] == "reservation_held"] == [rec["id"]]
    assert leftovers(w, rec["id"])  # copies and logs live as long as the reservation
    # the id has no record any more: a human can still release it
    assert release(w, capsys, rec["id"]).code == 0 and held(w) == 0


def test_two_concurrent_releases_release_once(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    tombstone(w, rec["id"], "gone")
    results: list[str] = []

    def one() -> None:
        st = State(w.db, Gateway())
        try:
            results.append(st.release_unlive(rec["id"])[0])
        finally:
            st.close()

    threads = [threading.Thread(target=one) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["none", "released"]
    assert held(w) == 0 and w.count("setup_values") == 0


def test_the_release_of_a_live_record_is_refused_inside_the_transaction(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    st = State(w.db, Gateway())
    try:
        assert st.release_unlive(rec["id"]) == ("live", None)
        assert st.release_unlive("wt-aaaaaaaa") == ("none", None)
    finally:
        st.close()
    assert held(w) == 1


def test_a_repo_that_is_not_opted_in_is_unchanged(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    del w.repo_cfg["setup"]
    r = w.create(capsys, "--name", "plain")
    assert r.code == 0, r.out
    rec = r.json()["record"]
    assert held(w) == 0 and "setup" not in rec
    out = remove(w, capsys, rec["id"])
    assert out.code == 0 and not [x for x in out.json()["warnings"] if "teardown" in x]
    assert release(w, capsys, rec["id"]).code == 10
    assert w.cli(capsys, "reconcile").json()["reports"] == []


# -- review round 1 (R1-R7) ---------------------------------------------------------------------


def log_records(w: CW, event: str) -> list[dict[str, Any]]:
    path = state_dir(w) / "log.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    return [r for r in rows if r["event"] == event]


def reserved_values(w: CW) -> list[str]:
    return [r["value"] for r in w.rows("SELECT value FROM setup_values")]


def spy_remover(monkeypatch: pytest.MonkeyPatch) -> list[Remover]:
    seen: list[Remover] = []
    real = Remover._locked

    def spy(self: Remover, r: Any) -> Any:
        seen.append(self)
        return real(self, r)

    monkeypatch.setattr(Remover, "_locked", spy)
    return seen


def boom_release(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(self: State, record_id: str) -> bool:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(State, "release_reservation", boom)


def test_the_post_reconcile_hook_payload_masks_held_values_but_the_output_keeps_them(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    vals = reserved_values(w)
    assert vals
    tombstone(w, rec["id"], "gone")  # held
    other = w.create(capsys, "--name", "two")
    assert other.code == 0, other.out
    shutil.rmtree(other.json()["record"]["path"])  # something for reconcile to change
    out = tmp_path / "hook.json"
    w.top["hooks"] = {"post-reconcile": [{"cmd": f"cat > {out}"}]}
    r = w.cli(capsys, "reconcile")
    assert r.code == 0, r.out
    held_reports = [x for x in r.json()["reports"] if x["kind"] == "reservation_held"]
    assert {v["value"] for v in held_reports[0]["values"]} == set(vals)
    payload = out.read_text()
    assert json.loads(payload)["changes"]
    sent = [x for x in json.loads(payload)["reports"] if x["kind"] == "reservation_held"]
    assert sent and all(v["value"] == "[masked]" for v in sent[0]["values"])
    assert all(v not in payload for v in vals)


def test_a_failed_audit_write_still_cleans_logs_the_release_and_a_repeat_exits_10(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    tombstone(w, rec["id"], "gone")

    def fail(self: audit.Journal, prepared: Any) -> Any:
        raise audit.JournalIOError("audit.jsonl is not writable")

    monkeypatch.setattr(audit.Journal, "commit_audit", fail)
    r = release(w, capsys, rec["id"])
    assert r.code == 1 and "already released" in r.json()["error"]["message"]
    assert held(w) == 0 and w.count("setup_values") == 0 and not leftovers(w, rec["id"])
    assert len(log_records(w, "release")) == 1
    monkeypatch.undo()
    assert release(w, capsys, rec["id"]).code == 10


def test_the_post_reconcile_hook_payload_masks_values_embedded_in_held_commands(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    import sqlite3

    rec, _ = made(w, capsys, tmp_path)
    vals = reserved_values(w)
    assert vals
    tombstone(w, rec["id"], "gone")  # held
    cmds = {"post-remove": {"run": ["sh", "-c", f"echo {vals[0]} done"]}}
    conn = sqlite3.connect(w.db)
    conn.execute("UPDATE setup_reservations SET commands = ?", (json.dumps(cmds),))
    conn.commit()
    conn.close()
    other = w.create(capsys, "--name", "two")
    assert other.code == 0, other.out
    shutil.rmtree(other.json()["record"]["path"])  # something for reconcile to change
    out = tmp_path / "hook.json"
    w.top["hooks"] = {"post-reconcile": [{"cmd": f"cat > {out}"}]}
    r = w.cli(capsys, "reconcile")
    assert r.code == 0, r.out
    held_reports = [x for x in r.json()["reports"] if x["kind"] == "reservation_held"]
    assert vals[0] in json.dumps(held_reports[0]["commands"])  # the output keeps it
    payload = out.read_text()
    sent = [x for x in json.loads(payload)["reports"] if x["kind"] == "reservation_held"]
    assert "[masked]" in json.dumps(sent[0]["commands"])
    assert all(v not in payload for v in vals)


def with_create_scripts() -> dict[str, Any]:
    return teardown_decl(**{"pre-create": script(DOWN), "post-create": script(DOWN)})


def test_every_script_run_logs_one_setup_script_event_without_output_or_values(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path, with_create_scripts())
    assert [x["details"]["event"] for x in log_records(w, "setup_script")] == [
        "pre-create",
        "post-create",
    ]
    vals = reserved_values(w)
    assert remove(w, capsys, rec["id"]).code == 0
    events = log_records(w, "setup_script")
    assert [x["details"]["event"] for x in events] == [
        "pre-create",
        "post-create",
        "pre-remove",
        "post-remove",
    ]
    text = (state_dir(w) / "log.jsonl").read_text()
    for e in events:
        validate("wtctl/log.json", e)
        assert e["id"] == rec["id"] and e["level"] == "info"
        assert set(e["details"]) == {"event", "exit", "duration_ms", "log"}
        assert e["details"]["exit"] == 0 and isinstance(e["details"]["duration_ms"], int)
        assert e["details"]["log"].endswith(f"{e['details']['event']}.log")
    assert all(v not in text for v in vals)
    assert "down.sh" not in text  # no command text either


def test_a_failing_script_logs_a_warn_setup_script_event(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    decl = teardown_decl(**{"pre-create": script(DOWN)})
    push_scripts(w, decl, {DOWN: "#!/bin/sh\nexit 5\n"})
    assert w.create(capsys, "--name", "bad").code != 0
    e = log_records(w, "setup_script")[0]  # the teardown of the failed create logs its own
    assert e["details"]["event"] == "pre-create"
    assert e["level"] == "warn" and e["details"]["exit"] == 5
    validate("wtctl/log.json", e)


def test_a_journal_error_that_is_not_io_never_raises_into_the_script_run(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl.errors import WtctlError

    real = audit.Journal.log

    def boom(self: audit.Journal, event: str, **kw: Any) -> Any:
        if event == "setup_script":
            raise WtctlError("internal", "bad log record")
        return real(self, event, **kw)

    monkeypatch.setattr(audit.Journal, "log", boom)
    push_scripts(w, with_create_scripts(), {DOWN: "#!/bin/sh\nexit 0\n"})
    r = w.create(capsys, "--name", "one")
    assert r.code == 0, r.out
    assert any("bad log record" in x for x in r.json()["warnings"])


def test_a_release_failure_in_a_removal_without_teardown_keeps_the_values_and_warns(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # scripts are declared but none run at create: setup never started, so no teardown applies
    rec, _ = made(w, capsys, tmp_path, {"version": 1, "scripts": {"post-remove": script(DOWN)}})
    boom_release(monkeypatch)
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert any(f"wtctl release {rec['id']}" in x for x in r.json()["warnings"])
    assert held(w) == 1


def test_a_lost_lease_before_mark_complete_without_post_remove_writes_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    decl = decl_with(**{"pre-remove": script(DOWN)})
    rec, _ = made(w, capsys, tmp_path, decl)
    seen = spy_remover(monkeypatch)
    real = Remover._clear_last_refusal

    def then_lose(self: Remover) -> None:
        real(self)
        if self.td_closed:  # the closing step of a teardown without post-remove
            seen[-1].rlease.lost = True

    monkeypatch.setattr(Remover, "_clear_last_refusal", then_lose)
    assert remove(w, capsys, rec["id"]).code == 0
    # still `failed` (what the run of pre-remove left): never `done`, and the values are kept
    assert held(w) == 1 and reservation(w)["teardown"] == "failed"


def test_a_lost_lease_keeps_the_reservation_when_releasing_after_a_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    seen = spy_remover(monkeypatch)
    real = removal_teardown.Teardown.mark_complete

    def then_lose(self: Any) -> Any:
        out = real(self)
        seen[-1].rlease.lost = True
        return out

    monkeypatch.setattr(removal_teardown.Teardown, "mark_complete", then_lose)
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert held(w) == 1


def test_a_failing_release_after_a_finished_teardown_keeps_the_values_and_warns(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    boom_release(monkeypatch)
    r = remove(w, capsys, rec["id"])
    assert r.code == 0, r.out
    assert any(f"wtctl release {rec['id']}" in x for x in r.json()["warnings"])
    assert held(w) == 1


def test_a_lost_lease_keeps_the_reservation_of_a_removal_without_teardown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rec, _ = made(w, capsys, tmp_path, {"version": 1, "scripts": {"post-remove": script(DOWN)}})
    seen = spy_remover(monkeypatch)
    real = Remover._release_without_teardown

    def lose_first(self: Remover) -> None:
        seen[-1].rlease.lost = True
        real(self)

    monkeypatch.setattr(Remover, "_release_without_teardown", lose_first)
    assert remove(w, capsys, rec["id"]).code == 0
    assert held(w) == 1


def test_a_repo_no_longer_opted_in_keeps_a_started_reservation_with_scripts_on(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    assert reservation(w)["started"] == 1 and reservation(w)["scripts"] == 1
    w.repo_cfg.pop("setup")
    assert remove(w, capsys, rec["id"]).code == 0
    assert held(w) == 1 and w.count("setup_values") == 2


@pytest.mark.parametrize(
    "bad", ["wt-aaaaaaaa\nwt-bbbbbbbb", "wt-aaaaaaaa;ls", "wt-$(x)", "../x", "", "wt-aaaa"]
)
def test_injection_shaped_release_ids_exit_2_and_change_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path, bad: str
) -> None:
    rec, _ = made(w, capsys, tmp_path)
    tombstone(w, rec["id"], "gone")
    assert release(w, capsys, bad).code == 2
    assert held(w) == 1 and w.count("setup_values") == 2 and not audits(w)
    assert leftovers(w, rec["id"])
