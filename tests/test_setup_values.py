"""Setup values (issue #128): the main checkout's env files, generators, the reservation table in
``state.db``, and ``create`` step 12."""

from __future__ import annotations

import json
import socket
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.createlib import CW, REPO
from tests.statehelpers import FakeProcs, fake_gateway, make_state, rec
from tests.test_setup_create_validate import assert_nothing_left, cause, opt_in, push_files
from wtctl import setupenv, setupvalues
from wtctl import state as state_mod
from wtctl.errors import WtctlError
from wtctl.setupdecl import SetupDeclaration
from wtctl.setupload import SetupError
from wtctl.state import MIGRATIONS, ReservationRequest, State

# -- env file parsing -----------------------------------------------------------------------


def parse(text: str, *names: str) -> dict[str, str]:
    return {k: a.value for k, a in setupenv.parse_env(text, names, "f").items()}


@pytest.mark.parametrize(
    ("line", "value"),
    [
        ("PORT=3000", "3000"),
        ("  export   PORT = 3000  ", "3000"),
        ('PORT="3000"', "3000"),
        ("PORT='3 0'", "3 0"),
        ("PORT=3000 # the main one", "3000"),
        ('PORT="a b" \t# c', "a b"),
        ("PORT=", ""),
        ("PORT=\u00e9\u4e2d", "\u00e9\u4e2d"),
        ("PORT=3000\r", "3000"),
    ],
)
def test_assignment_lines_that_parse(line: str, value: str) -> None:
    assert parse(f"A=1\n{line}\nB=2\n", "PORT") == {"PORT": value}


@pytest.mark.parametrize(
    "line",
    [
        'PORT="a\\b"',  # backslash in a quoted value
        'PORT="a\'b"',  # inner quote
        "PORT='a\"b'",
        "PORT=3000#x",  # a comment that touches the value
        "PORT=a b",  # blanks in an unquoted value
        'PORT="open',
        "PORT=3000 x",
        "PORT=$(rm -rf x)'",
    ],
)
def test_a_value_wtctl_cannot_parse_is_env_file(line: str) -> None:
    with pytest.raises(SetupError) as e:
        parse(f"{line}\n", "PORT")
    assert e.value.cause == "env_file"
    assert "PORT" in e.value.message


def test_a_name_must_appear_exactly_once() -> None:
    for text in (
        "OTHER=1\n",
        "# PORT=1\n",
        "PORT_2=1\n",
        "PORT=1\nPORT=2\n",
        "PORT=1\nexport PORT=1\n",
    ):
        with pytest.raises(SetupError) as e:
            parse(text, "PORT")
        assert e.value.cause == "env_file"


def test_the_error_never_shows_a_value() -> None:
    with pytest.raises(SetupError) as e:
        parse("PORT=sekrit value\n", "PORT")
    assert "sekrit" not in e.value.message


def test_embedded_lines_ignore_comments_and_the_names_own_line() -> None:
    text = "DB_NAME=appdb\n# appdb in a comment\nURL=postgres://h/appdb\n"
    assert setupenv.lines_embedding(text, "appdb", ["DB_NAME"])
    only = "DB_NAME=appdb\n# appdb in a comment\n  # appdb\nOTHER=1\n"
    assert not setupenv.lines_embedding(only, "appdb", ["DB_NAME"])
    assert not setupenv.lines_embedding("X=\n", "", ["X"])


# -- reading the main checkout --------------------------------------------------------------


def test_read_main_env_reads_files_and_values(tmp_path: Path) -> None:
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / ".env").write_text("A=1\n")
    (tmp_path / ".env.local").write_text("B=x\n")
    got = setupenv.read_main_env(str(tmp_path), [("A", "sub/.env"), ("B", ".env.local")])
    assert got.values == {"A": "1", "B": "x"}


@pytest.mark.parametrize("kind", ["missing", "symlink", "dir", "hardlink", "large", "binary"])
def test_read_main_env_refuses_unsafe_files(tmp_path: Path, kind: str) -> None:
    f = tmp_path / ".env"
    if kind == "symlink":
        (tmp_path / "real").write_text("A=1\n")
        f.symlink_to("real")
    elif kind == "dir":
        f.mkdir()
    elif kind == "hardlink":
        (tmp_path / "other").write_text("A=1\n")
        f.hardlink_to(tmp_path / "other")
    elif kind == "large":
        f.write_text("A=1\n" + "#" * setupenv.MAX_ENV_BYTES)
    elif kind == "binary":
        f.write_bytes(b"A=1\n\xff\xfe\n")
    with pytest.raises(SetupError) as e:
        setupenv.read_main_env(str(tmp_path), [("A", ".env")])
    assert e.value.cause == "env_file"


