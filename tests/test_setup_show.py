"""The ``setup`` member of the record objects (issue #134): values, commands, script results and
log paths in ``create``, ``show``, ``list``, ``status`` and ``remove``, the masking of the values in
every captured tail and hook payload, the escaping of hostile script output, the dry run, and the
output of a repo that is not opted in staying what it was. Each test builds one world."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW
from tests.schemacheck import validate
from tests.statehelpers import make_state
from tests.test_setup_create_scripts import (
    ENV,
    POST,
    decl,
    push_scripts,
    reserved,
    script,
)
from tests.test_setup_create_validate import opt_in
from tests.test_setup_values import insert, request
from wtctl import setup_view, setupcreate
from wtctl.setupscripts import TAIL_BYTES, ScriptRefused
from wtctl.state import State

TOKEN = "tok-s3cr3t-for-the-test"
# prints the values and a token, terminal escapes, bytes that are not UTF-8, a bidi override,
# then enough lines to overflow the tail, and the values again at the very end
HOSTILE = r"""#!/bin/sh
echo "first db=$DB_NAME port=$PORT tok=$MASKME"
i=0
while [ $i -lt 3000 ]; do echo "padding line $i xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"; i=$((i+1)); done
printf 'esc:\033]0;pwned\007\033[2Jend \377\376 bidi:\342\200\256x\n'
echo "last db=$DB_NAME port=$PORT tok=$MASKME"
echo run >> "$MARKER"
"""


@pytest.fixture
def w(tmp_path: Path, private_home: Path, monkeypatch: pytest.MonkeyPatch) -> CW:
    world = CW(tmp_path, private_home).build()
    (world.clone / ".env.local").write_text(ENV)
    with (world.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.local\n")
    world.top["lease_wait"] = "120s"
    world.top["mask_env"] = ["MASKME"]
    opt_in(world)
    monkeypatch.setenv("MASKME", TOKEN)
    monkeypatch.setenv("MARKER", str(tmp_path / "marker"))
    monkeypatch.setenv("MAIN_ONLY_SECRET", "hunter2-from-the-callers-shell")
    return world


def made(w: CW, capsys: pytest.CaptureFixture[str], body: str = HOSTILE) -> dict[str, Any]:
    push_scripts(w, decl(**{"post-create": script(POST, timeout=60)}), {POST: body})
    r = w.create(capsys, "--name", "one")
    assert r.code == 0, r.out
    validate("wtctl/cli/create.json", r.json())
    return r.json()


def runs(tmp_path: Path) -> int:
    marker = tmp_path / "marker"
    return len(marker.read_text().split()) if marker.exists() else 0


def assert_clean_tail(tail: str, values: dict[str, str]) -> None:
    assert len(tail.encode()) <= TAIL_BYTES
    for secret in (*values.values(), TOKEN, "hunter2"):
        assert secret not in tail


# -- the values and results ---------------------------------------------------------------------


def test_create_show_list_and_status_show_the_same_values_and_results(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    out = made(w, capsys)
    values = reserved(w)
    setup = out["record"]["setup"]
    assert setup["state"] == "ok" and setup["scripts"] is True and setup["teardown"] == "none"
    assert {v["name"]: v["value"] for v in setup["values"]} == values
    assert [v["file"] for v in setup["values"]] == [".env.local", ".env.local"]
    assert setup["commands"] == {"post-create": {"run": ["./" + POST], "timeout": 60}}
    (result,) = setup["results"]
    assert result["event"] == "post-create" and result["exit"] == 0
    assert result["timed_out"] is False and result["log"].endswith("/post-create.log")
    assert Path(result["log"]).is_file()
    assert_clean_tail(result["output_tail"], values)
    assert "last db=" in result["output_tail"]  # the end of the output is what is kept

    rid = out["record"]["id"]
    shown = w.cli(capsys, "show", rid)
    validate("wtctl/cli/record.json", shown.json())
    assert shown.json()["setup"] == setup
    listed = w.cli(capsys, "list")
    validate("wtctl/cli/list.json", listed.json())
    assert [r["setup"] for r in listed.json()["records"]] == [setup]
    ran = runs(tmp_path)
    status = w.cli(capsys, "status", rid)
    validate("wtctl/cli/status.json", status.json())
    assert status.json()["setup"] == setup
    dry = w.cli(capsys, "remove", rid, "--dry-run")
    validate("wtctl/cli/remove.json", dry.json())
    assert dry.json()["setup"] == setup
    assert runs(tmp_path) == ran == 1  # neither status nor the dry run ran a script


def test_a_human_and_an_auto_actor_see_the_same_data(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = made(w, capsys)["record"]["id"]
    human = w.cli(capsys, "show", rid, human=True).json()
    auto = w.cli(capsys, "show", rid, human=False).json()
    assert human["setup"]["values"] and human["setup"]["results"]
    assert human == auto  # the whole object, setup included
    status_human = w.cli(capsys, "status", rid, human=True).json()
    assert status_human["setup"] == w.cli(capsys, "status", rid, human=False).json()["setup"]


def test_status_runs_no_script_and_writes_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    rid = made(w, capsys)["record"]["id"]
    before = (
        w.rows("SELECT * FROM setup_reservations"),
        w.rows("SELECT * FROM setup_values"),
        w.rows("SELECT * FROM records"),
    )
    files = sorted(str(p) for p in (w.home / ".local" / "state" / "wtctl").rglob("setup-*/**/*"))
    stamps = [os.stat(p).st_mtime_ns for p in files if os.path.isfile(p) and "state.db" not in p]
    for _ in range(2):
        assert w.cli(capsys, "status", rid).code == 0
        assert w.cli(capsys, "show", rid).code == 0
    after = (
        w.rows("SELECT * FROM setup_reservations"),
        w.rows("SELECT * FROM setup_values"),
        w.rows("SELECT * FROM records"),
    )
    assert [[tuple(r) for r in t] for t in before] == [[tuple(r) for r in t] for t in after]
    assert runs(tmp_path) == 1
    now = sorted(str(p) for p in (w.home / ".local" / "state" / "wtctl").rglob("setup-*/**/*"))
    assert [p for p in now if "state.db" not in p] == [p for p in files if "state.db" not in p]
    assert [os.stat(p).st_mtime_ns for p in now if os.path.isfile(p) and "state.db" not in p] == (
        stamps
    )


# -- hostile output and masking -----------------------------------------------------------------


def test_human_output_escapes_terminal_sequences_and_json_stays_valid(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    rid = made(w, capsys)["record"]["id"]
    for argv in (("show", rid), ("status", rid)):
        r = w.cli(capsys, *argv, human=True, json_out=False)
        assert r.code == 0, r.err
        for bad in ("\x1b", "\x07", "\u202e", "\ufffd\x00"):
            assert bad not in r.out
        assert "\\x1b]0;pwned" in r.out  # shown, escaped
        assert "\\u202e" in r.out
        assert TOKEN not in r.out
        assert "last db=" in r.out
    raw = w.cli(capsys, "show", rid).out
    assert raw.isascii()  # JSON is ASCII: no raw control or bidi character
    tail = json.loads(raw)["setup"]["results"][0]["output_tail"]
    assert "\x1b]0;pwned" in tail and "\ufffd" in tail  # valid text, the escape intact as data


def test_the_create_summary_on_stderr_is_escaped_too(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    push_scripts(w, decl(**{"post-create": script(POST)}), {POST: HOSTILE})
    r = w.create(capsys, "--name", "x", json_out=False)
    assert r.code == 0, r.err
    assert "\x1b" not in r.err and "\u202e" not in r.err and TOKEN not in r.err
    assert "value DB_NAME = " in r.err and r.out.strip() == r.out.strip().splitlines()[0]


def test_a_stored_tail_is_masked_and_capped_again_when_shown() -> None:
    value = "abcd1234efgh"
    reservation = {
        "setup_state": "failed",
        "scripts": True,
        "commands": {},
        "teardown": "failed",
        "last_refusal": "dirty",
        "values": [
            {"name": "DB", "file": ".env", "value": value},
            {"name": "N", "file": ".env", "value": "42"},  # under 4 characters: never masked
        ],
        "results": [
            {
                "event": "post-create",
                "exit": 1,
                "duration_ms": 3,
                "timed_out": False,
                "output_tail": "x" * 10000 + f"db={value}\ud800 n=42",
                "log": None,
                "extra": "dropped",
            }
        ],
    }
    out = setup_view.member(reservation)
    assert out is not None
    (res,) = out["results"]
    assert "extra" not in res
    assert value not in res["output_tail"] and "[masked]" in res["output_tail"]
    assert "n=42" in res["output_tail"]
    assert len(res["output_tail"].encode()) <= TAIL_BYTES
    json.dumps(out).encode("ascii")  # valid, even for the lone surrogate
    assert out["last_refusal"] == "dirty" and out["values"][0]["value"] == value
    hooked = setup_view.member(reservation, hook=True)
    assert hooked is not None
    assert [v["value"] for v in hooked["values"]] == ["[masked]", "[masked]"]
    assert setup_view.member(None) is None


def test_hook_payloads_carry_masked_values_and_the_output_does_not(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    got = tmp_path / "payloads"
    got.mkdir()
    script_ = tmp_path / "grab.sh"
    script_.write_text('#!/bin/sh\ncat > "$GRAB_DIR/$WTCTL_HOOK.json"\n')
    script_.chmod(0o755)
    os.environ["GRAB_DIR"] = str(got)
    try:
        push_scripts(
            w,
            decl(**{"post-create": script(POST), "pre-remove": script(POST)}),
            {POST: HOSTILE},
        )
        r = w.create(capsys, "--name", "h", "--hook", f"post-create={script_}")
        assert r.code == 0, r.out
        rid = r.json()["record"]["id"]
        rm = w.cli(
            capsys,
            "remove",
            rid,
            "--yes",
            "--hook",
            f"pre-remove={script_}",
            "--hook",
            f"post-remove={script_}",
            "--skip-teardown",
            human=True,
        )  # fmt: skip  (a skipped teardown keeps the reservation, so the setup member shows)
        assert rm.code == 0, rm.out
        validate("wtctl/cli/remove.json", rm.json())
        assert rm.json()["record"]["setup"]["values"][0]["value"] != "[masked]"
    finally:
        del os.environ["GRAB_DIR"]
    payloads = sorted(got.iterdir())
    assert [p.name for p in payloads] == ["post-create.json", "post-remove.json", "pre-remove.json"]
    for p in payloads:
        text = p.read_text()
        body = json.loads(text)
        validate(f"wtctl/hooks/{p.stem}.json", body)
        assert TOKEN not in text
        for v in body["record"]["setup"]["values"]:
            assert v["value"] == "[masked]"
        for secret in reserved_values_of(rm.json()):
            assert secret not in text


def reserved_values_of(removal: dict[str, Any]) -> list[str]:
    return [v["value"] for v in removal["record"]["setup"]["values"]]


# -- no setup, and the dry run ------------------------------------------------------------------


def test_a_repo_that_is_not_opted_in_has_no_setup_member(
    tmp_path: Path, private_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    w = CW(tmp_path, private_home).build()
    r = w.create(capsys, "--name", "plain")
    assert r.code == 0, r.out
    validate("wtctl/cli/create.json", r.json())
    rid = r.json()["record"]["id"]
    assert "setup" not in r.json()["record"]
    for argv in (("show", rid), ("status", rid), ("remove", rid, "--dry-run")):
        out = w.cli(capsys, *argv)
        assert out.code == 0, out.out
        assert "setup" not in out.json()
    validate("wtctl/cli/record.json", w.cli(capsys, "show", rid).json())
    listed = w.cli(capsys, "list").json()
    assert all("setup" not in rec for rec in listed["records"])
    human = w.cli(capsys, "show", rid, human=True, json_out=False)
    assert "setup" not in human.out and "value" not in human.out
    done = w.cli(capsys, "remove", rid, "--yes", human=True)
    assert done.code == 0 and "setup" not in done.json()["record"]
    assert w.count("setup_reservations") == 0


def test_a_dry_run_shows_the_variables_without_values_and_the_commands(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_scripts(
        w, decl(**{"post-create": script(POST, timeout=77)}), {POST: "#!/bin/sh\nexit 0\n"}
    )
    w.g(["fetch", "-q", "origin"], w.clone)
    r = w.create(capsys, "--name", "dry", "--dry-run")
    assert r.code == 0, r.out
    validate("wtctl/cli/create.json", r.json())
    setup = r.json()["record"]["setup"]
    assert [(v["name"], v["file"], v["value"]) for v in setup["values"]] == [
        ("DB_NAME", ".env.local", None),  # by name, as a real reservation lists them
        ("PORT", ".env.local", None),
    ]
    assert setup["commands"] == {"post-create": {"run": ["./" + POST], "timeout": 77}}
    assert setup["state"] == "pending" and setup["results"] == [] and setup["last_refusal"] is None
    assert w.count("setup_reservations") == 0 and w.count("setup_values") == 0
    human = w.create(capsys, "--name", "dry", "--dry-run", json_out=False)
    assert "(not drawn)" in human.err and "post-create: ./" + POST in human.err


def test_dry_member_orders_the_variables_by_name_like_a_reservation() -> None:
    variables = [
        {"name": "ZED", "file": ".env"},
        {"name": "ALPHA", "file": ".env"},
        {"name": "MID", "file": ".b"},
    ]
    out = setup_view.dry_member(variables, {}, True)
    assert [v["name"] for v in out["values"]] == ["ALPHA", "MID", "ZED"]


def test_no_value_of_the_main_env_files_is_shown(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    rid = made(w, capsys)["record"]["id"]
    for argv in (("show", rid), ("status", rid), ("list",)):
        for human in (True, False):
            r = w.cli(capsys, *argv, human=human)
            assert "hunter2" not in r.out and "maindb" not in r.out


# -- masking of overlapping secrets (R9) ---------------------------------------------------------


def test_overlapping_secrets_leave_no_fragment_in_a_shown_tail() -> None:
    res = {
        "setup_state": "failed",
        "scripts": True,
        "commands": {},
        "teardown": "done",
        "last_refusal": None,
        "values": [
            {"name": "A", "file": ".env", "value": "abcd1234"},
            {"name": "B", "file": ".env", "value": "1234wxyz"},
        ],
        "results": [
            {
                "event": "post-create",
                "exit": 1,
                "duration_ms": 1,
                "timed_out": False,
                "output_tail": "x abcd1234wxyz y",
                "log": None,
            }
        ],
    }
    out = setup_view.member(res)
    assert out is not None
    tail = out["results"][0]["output_tail"]
    assert tail == "x [masked] y"  # the overlap is one masked span, no "wxyz" left over


def test_a_secret_inside_the_mask_marker_cannot_corrupt_an_earlier_mask() -> None:
    res = {
        "setup_state": "failed",
        "scripts": True,
        "commands": {},
        "teardown": "done",
        "last_refusal": None,
        "values": [
            {"name": "A", "file": ".env", "value": "longvalue99"},
            {"name": "B", "file": ".env", "value": "masked"},
        ],
        "results": [
            {
                "event": "post-create",
                "exit": 1,
                "duration_ms": 1,
                "timed_out": False,
                "output_tail": "a longvalue99 b masked c",
                "log": None,
            }
        ],
    }
    out = setup_view.member(res)
    assert out is not None
    # one pass over the original text: the second mask is not applied inside the first marker
    assert out["results"][0]["output_tail"] == "a [masked] b [masked] c"


# -- failed and refused runs, the store, never-started reservations (R3, R5) ---------------------


def test_a_failed_create_shows_the_full_setup_on_stdout_and_never_in_logs(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    body = '#!/bin/sh\necho "db=$DB_NAME port=$PORT tok=$MASKME"\nexit 3\n'
    push_scripts(w, decl(**{"post-create": script(POST)}), {POST: body})
    r = w.create(capsys, "--name", "bad")
    assert r.code == 12, r.out
    validate("wtctl/cli/error.json", r.json())
    err = r.json()["error"]
    setup = err["details"]["record"]["setup"]
    assert (setup["state"], setup["teardown"]) == ("failed", "done")
    values = reserved(w)
    assert {v["name"]: v["value"] for v in setup["values"]} == values  # on stdout, unmasked
    (result,) = setup["results"]
    assert (result["event"], result["exit"]) == ("post-create", 3)
    assert "***" in result["output_tail"]  # masked when it was captured
    assert_clean_tail(result["output_tail"], values)
    # values are for the caller only: neither log.jsonl nor audit.jsonl holds one
    state = w.home / ".local" / "state" / "wtctl"
    for name in ("log.jsonl", "audit.jsonl"):
        path = state / name
        text = path.read_text() if path.exists() else ""
        assert values["DB_NAME"] not in text and TOKEN not in text


def test_a_refused_pre_create_result_goes_through_add_result(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The failed create releases its reservation, so the stored result is seen at the call."""
    stored: list[dict[str, Any]] = []
    real = State.add_result

    def spy(self: State, record_id: str, result: Any) -> bool:
        stored.append(dict(result))
        return real(self, record_id, result)

    def refuse(*_a: Any, **_k: Any) -> Any:
        raise ScriptRefused("the script is not usable")

    monkeypatch.setattr(State, "add_result", spy)
    monkeypatch.setattr(setupcreate, "private_script_dir", refuse)
    push_scripts(w, decl(**{"pre-create": script(POST)}), {POST: "#!/bin/sh\nexit 0\n"})
    r = w.create(capsys, "--name", "refused")
    assert r.code == 12, r.out
    assert [(x["event"], x["exit"], x["log"]) for x in stored] == [("pre-create", None, None)]
    assert "not usable" in stored[0]["output_tail"]