def test_read_main_env_refuses_a_symlinked_parent(tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / ".env").write_text("A=1\n")
    (tmp_path / "link").symlink_to("real")
    with pytest.raises(SetupError):
        setupenv.read_main_env(str(tmp_path), [("A", "link/.env")])


# -- generators -----------------------------------------------------------------------------


def decl(*variables: dict[str, Any]) -> SetupDeclaration:
    return SetupDeclaration.model_validate({"version": 1, "variables": list(variables)})


def var(name: str, **gen: Any) -> dict[str, Any]:
    return {"name": name, "file": ".env", **gen}


def never(_: str) -> bool:
    return False


def test_an_integer_is_in_range_and_every_value_of_a_small_range_is_reachable() -> None:
    d = decl(var("P", integer={"min": 5, "max": 9}))
    seen = {setupvalues.draw(d, [], never)[0].value for _ in range(200)}
    assert seen == {"5", "6", "7", "8", "9"}


def test_an_identifier_starts_with_a_letter_and_has_a_length_in_range() -> None:
    d = decl(var("I", identifier={"min_length": 8, "max_length": 10}))
    lengths = set()
    for _ in range(300):
        v = setupvalues.draw(d, [], never)[0].value
        lengths.add(len(v))
        assert v[0].isalpha() and v == v.lower()
        assert all(c.isalnum() and c.isascii() for c in v)
    assert lengths == {8, 9, 10}


def test_the_default_identifier_length_is_twelve() -> None:
    d = decl(var("I", identifier={}))
    assert len(setupvalues.draw(d, [], never)[0].value) == 12


def test_main_values_are_never_issued_also_in_another_spelling() -> None:
    d = decl(var("P", integer={"min": 3000, "max": 3001}))
    for _ in range(50):
        assert setupvalues.draw(d, ["03000"], never)[0].value == "3001"
    # a value of ANY listed name counts, also of another variable
    d2 = decl(var("P", integer={"min": 7, "max": 8}), var("Q", integer={"min": 1, "max": 2}))
    for _ in range(30):
        assert setupvalues.draw(d2, ["7"], never)[0].value == "8"


def test_an_identifier_equal_to_a_main_value_is_never_issued() -> None:
    d = decl(var("I", identifier={"min_length": 8}))
    # a stub rng makes the first draws collide with the main value, then move on
    seq = iter([0] * 8 + [1] * 8 * 3)

    class Rng:
        def randbelow(self, n: int) -> int:
            return min(next(seq, 5), n - 1)

    first = setupvalues.draw(d, [], never, rng=Rng())[0].value
    seq = iter([0] * 8 + [1] * 8 * 3)
    second = setupvalues.draw(d, [first.upper()], never, rng=Rng())[0].value
    assert second != first


def test_reserved_values_and_repeats_within_a_draw_are_skipped() -> None:
    d = decl(var("A", integer={"min": 1, "max": 3}), var("B", integer={"min": 1, "max": 3}))
    for _ in range(30):
        a, b = setupvalues.draw(d, [], lambda v: v == "2")
        assert {a.value, b.value} == {"1", "3"}


def test_a_range_with_no_free_value_is_exhausted_naming_the_variable() -> None:
    d = decl(var("A", integer={"min": 1, "max": 2}), var("B", integer={"min": 1, "max": 2}))
    assert setupvalues.draw(d, [], never)  # two values, two slots
    d3 = decl(*(var(n, integer={"min": 1, "max": 2}) for n in "ABC"))
    with pytest.raises(setupvalues.ValuesExhausted) as e:
        setupvalues.draw(d3, [], never)
    assert e.value.variable == "C"
    err = setupvalues.exhausted_error("C")
    assert err.code == "create_failed" and err.fields["details"]["cause"] == "values_exhausted"


def test_at_most_1000_candidates_per_variable() -> None:
    asked: list[str] = []

    def reserved(v: str) -> bool:
        asked.append(v)
        return True

    big = decl(var("P", integer={"min": 0, "max": 2_147_483_647}))
    with pytest.raises(setupvalues.ValuesExhausted):
        setupvalues.draw(big, [], reserved)
    assert len(asked) == 1000
    asked.clear()
    ident = decl(var("I", identifier={}))
    with pytest.raises(setupvalues.ValuesExhausted):
        setupvalues.draw(ident, [], reserved)
    assert len(asked) == 1000