def test_a_refused_post_create_result_is_shown(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    outside = tmp_path / "outside.sh"
    outside.write_text("#!/bin/sh\nexit 0\n")
    outside.chmod(0o755)
    push_scripts(w, decl(**{"post-create": script(POST)}), {POST: "#!/bin/sh\ntrue\n"})
    w.repo_cfg["bootstrap"] = {
        "steps": [
            {
                "argv": [
                    sys.executable,
                    "-c",
                    f"import os; os.unlink({POST!r}); os.symlink({str(outside)!r}, {POST!r})",
                ]
            }
        ]
    }
    r = w.create(capsys, "--name", "swap")
    assert r.code == 12, r.out
    setup = r.json()["error"]["details"]["record"]["setup"]
    (result,) = setup["results"]
    assert (result["event"], result["exit"], result["log"]) == ("post-create", None, None)
    assert result["output_tail"]  # the reason, as the tail
    shown = w.cli(capsys, "show", r.json()["error"]["details"]["record"]["id"]).json()
    assert shown["setup"]["results"] == setup["results"]


def test_add_result_merges_by_event_and_a_repeat_replaces(tmp_path: Path) -> None:
    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", request([("P", ".env", "3100")]))

    def res(event: str, exit_: int) -> dict[str, Any]:
        return {
            "event": event,
            "exit": exit_,
            "duration_ms": 1,
            "timed_out": False,
            "output_tail": "",
            "log": None,
        }

    assert st.add_result("wt-aaaaaaaa", res("post-create", 1))
    assert st.add_result("wt-aaaaaaaa", res("pre-create", 0))
    assert st.add_result("wt-aaaaaaaa", res("post-create", 2))  # replaces, does not append
    got = st.reservation("wt-aaaaaaaa")
    assert got is not None
    assert [(r["event"], r["exit"]) for r in got["results"]] == [
        ("post-create", 2),
        ("pre-create", 0),
    ]
    assert st.add_result("wt-zzzzzzzz", res("post-create", 0)) is False  # no reservation
    assert st.reservation("wt-zzzzzzzz") is None


def test_removing_a_never_started_reservation_shows_no_setup_member(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    push_scripts(w, decl(**{"post-create": script(POST)}), {POST: "#!/bin/sh\nexit 0\n"})
    r = w.create(capsys, "--name", "idle")
    assert r.code == 0, r.out
    rid = r.json()["record"]["id"]
    conn = sqlite3.connect(w.db)
    with conn:
        conn.execute("UPDATE setup_reservations SET started = 0 WHERE record_id = ?", (rid,))
    conn.close()
    assert w.count("setup_reservations") == 1
    done = w.cli(capsys, "remove", rid, "--yes", human=True)
    assert done.code == 0, done.out
    validate("wtctl/cli/remove.json", done.json())
    assert "setup" not in done.json()["record"]  # released with the removal: nothing to show
    assert w.count("setup_reservations") == 0


def test_every_script_run_is_one_setup_script_log_record_without_output(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    out = made(w, capsys)
    rid = out["record"]["id"]
    f = w.home / ".local" / "state" / "wtctl" / "log.jsonl"
    records = [json.loads(x) for x in f.read_text().splitlines()]
    events = [e for e in records if e["event"] == "setup_script"]
    assert [e["details"]["event"] for e in events] == ["post-create"]
    (ev,) = events
    validate("wtctl/log.json", ev)
    assert (ev["id"], ev["details"]["exit"], ev["details"]["timed_out"]) == (rid, 0, False)
    assert ev["details"]["log"] == out["record"]["setup"]["results"][0]["log"]
    text = json.dumps(ev)
    assert "padding line" not in text and TOKEN not in text
    for value in reserved(w).values():
        assert value not in text