def test_an_integer_search_wraps_from_a_random_start() -> None:
    class Rng:
        def randbelow(self, n: int) -> int:
            return n - 1  # start at the last value

    d = decl(var("P", integer={"min": 10, "max": 12}))
    assert setupvalues.draw(d, [], lambda v: v == "12", rng=Rng())[0].value == "10"


def test_skip_used_ports_asks_the_probe_only_when_set() -> None:
    probed: list[int] = []

    def probe(p: int) -> bool:
        probed.append(p)
        return p != 3000

    skip = decl(var("P", integer={"min": 3000, "max": 3001, "skip_used_ports": True}))
    assert setupvalues.draw(skip, [], never, port_probe=probe)[0].value == "3001"
    plain = decl(var("P", integer={"min": 3000, "max": 3000}))
    probed.clear()
    assert setupvalues.draw(plain, [], never, port_probe=probe)[0].value == "3000"
    assert probed == []


def listener(host: str = "127.0.0.1") -> tuple[socket.socket, int]:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind((host, 0))
    s.listen()
    return s, s.getsockname()[1]


@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_port_free_sees_a_listening_socket_and_a_released_port(host: str) -> None:
    s, port = listener(host)
    try:
        assert setupvalues.port_free(port) is False
    finally:
        s.close()
    assert setupvalues.port_free(port) is True


def test_port_free_ignores_a_family_the_host_lacks(monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.socket

    def no_v6(family: int = socket.AF_INET, *a: Any, **k: Any) -> socket.socket:
        if family == socket.AF_INET6:
            raise OSError(97, "no ipv6")
        return real(family, *a, **k)

    monkeypatch.setattr(socket, "socket", no_v6)
    s, port = listener()
    assert setupvalues.port_free(port) is False
    s.close()
    assert setupvalues.port_free(port) is True


def test_a_port_held_by_an_unrelated_process_is_skipped() -> None:
    s, port = listener()
    try:
        # a one-value range of the held port is exhausted; with a neighbour it picks the neighbour
        d = decl(var("P", integer={"min": port, "max": port, "skip_used_ports": True}))
        with pytest.raises(setupvalues.ValuesExhausted):
            setupvalues.draw(d, [], never)
        wide = decl(
            var("P", integer={"min": port, "max": min(port + 1, 65535), "skip_used_ports": True})
        )
        if port + 1 <= 65535 and setupvalues.port_free(port + 1):
            for _ in range(20):
                assert setupvalues.draw(wide, [], never)[0].value == str(port + 1)
    finally:
        s.close()
    assert setupvalues.draw(d, [], never)[0].value == str(port)  # released: now free


# -- state: migration and reservations ------------------------------------------------------


def request(
    values: list[tuple[str, str, str]], repo: str = "r", scripts: bool = True
) -> ReservationRequest:
    def draw(_: Any) -> list[setupvalues.ReservedValue]:
        return [setupvalues.ReservedValue(*v) for v in values]

    return ReservationRequest(
        repo=repo,
        path="/w/x",
        commands={"pre-remove": {"run": ["./down.sh"], "timeout": 600}},
        main_names=[v[0] for v in values],
        scripts=scripts,
        draw=draw,
    )


def insert(st: State, rid: str, req: ReservationRequest | None, **kw: Any) -> None:
    st.reserve_id(rid)
    fields = rec(rid, state="creating", **kw)
    _record, lease = st.insert_record_leased(fields, reserve=req)  # type: ignore[arg-type]
    lease.release()


def test_migration_from_the_previous_schema_keeps_data_and_adds_the_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = MIGRATIONS[:3]
    monkeypatch.setattr(state_mod, "MIGRATIONS", old)
    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", None)
    st.close()
    c = sqlite3.connect(st.path)
    assert c.execute("select max(version) from schema_version").fetchone()[0] == 3
    assert not c.execute("select 1 from sqlite_master where name='setup_values'").fetchall()
    c.close()
    monkeypatch.setattr(state_mod, "MIGRATIONS", MIGRATIONS)
    new = State(st.path, fake_gateway(procs=FakeProcs({1: "s1"})), pid=1)
    assert new.schema_version == len(MIGRATIONS) >= 4
    assert new.get_record("wt-aaaaaaaa") is not None
    assert new.reservation("wt-aaaaaaaa") is None
    insert(new, "wt-bbbbbbbb", request([("P", ".env", "3100")]))
    got = new.reservation("wt-bbbbbbbb")
    assert got is not None and got["values"] == [{"name": "P", "file": ".env", "value": "3100"}]
    assert got["commands"] == {"pre-remove": {"run": ["./down.sh"], "timeout": 600}}
    assert got["scripts"] is True and got["started"] is False and got["main_names"] == ["P"]


def test_a_repo_without_setup_writes_no_reservation_rows(tmp_path: Path) -> None:
    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", None)
    c = sqlite3.connect(st.path)
    assert c.execute("select count(*) from setup_reservations").fetchone()[0] == 0
    assert c.execute("select count(*) from setup_values").fetchone()[0] == 0
    c.close()


def test_the_reservation_outlives_the_record(tmp_path: Path) -> None:
    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", request([("P", ".env", "3100")]))
    assert st.delete_record("wt-aaaaaaaa", expected="creating")
    assert st.get_record("wt-aaaaaaaa") is None
    assert st.reservation("wt-aaaaaaaa") is not None
    assert st.reserved_value("3100")


def test_one_value_cannot_be_reserved_twice_across_repos_and_kinds(tmp_path: Path) -> None:
    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", request([("P", ".env", "3100")], repo="one"))
    st.reserve_id("wt-bbbbbbbb")
    with pytest.raises(WtctlError) as e:
        st.insert_record_leased(
            rec("wt-bbbbbbbb", state="creating"),
            reserve=request([("Q", ".x", "3100")], repo="two"),  # the draw ignored the rule
        )
    assert e.value.code == "internal"
    assert st.get_record("wt-bbbbbbbb") is None  # rolled back whole
    assert st.reservation("wt-bbbbbbbb") is None


def test_a_failed_draw_leaves_no_record_no_reservation_and_no_lease(tmp_path: Path) -> None:
    st = make_state(tmp_path)

    def boom(_: Any) -> list[setupvalues.ReservedValue]:
        raise setupvalues.exhausted_error("P")

    req = ReservationRequest("r", "/w", {}, ["P"], True, boom)
    st.reserve_id("wt-aaaaaaaa")
    with pytest.raises(WtctlError) as e:
        st.insert_record_leased(rec("wt-aaaaaaaa", state="creating"), reserve=req)
    assert e.value.fields["details"]["cause"] == "values_exhausted"
    assert st.get_record("wt-aaaaaaaa") is None and st.reservation("wt-aaaaaaaa") is None
    assert st.try_lease(state_mod.record_lease("wt-aaaaaaaa")) is not None  # no lease was left


def test_a_guard_refusal_reserves_nothing(tmp_path: Path) -> None:
    st = make_state(tmp_path)
    called: list[int] = []

    def draw(_: Any) -> list[setupvalues.ReservedValue]:
        called.append(1)
        return []

    def guard(_: Any) -> None:
        raise ValueError("no")

    st.reserve_id("wt-aaaaaaaa")
    with pytest.raises(ValueError):
        st.insert_record_leased(
            rec("wt-aaaaaaaa", state="creating"),
            guard=guard,
            reserve=ReservationRequest("r", "/w", {}, [], True, draw),
        )
    assert called == []


def test_started_marks_and_release_unstarted(tmp_path: Path) -> None:
    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", request([("P", ".env", "1")]))
    insert(st, "wt-bbbbbbbb", request([("P", ".env", "2")]))
    assert st.release_unstarted("wt-aaaaaaaa") is True
    assert st.reservation("wt-aaaaaaaa") is None and not st.reserved_value("1")
    c = sqlite3.connect(st.path)
    assert (
        c.execute("select count(*) from setup_values where record_id = 'wt-aaaaaaaa'").fetchone()[0]
        == 0
    )  # the value rows go with the reservation
    assert (
        c.execute("select count(*) from setup_values where record_id = 'wt-bbbbbbbb'").fetchone()[0]
        == 1
    )
    c.close()
    assert st.release_unstarted("wt-aaaaaaaa") is False
    assert st.mark_setup_started("wt-bbbbbbbb") and st.mark_setup_started("wt-bbbbbbbb")
    assert st.release_unstarted("wt-bbbbbbbb") is False  # started: kept
    res = st.reservation("wt-bbbbbbbb")
    assert res is not None and res["started"] is True
    assert st.mark_setup_started("wt-zzzzzzzz") is False


def test_concurrent_creates_get_distinct_values_across_repos(tmp_path: Path) -> None:
    """N threads, each its own State on one database, draw ports from the same small range for
    two different repos: the lock the draw runs under makes the values distinct, and a create that
    finds the range full is exhausted without a record."""
    n_slots, n_workers = 6, 10
    st0 = make_state(tmp_path)
    d = decl(var("P", integer={"min": 4000, "max": 4000 + n_slots - 1}))
    barrier = threading.Barrier(n_workers)
    results: list[tuple[str, str | None]] = []
    lock = threading.Lock()

    def worker(i: int) -> None:
        st = make_state(tmp_path, pid=100 + i)
        rid = f"wt-{chr(97 + i) * 8}"
        st.reserve_id(rid)

        def draw(is_reserved: Any) -> list[setupvalues.ReservedValue]:
            try:
                return setupvalues.draw(d, [], is_reserved)
            except setupvalues.ValuesExhausted as exc:
                raise setupvalues.exhausted_error(exc.variable) from None

        req = ReservationRequest(f"repo{i % 2}", f"/w/{i}", {}, ["P"], True, draw)
        barrier.wait()
        try:
            _r, lease = st.insert_record_leased(
                rec(rid, state="creating", repo=f"repo{i % 2}"), reserve=req
            )
            lease.release()
            got = st.reservation(rid)
            assert got is not None
            out = (rid, got["values"][0]["value"])
        except WtctlError as exc:
            assert exc.fields["details"]["cause"] == "values_exhausted"
            out = (rid, None)
        with lock:
            results.append(out)
        st.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    assert len(results) == n_workers
    values = [v for _r, v in results if v is not None]
    assert len(values) == n_slots and len(set(values)) == n_slots
    assert sum(1 for _r, v in results if v is None) == n_workers - n_slots
    for rid, v in results:
        if v is None:
            assert st0.get_record(rid) is None and st0.reservation(rid) is None


# -- create ---------------------------------------------------------------------------------


def port_decl(lo: int, hi: int, **extra: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "variables": [
            {"name": "PORT", "file": ".env.local", "integer": {"min": lo, "max": hi, **extra}}
        ],
    }


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    world = CW(tmp_path, private_home).build()
    (world.clone / ".env.local").write_text("PORT=3000\nDB_NAME=app\n")
    with (world.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.local\n")
    return world


def setup_repo(w: CW, decl_: dict[str, Any]) -> None:
    push_files(w, {".gitignore": ".env.local\n"})
    opt_in(w, declaration=decl_)


def test_create_reserves_values_in_the_creating_transaction_and_never_the_main_one(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_repo(w, port_decl(3000, 3001))
    r = w.create(capsys, "--name", "one")
    assert r.code == 0, r.out
    rid = r.json()["record"]["id"]
    rows = w.rows("SELECT * FROM setup_values")
    assert [(x["record_id"], x["name"], x["file"], x["value"]) for x in rows] == [
        (rid, "PORT", ".env.local", "3001")
    ]
    res = w.rows("SELECT * FROM setup_reservations")
    assert (
        len(res) == 1 and res[0]["repo"] == REPO and res[0]["started"] == 1
    )  # the env file was written
    # every name the main checkout's listed env file assigns (a script's environment drops them)
    assert json.loads(res[0]["main_names"]) == ["DB_NAME", "PORT"]
    # the main checkout's 3000 is never issued and 3001 is reserved: nothing is left
    again = w.create(capsys, "--name", "two")
    assert again.code == 12 and cause(again) == "values_exhausted"
    assert again.json()["error"]["details"]["variable"] == "PORT"
    assert w.count("records") == 1 and w.count("setup_reservations") == 1


def test_an_exhausted_range_leaves_nothing_half_made(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_repo(w, port_decl(3000, 3000))  # the only value is the main checkout's
    before = w.snapshot()
    r = w.create(capsys, "--name", "none")
    assert r.code == 12 and cause(r) == "values_exhausted"
    assert w.count("setup_reservations") == 0 and w.count("setup_values") == 0
    assert_nothing_left(w)
    assert w.snapshot()["refs"] == before["refs"]
    assert w.snapshot()["admin"] == before["admin"]


def test_a_port_held_by_an_unrelated_process_is_skipped_by_create(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    s, port = listener()
    try:
        setup_repo(w, port_decl(port, port, skip_used_ports=True))
        r = w.create(capsys, "--name", "held")
        assert r.code == 12 and cause(r) == "values_exhausted"
        assert w.count("records") == 0
    finally:
        s.close()
    r2 = w.create(capsys, "--name", "free")  # exactly that socket is closed now
    assert r2.code == 0, r2.out
    assert w.rows("SELECT value FROM setup_values")[0]["value"] == str(port)


def test_values_are_unique_across_repos_for_one_state_database(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    # 3000 is the main checkout's; the first create takes one of the two others, another repo's
    # reservation holds the last: a third create finds the range full
    setup_repo(w, port_decl(3000, 3002))
    first = w.create(capsys, "--name", "first")
    assert first.code == 0, first.out
    taken = w.rows("SELECT value FROM setup_values")[0]["value"]
    left = "3001" if taken == "3002" else "3002"
    c = sqlite3.connect(w.db)
    c.execute(
        "insert into setup_reservations(record_id, repo, path, commands, main_names, scripts,"
        " started, created) values ('wt-zzzzzzzz','other','/o','{}','[]',1,0,'t')"
    )
    c.execute("insert into setup_values values ('wt-zzzzzzzz','P','.env',?)", (left,))
    c.commit()
    c.close()
    r = w.create(capsys, "--name", "x")
    assert r.code == 12 and cause(r) == "values_exhausted"


@pytest.mark.parametrize(
    ("env", "what"),
    [
        ("DB_NAME=app\n", "missing"),
        ("PORT=3000\nPORT=3001\n", "twice"),
        ("PORT=3000 # c\nexport PORT=1\n", "twice_export"),
        ("PORT=a b\n", "unparseable"),
    ],
)
def test_each_listed_name_must_appear_exactly_once_in_the_main_env_file(
    w: CW, capsys: pytest.CaptureFixture[str], env: str, what: str
) -> None:
    setup_repo(w, port_decl(3100, 3200))
    (w.clone / ".env.local").write_text(env)
    r = w.create(capsys, "--name", what)
    assert r.code == 12 and cause(r) == "env_file", r.out
    assert_nothing_left(w)
    assert w.count("setup_reservations") == 0


def test_a_missing_main_env_file_is_env_file(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    setup_repo(w, port_decl(3100, 3200))
    (w.clone / ".env.local").unlink()
    r = w.create(capsys, "--name", "gone")
    assert r.code == 12 and cause(r) == "env_file"
    assert_nothing_left(w)


def test_the_main_env_files_are_only_read(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    setup_repo(w, port_decl(3100, 3200))
    f = w.clone / ".env.local"
    before = (f.read_bytes(), f.stat().st_mtime_ns, f.stat().st_mode)
    assert w.create(capsys, "--name", "ro").code == 0
    assert (f.read_bytes(), f.stat().st_mtime_ns, f.stat().st_mode) == before


def test_an_identifier_value_is_reserved_and_main_value_never_issued(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_repo(
        w,
        {
            "version": 1,
            "variables": [
                {"name": "DB_NAME", "file": ".env.local", "identifier": {"min_length": 10}},
                {"name": "PORT", "file": ".env.local", "integer": {"min": 3100, "max": 3199}},
            ],
        },
    )
    r = w.create(capsys, "--name", "both")
    assert r.code == 0, r.out
    vals = {x["name"]: x["value"] for x in w.rows("SELECT name, value FROM setup_values")}
    assert len(vals["DB_NAME"]) == 10 and vals["DB_NAME"][0].isalpha() and vals["DB_NAME"] != "app"
    assert 3100 <= int(vals["PORT"]) <= 3199


def test_a_declaration_with_only_scripts_still_stores_a_reservation_with_its_commands(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_repo(
        w, {"version": 1, "scripts": {"pre-remove": {"run": ["./down.sh", "--x"], "timeout": 30}}}
    )
    r = w.create(capsys, "--name", "scr")
    # ./down.sh is not a file of the commit, but pre-remove is read from the worktree later
    assert r.code == 0, r.out
    res = w.rows("SELECT * FROM setup_reservations")[0]
    assert json.loads(res["commands"]) == {
        "pre-remove": {"run": ["./down.sh", "--x"], "timeout": 30}
    }
    assert w.count("setup_values") == 0


def test_no_bootstrap_is_stored_as_scripts_disabled(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_repo(w, port_decl(3100, 3200))
    assert w.create(capsys, "--name", "nb", "--no-bootstrap").code == 0
    assert w.rows("SELECT scripts FROM setup_reservations")[0]["scripts"] == 0


def test_a_repo_that_is_not_opted_in_probes_and_reserves_nothing(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(_: int) -> bool:
        raise AssertionError("probed")

    monkeypatch.setattr(setupvalues, "port_free", boom)
    push_files(w, {".worktree": json.dumps(port_decl(3100, 3200, skip_used_ports=True))})
    assert w.create(capsys, "--name", "plain").code == 0
    assert w.count("setup_reservations") == 0 and w.count("setup_values") == 0


def test_a_failed_add_before_setup_started_releases_the_values(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl import worktrees

    setup_repo(w, port_decl(3100, 3200))

    def fail(*a: Any, **k: Any) -> None:
        raise WtctlError("create_failed", "git refused")

    monkeypatch.setattr(worktrees, "worktree_add", fail)
    r = w.create(capsys, "--name", "bad")
    assert r.code == 12
    assert w.count("records") == 0
    assert w.count("setup_reservations") == 0 and w.count("setup_values") == 0  # nothing started


# -- the embedded warning -------------------------------------------------------------------


def test_create_warns_when_a_line_embeds_the_main_identifier_without_the_value(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_repo(
        w,
        {
            "version": 1,
            "variables": [{"name": "DB_NAME", "file": ".env.local", "identifier": {}}],
        },
    )
    (w.clone / ".env.local").write_text("DB_NAME=maindb\nURL=postgres://h/maindb\n")
    r = w.create(capsys, "--name", "emb")
    assert r.code == 0, r.out
    warns = [x for x in r.json().get("warnings", []) if "setup_value_embedded" in x]
    assert len(warns) == 1 and ".env.local" in warns[0] and "DB_NAME" in warns[0]
    assert "maindb" not in warns[0]


def test_create_does_not_warn_without_an_embedding_line(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    setup_repo(
        w,
        {"version": 1, "variables": [{"name": "DB_NAME", "file": ".env.local", "identifier": {}}]},
    )
    (w.clone / ".env.local").write_text("DB_NAME=maindb\n# maindb\n")
    r = w.create(capsys, "--name", "noemb")
    assert not [x for x in r.json().get("warnings", []) if "setup_value_embedded" in x]


def test_validate_warns_with_the_code_and_key(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    push_files(w, {".gitignore": ".env.local\n"})
    opt_in(
        w,
        declaration={
            "version": 1,
            "variables": [{"name": "DB_NAME", "file": ".env.local", "identifier": {}}],
        },
    )
    (w.clone / ".env.local").write_text("DB_NAME=maindb\nURL=postgres://h/maindb\n")
    w.g(["pull", "-q"])
    r = w.cli(capsys, "validate")
    assert r.code == 0, r.out
    ws = [x for x in r.json()["warnings"] if x["code"] == "setup_value_embedded"]
    assert len(ws) == 1 and ws[0]["key"].endswith("DB_NAME") and "maindb" not in ws[0]["message"]
    # and a missing name in the main env file is config_invalid, as create's env_file is
    (w.clone / ".env.local").write_text("OTHER=1\n")
    bad = w.cli(capsys, "validate")
    assert bad.code == 2
    assert SimpleNamespace  # keep the import used when the module changes


# -- round 1 review fixes -------------------------------------------------------------------


def test_a_failure_after_worktree_add_with_the_unwind_done_releases_the_values(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from wtctl.commands.create import Creator

    real = Creator._load_setup
    moved_to = w.g(["rev-parse", "local-b~1"])

    def load_then_move(self: Creator, plan: Any, lease: Any) -> None:
        real(self, plan, lease)
        w.g(["update-ref", "refs/heads/local-b", moved_to])

    monkeypatch.setattr(Creator, "_load_setup", load_then_move)
    setup_repo(w, port_decl(3100, 3200))
    r = w.create(capsys, "--name", "moved", "--branch", "local-b")
    assert r.code == 12, r.out
    assert w.count("records") == 0
    assert w.count("setup_reservations") == 0 and w.count("setup_values") == 0


def test_delete_record_can_release_the_unstarted_reservation_in_one_transaction(
    tmp_path: Path,
) -> None:
    st = make_state(tmp_path)
    insert(st, "wt-aaaaaaaa", request([("P", ".env", "1")]))
    insert(st, "wt-bbbbbbbb", request([("P", ".env", "2")]))
    insert(st, "wt-cccccccc", request([("P", ".env", "3")]))
    st.mark_setup_started("wt-bbbbbbbb")
    assert st.delete_record("wt-aaaaaaaa", expected="creating", release_unstarted=True)
    assert st.reservation("wt-aaaaaaaa") is None and not st.reserved_value("1")
    # a started reservation is never released
    assert st.delete_record("wt-bbbbbbbb", expected="creating", release_unstarted=True)
    assert st.reservation("wt-bbbbbbbb") is not None
    # a record that is not in the expected state is neither deleted nor released
    assert not st.delete_record("wt-cccccccc", expected="partial", release_unstarted=True)
    assert st.reservation("wt-cccccccc") is not None


def test_main_keys_survive_a_huge_digit_string() -> None:
    keys = setupvalues.main_keys(["0" * 10 + "9" * 5000])
    assert "9" * 5000 in keys


@pytest.mark.parametrize(
    "spelling",
    [
        "3000",
        "03000",
        " 3000 ",
        "+3000",
        "3_000",
        "0x0BB8",
        "0o5670",
        "0b101110111000",
        "3000.0",
        "3e3",
        "3.0E+3",
        "\uff13\uff10\uff10\uff10",  # fullwidth digits (NFKC)
        "\u0663\u0660\u0660\u0660",  # arabic-indic digits
    ],
)
def test_main_keys_cover_every_spelling_of_the_port(spelling: str) -> None:
    assert "3000" in setupvalues.main_keys([spelling])


def test_main_keys_do_not_crash_on_hostile_numbers() -> None:
    for v in ["1e999999999", "9" * 5000 + ".0", "0x" + "f" * 5000, "-", "_", "1__0", "nan", "inf"]:
        setupvalues.main_keys([v])


def test_port_free_only_ignores_a_missing_family_not_other_socket_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def emfile(*a: Any, **k: Any) -> socket.socket:
        raise OSError(24, "too many open files")

    monkeypatch.setattr(socket, "socket", emfile)
    assert setupvalues.port_free(40000) is False


def test_port_free_ignores_unsupported_protocol_too(monkeypatch: pytest.MonkeyPatch) -> None:
    real = socket.socket

    def no_v6(family: int = socket.AF_INET, *a: Any, **k: Any) -> socket.socket:
        if family == socket.AF_INET6:
            raise OSError(93, "protocol not supported")
        return real(family, *a, **k)

    monkeypatch.setattr(socket, "socket", no_v6)
    s, port = listener()
    s.close()
    assert setupvalues.port_free(port) is True


@pytest.mark.parametrize(
    "text",
    [
        "\ufeffPORT=3000\n",  # a BOM hides the first assignment
        "PORT=3000\nOTHER=a\x00b\n",  # NUL
        'PORT=3000\nX="a\nPORT=4000"\n',  # a quoted value spanning lines
        "PORT=3000\nexport X='a\nb'\n",
    ],
)
def test_env_text_that_could_hide_an_assignment_is_refused(text: str) -> None:
    with pytest.raises(SetupError) as e:
        parse(text, "PORT")
    assert e.value.cause == "env_file"
    assert "3000" not in e.value.message and "4000" not in e.value.message


@pytest.mark.parametrize("line", ["PORT=${BASE}", "PORT=$BASE", "PORT=`echo 1`", "PORT=3$0"])
def test_a_listed_unquoted_value_with_a_dollar_or_backtick_is_refused(line: str) -> None:
    with pytest.raises(SetupError) as e:
        parse(f"{line}\n", "PORT")
    assert e.value.cause == "env_file" and "PORT" in e.value.message


def test_a_dollar_in_an_unlisted_line_or_a_quoted_value_is_fine() -> None:
    assert parse('X=$Y\nPORT="3$0"\n', "PORT") == {"PORT": "3$0"}


def test_the_embedded_message_stays_within_the_schema_limit_for_a_long_path() -> None:
    msg = setupenv.embedded_message("d/" * 512, "V" * 64)
    assert len(msg) <= 400
    assert "..." in msg
    assert len(setupenv.embedded_message("\x1b" * 1024, "V" * 64)) <= 400
    assert len(setupenv.embedded_message("\x1b" * 1024, "\x1b" * 64)) <= 400
    assert len(setupenv.embedded_message("d/" * 512, "V" * 1000)) <= 400


def test_the_embedded_message_names_the_variable() -> None:
    msg = setupenv.embedded_message(".env", "DATABASE_NAME")
    assert ".env" in msg and "DATABASE_NAME" in msg


@pytest.mark.parametrize("line", ['A="x\\"', 'A="x\\\\\\"'])
def test_a_quote_closed_only_by_an_escape_is_unclosed(line: str) -> None:
    with pytest.raises(SetupError) as e:
        parse(f"{line}\nPORT=3000\n", "PORT")
    assert e.value.cause == "env_file" and "A" in e.value.message
    assert "3000" not in e.value.message


def test_closed_quoted_values_with_backslashes_still_parse() -> None:
    assert parse('A="C:\\\\dir"\nB="a\\"b"\nPORT=3000\n', "PORT") == {"PORT": "3000"}


def test_validate_reads_a_symlinked_configured_clone(
    w: CW, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    push_files(w, {".gitignore": ".env.local\n"})
    opt_in(
        w,
        declaration={
            "version": 1,
            "variables": [{"name": "DB_NAME", "file": ".env.local", "identifier": {}}],
        },
    )
    (w.clone / ".env.local").write_text("DB_NAME=maindb\nURL=postgres://h/maindb\n")
    w.g(["pull", "-q"])
    link = tmp_path / "clone-link"
    link.symlink_to(w.clone)
    w.repo_cfg["clone"] = str(link)
    r = w.cli(capsys, "validate")
    assert r.code == 0, r.out
    assert [x for x in r.json()["warnings"] if x["code"] == "setup_value_embedded"]
