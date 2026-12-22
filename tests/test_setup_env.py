"""Setup env files (issue #129): rewriting the listed lines, writing the worktree's copies, the
exact-path exemption at removal, and ``copy_env`` leaving them alone."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import CW
from tests.removallib import RW
from tests.schemacheck import validate
from tests.test_setup_create_validate import cause, opt_in, push_files
from wtctl import fsafe, setupenv
from wtctl.commands.create import Creator
from wtctl.setupload import SetupError

# -- rewriting ------------------------------------------------------------------------------


def rw(text: str, **values: str) -> str:
    return setupenv.rewrite_values(text, values, "f")


@pytest.mark.parametrize(
    ("line", "want"),
    [
        ("PORT=3000", "PORT=4000"),
        ("PORT = 3000", "PORT = 4000"),
        ("export PORT=3000", "export PORT=4000"),
        ('  export   PORT = "3000"  # main', '  export   PORT = "4000"  # main'),
        ("PORT='3000'#x", None),  # a comment touching the value is refused
        ("PORT='3000'\t# c", "PORT='4000'\t# c"),
        ("PORT=3000 # keep me", "PORT=4000 # keep me"),
        ("PORT=", "PORT=4000"),
        ('PORT=""', 'PORT="4000"'),
        ("PORT=3000\r", "PORT=4000\r"),
    ],
)
def test_only_the_value_is_replaced(line: str, want: str | None) -> None:
    text = f"# head\nA=1\n{line}\nB='x y' # c\n"
    if want is None:
        with pytest.raises(SetupError):
            rw(text, PORT="4000")
        return
    assert rw(text, PORT="4000") == f"# head\nA=1\n{want}\nB='x y' # c\n"


def test_a_backslash_is_literal_in_single_quotes_of_a_line_that_is_not_listed() -> None:
    assert rw("DIR='C:\\temp\\'\nPORT=1\n", PORT="2") == "DIR='C:\\temp\\'\nPORT=2\n"


def test_a_backslash_still_escapes_in_double_quotes_of_a_line_that_is_not_listed() -> None:
    with pytest.raises(SetupError):  # the quote is escaped, so it never closes on the line
        rw('DIR="a\\"\nPORT=1\n', PORT="2")
    assert rw('DIR="a\\" b"\nPORT=1\n', PORT="2") == 'DIR="a\\" b"\nPORT=2\n'


def test_the_rest_of_an_unquoted_value_is_replaced() -> None:
    assert rw("PORT=3000;x\n", PORT="4000") == "PORT=4000\n"


def test_no_trailing_newline_crlf_and_unicode_are_kept() -> None:
    assert rw("A=\u00e9\r\nPORT=3000\r\nB=\u4e2d", PORT="9") == "A=\u00e9\r\nPORT=9\r\nB=\u4e2d"
    assert rw("PORT=3000", PORT="9") == "PORT=9"


def test_a_huge_other_line_is_kept_byte_for_byte() -> None:
    big = "X=" + "a" * 600_000
    assert rw(f"{big}\nPORT=1\n", PORT="2") == f"{big}\nPORT=2\n"


def test_several_names_in_one_file() -> None:
    assert rw("A=1\nB=2\nC=3\n", A="x", C="y") == "A=x\nB=2\nC=y\n"


@pytest.mark.parametrize(
    "text",
    [
        "PORT=1\nPORT=2\n",  # duplicate
        "PORT=1\nexport PORT=2\n",
        "A=1\n",  # missing
        "\ufeffPORT=1\n",  # byte-order mark
        "PORT=1\n\x00\n",  # NUL
        'PORT="open\nB=1\n',  # a quote over the line break
        "PORT=$HOME\n",
    ],
)
def test_a_file_that_does_not_state_each_name_once_is_refused(text: str) -> None:
    with pytest.raises(SetupError) as e:
        rw(text, PORT="4000")
    assert e.value.cause == "env_file"


@pytest.mark.parametrize("value", ["", "a b", "a'b", 'a"b', "a#b", "a$b", "a`b", "a\\b", "a\nb"])
def test_a_value_that_could_not_be_written_safely_is_refused(value: str) -> None:
    with pytest.raises(SetupError):
        rw("PORT=1\n", PORT=value)


def test_a_line_that_only_looks_like_the_name_is_not_rewritten() -> None:
    text = "PORT_X=1\n# PORT=1\nPORT=2\nXPORT=3\n"
    assert rw(text, PORT="9") == "PORT_X=1\n# PORT=1\nPORT=9\nXPORT=3\n"


def test_assigns_any() -> None:
    assert setupenv.assigns_any(b"A=1\n  export PORT = 3\n", ["PORT"])
    assert not setupenv.assigns_any(b"# PORT=1\nPORT_2=1\nA='PORT=1'\n", ["PORT"])
    assert not setupenv.assigns_any(b"\xff\xfe PORT\n", ["PORT"])


# -- writing the files ----------------------------------------------------------------------


class Main:
    """A main checkout and a worktree directory, as plain directories."""

    def __init__(self, tmp: Path) -> None:
        self.main = tmp / "main"
        self.wt = tmp / "wt"
        self.main.mkdir()
        self.wt.mkdir()
        self.started = 0

    def checksum(self) -> dict[str, tuple[str, int, int]]:
        out = {}
        for p in sorted(self.main.rglob("*")):
            if p.is_file() and not p.is_symlink():
                st = p.stat()
                out[str(p)] = (
                    hashlib.sha256(p.read_bytes()).hexdigest(),
                    st.st_mtime_ns,
                    st.st_mode,
                )
        return out

    def mark(self) -> None:
        self.started += 1

    def write(self, values: list[dict[str, str]], **kw: Any) -> list[str]:
        kw.setdefault("main_values", None)
        with fsafe.open_anchor(str(self.wt), expected=None) as anchor:
            return setupenv.write_env_files(
                str(self.main), anchor, values, mark_started=self.mark, **kw
            )


@pytest.fixture
def m(tmp_path: Path) -> Main:
    return Main(tmp_path)


def row(name: str, value: str, file: str = ".env") -> dict[str, str]:
    return {"name": name, "file": file, "value": value}


def test_the_copy_has_the_new_values_the_mode_and_the_main_file_is_untouched(m: Main) -> None:
    f = m.main / ".env"
    f.write_text("A=1\nPORT=3000 # p\n")
    f.chmod(0o640)
    os.utime(f, ns=(10**18, 10**18))
    before = m.checksum()
    assert m.write([row("PORT", "4000")]) == [".env"]
    assert m.checksum() == before
    copy = m.wt / ".env"
    assert copy.read_text() == "A=1\nPORT=4000 # p\n"
    assert stat.S_IMODE(copy.stat().st_mode) == 0o640
    assert m.started == 1


def test_mode_0600_is_preserved_whatever_the_umask(m: Main) -> None:
    (m.main / ".env").write_text("PORT=1\n")
    (m.main / ".env").chmod(0o600)
    old = os.umask(0o077)
    try:
        m.write([row("PORT", "2")])
    finally:
        os.umask(old)
    assert stat.S_IMODE((m.wt / ".env").stat().st_mode) == 0o600
    (m.main / ".env").chmod(0o755)
    (m.wt / ".env").unlink()
    m.write([row("PORT", "2")])
    assert stat.S_IMODE((m.wt / ".env").stat().st_mode) == 0o755


def test_nested_and_unicode_paths_are_written(m: Main) -> None:
    (m.main / "conf" / "d\u00e9j\u00e0").mkdir(parents=True)
    (m.main / "conf" / "d\u00e9j\u00e0" / ".env").write_text("PORT=1\n")
    m.write([row("PORT", "7", "conf/d\u00e9j\u00e0/.env")])
    assert (m.wt / "conf" / "d\u00e9j\u00e0" / ".env").read_text() == "PORT=7\n"


@pytest.mark.parametrize("what", ["missing", "symlink", "dir", "hardlink", "bom", "nul", "latin1"])
def test_an_unusable_source_is_refused_before_anything_is_started_or_written(
    m: Main, what: str
) -> None:
    (m.main / "ok").write_text("PORT=1\n")
    src = m.main / ".env"
    if what == "symlink":
        src.symlink_to("ok")
    elif what == "dir":
        src.mkdir()
    elif what == "hardlink":
        src.hardlink_to(m.main / "ok")
    elif what == "bom":
        src.write_bytes(b"\xef\xbb\xbfPORT=1\n")
    elif what == "nul":
        src.write_bytes(b"PORT=1\n\x00")
    elif what == "latin1":
        src.write_bytes(b"PORT=1\n#\xe9\n")
    with pytest.raises(SetupError) as e:
        m.write([row("PORT", "2"), row("PORT", "2", "ok")])
    assert e.value.cause == "env_file"
    assert m.started == 0 and not list(m.wt.iterdir())


def test_a_symlinked_source_parent_is_refused(m: Main, tmp_path: Path) -> None:
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / ".env").write_text("PORT=1\n")
    (m.main / "conf").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(SetupError):
        m.write([row("PORT", "2", "conf/.env")])
    assert m.started == 0


def test_a_main_file_that_changed_since_it_was_read_is_refused(m: Main) -> None:
    (m.main / ".env").write_text("PORT=3000\n")
    with pytest.raises(SetupError) as e:
        m.write([row("PORT", "2")], main_values={"PORT": "3001"})
    assert "changed" in e.value.message and m.started == 0 and not list(m.wt.iterdir())


def test_a_target_that_exists_is_refused_and_left_alone(m: Main) -> None:
    (m.main / ".env").write_text("PORT=1\n")
    (m.wt / ".env").write_text("mine\n")
    with pytest.raises(fsafe.FsafeError) as e:
        m.write([row("PORT", "2")])
    assert e.value.kind == "exists"
    assert (m.wt / ".env").read_text() == "mine\n"


def test_a_symlink_at_the_target_is_never_followed(m: Main, tmp_path: Path) -> None:
    (m.main / ".env").write_text("PORT=1\n")
    victim = tmp_path / "victim"
    victim.write_text("keep")
    (m.wt / ".env").symlink_to(victim)
    with pytest.raises(fsafe.FsafeError):
        m.write([row("PORT", "2")])
    assert victim.read_text() == "keep" and (m.wt / ".env").is_symlink()
    (m.wt / ".env").unlink()
    (m.wt / ".env").symlink_to(tmp_path / "dangling")  # even a dangling one
    with pytest.raises(fsafe.FsafeError):
        m.write([row("PORT", "2")])
    assert not (tmp_path / "dangling").exists()


def test_a_symlinked_or_escaping_destination_parent_is_refused(m: Main, tmp_path: Path) -> None:
    (m.main / "conf").mkdir()
    (m.main / "conf" / ".env").write_text("PORT=1\n")
    out = tmp_path / "outside"
    out.mkdir()
    (m.wt / "conf").symlink_to(out)
    with pytest.raises(fsafe.FsafeError):
        m.write([row("PORT", "2", "conf/.env")])
    assert not list(out.iterdir())


def test_a_destination_directory_at_the_listed_path_is_refused(m: Main) -> None:
    (m.main / ".env").write_text("PORT=1\n")
    (m.wt / ".env").mkdir()
    with pytest.raises(fsafe.FsafeError):
        m.write([row("PORT", "2")])


def test_a_failed_write_leaves_no_partial_file(m: Main, monkeypatch: pytest.MonkeyPatch) -> None:
    (m.main / ".env").write_text("PORT=1\n")

    def boom(fd: int, data: Any) -> int:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "write", boom)
    with pytest.raises(OSError):
        m.write([row("PORT", "2")])
    monkeypatch.undo()
    assert not (m.wt / ".env").exists() and m.started == 1


def test_a_new_parent_directory_of_an_env_file_follows_the_umask(m: Main) -> None:
    (m.main / "apps" / "web").mkdir(parents=True)
    (m.main / "apps" / "web" / ".env").write_text("PORT=1\n")
    old = os.umask(0o022)
    try:
        m.write([row("PORT", "2", "apps/web/.env")])
    finally:
        os.umask(old)
    for d in ("apps", "apps/web"):
        assert stat.S_IMODE((m.wt / d).stat().st_mode) == 0o755


# -- create ---------------------------------------------------------------------------------

ENV = "# main\nPORT=3000 # port\nDB_NAME='maindb'\nKEEP=\"x y\"\n"
DECL = {
    "version": 1,
    "variables": [
        {"name": "PORT", "file": ".env.local", "integer": {"min": 3100, "max": 3200}},
        {"name": "DB_NAME", "file": ".env.local", "identifier": {}},
    ],
}


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    world = CW(tmp_path, private_home).build()
    (world.clone / ".env.local").write_text(ENV)
    (world.clone / ".env.local").chmod(0o640)
    with (world.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.local\n")
    push_files(world, {".gitignore": ".env.local\n"})
    opt_in(world, declaration=DECL)
    return world


def reserved(w: CW) -> dict[str, str]:
    return {r["name"]: r["value"] for r in w.rows("SELECT name, value FROM setup_values")}


def test_create_writes_the_env_file_with_the_reserved_values(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    main = w.clone / ".env.local"
    before = (main.read_bytes(), main.stat().st_mtime_ns)
    r = w.create(capsys, "--name", "one")
    assert r.code == 0, r.out
    wt = Path(r.json()["record"]["path"])
    vals = reserved(w)
    assert vals["PORT"] != "3000" and vals["DB_NAME"] != "maindb"
    text = (wt / ".env.local").read_text()
    assert (
        text == f"# main\nPORT={vals['PORT']} # port\nDB_NAME='{vals['DB_NAME']}'\nKEEP=\"x y\"\n"
    )
    assert stat.S_IMODE((wt / ".env.local").stat().st_mode) == 0o640
    assert (main.read_bytes(), main.stat().st_mtime_ns) == before
    assert w.rows("SELECT started FROM setup_reservations")[0]["started"] == 1
    assert w.g(["status", "--porcelain"], wt) == ""  # git-ignored: no dirt


def test_no_bootstrap_still_writes_the_env_files(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    r = w.create(capsys, "--name", "nb", "--no-bootstrap")
    assert r.code == 0, r.out
    assert (
        "PORT=" + reserved(w)["PORT"]
        in (Path(r.json()["record"]["path"]) / ".env.local").read_text()
    )


def test_two_worktrees_get_different_values(w: CW, capsys: pytest.CaptureFixture[str]) -> None:
    a = w.create(capsys, "--name", "a")
    b = w.create(capsys, "--name", "b")
    assert a.code == b.code == 0
    ta = (Path(a.json()["record"]["path"]) / ".env.local").read_text()
    tb = (Path(b.json()["record"]["path"]) / ".env.local").read_text()
    assert ta != tb


def test_a_failure_before_the_first_write_keeps_the_worktree_with_setup_failed(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*a: Any, **k: Any) -> str:
        raise SetupError("env file .env.local: nope", "env_file")

    monkeypatch.setattr(setupenv, "rewrite_values", refuse)
    r = w.create(capsys, "--name", "bad")
    assert r.code == 12 and cause(r) == "setup_failed"
    validate("wtctl/cli/error.json", r.json())
    d = r.json()["error"]["details"]
    assert d["stage"] == "env-files" and "unwound" not in d
    # the worktree is kept, `active`, with setup.state failed; nothing was started, so no teardown
    assert d["teardown"] == {"state": "none", "results": []}
    assert Path(d["record"]["path"]).is_dir() and d["record"]["state"] == "active"
    held = w.rows("SELECT started, setup_state, teardown, env_ready FROM setup_reservations")
    assert [tuple(x) for x in held] == [(0, "failed", "none", 0)]
    assert not (Path(d["record"]["path"]) / ".env.local").exists()


def test_a_failure_after_setup_started_keeps_the_worktree_and_the_reservation(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*a: Any, **k: Any) -> None:
        raise OSError(13, "Permission denied")

    monkeypatch.setattr(setupenv, "_create_dest", boom)
    r = w.create(capsys, "--name", "late")
    assert r.code == 12 and cause(r) == "setup_failed", r.out
    validate("wtctl/cli/error.json", r.json())
    d = r.json()["error"]["details"]
    assert d["stage"] == "env-files" and d["record"]["state"] == "active"
    assert w.count("records") == 1
    assert w.g(["worktree", "list", "--porcelain"]).count("worktree ") == 2
    # started with no file written; no teardown script is declared: done, kept with its record
    held = w.rows("SELECT started, setup_state, teardown, env_ready FROM setup_reservations")
    assert [tuple(x) for x in held] == [(1, "failed", "done", 0)]


def test_a_main_file_that_changed_during_create_fails_it_before_writing(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    real = setupenv.read_env_file_mode
    calls: list[int] = []

    def changed(anchor: Any, rel: str) -> tuple[bytes, int]:
        data, mode = real(anchor, rel)
        calls.append(1)
        if len(calls) == 1:  # the first read is the create's own check
            return data, mode
        return data.replace(b"PORT=3000", b"PORT=3001"), mode

    monkeypatch.setattr(setupenv, "read_env_file_mode", changed)
    r = w.create(capsys, "--name", "race")
    assert r.code == 12 and cause(r) == "setup_failed"
    # nothing was written and nothing started; the worktree is kept with setup.state failed
    d = r.json()["error"]["details"]
    assert d["stage"] == "env-files" and d["record"]["state"] == "active"
    assert not (Path(d["record"]["path"]) / ".env.local").exists()
    held = w.rows("SELECT started, setup_state FROM setup_reservations")
    assert [tuple(x) for x in held] == [(0, "failed")]


def test_copy_env_never_copies_a_listed_file_or_one_that_assigns_a_listed_name(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    (w.clone / ".env.other").write_text("PORT=3000\n")  # competes with the listed name
    (w.clone / ".env.fine").write_text("TOKEN=1\n")
    with (w.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.other\n.env.fine\n")
    w.repo_cfg["copy_env"] = [".env.*"]
    push_files(w, {".gitignore": ".env.*\n"})
    r = w.create(capsys, "--name", "ce", "--copy-env")
    assert r.code == 0, r.out
    wt = Path(r.json()["record"]["path"])
    assert (wt / ".env.fine").read_text() == "TOKEN=1\n"
    assert not (wt / ".env.other").exists()
    assert "PORT=" + reserved(w)["PORT"] in (wt / ".env.local").read_text()  # not overwritten
    warns = " ".join(r.json().get("warnings", []))
    assert ".env.other" in warns and "assigns a worktree setup variable" in warns


def test_a_repo_that_is_not_opted_in_copies_env_as_before(
    w: CW, capsys: pytest.CaptureFixture[str]
) -> None:
    del w.repo_cfg["setup"]
    w.repo_cfg["copy_env"] = [".env.local"]
    r = w.create(capsys, "--name", "plain", "--copy-env")
    assert r.code == 0, r.out
    assert (Path(r.json()["record"]["path"]) / ".env.local").read_text() == ENV
    assert w.count("setup_reservations") == 0


# -- removal --------------------------------------------------------------------------------


@pytest.fixture
def rwld(tmp_path: Path, private_home: Path, inproc: Any) -> RW:  # noqa: ARG001
    world = RW(tmp_path, private_home)
    world.build()
    (world.clone / ".env.local").write_text(ENV)
    with (world.clone / ".git" / "info" / "exclude").open("a") as f:
        f.write(".env.local\n")
    push_files(world, {".gitignore": ".env.local\nother.secret\n"})
    opt_in(world, declaration=DECL)
    return world


def ignored(d: dict[str, Any]) -> list[str]:
    return [x["path"] for x in d["checks"]["ignored"]["details"]]


def test_an_unchanged_worktree_does_not_refuse_because_of_its_env_file(
    rwld: RW, capsys: pytest.CaptureFixture[str]
) -> None:
    rwld.start_built(capsys, bootstrap=False)
    assert (rwld.wt / ".env.local").exists()
    d = rwld.st(capsys)
    assert d["checks"]["ignored"]["status"] == "pass", d["checks"]["ignored"]


def test_the_exemption_is_by_path_not_by_content(
    rwld: RW, capsys: pytest.CaptureFixture[str]
) -> None:
    rwld.start_built(capsys, bootstrap=False)
    (rwld.wt / ".env.local").write_text("rewritten by a script\n" * 1000)
    assert rwld.st(capsys)["checks"]["ignored"]["status"] == "pass"


def test_other_ignored_files_are_still_dirt(rwld: RW, capsys: pytest.CaptureFixture[str]) -> None:
    rwld.start_built(capsys, bootstrap=False)
    (rwld.wt / "other.secret").write_text("k")
    assert ignored(rwld.st(capsys)) == ["other.secret"]


def test_a_symlink_in_place_of_the_env_file_is_not_exempt(
    rwld: RW, capsys: pytest.CaptureFixture[str]
) -> None:
    rwld.start_built(capsys, bootstrap=False)
    (rwld.wt / ".env.local").unlink()
    target = rwld.wt.parent / "elsewhere"
    target.write_text("x")
    (rwld.wt / ".env.local").symlink_to(target)
    assert ignored(rwld.st(capsys)) == [".env.local"]


def test_a_directory_in_place_of_the_env_file_is_not_exempt(
    rwld: RW, capsys: pytest.CaptureFixture[str]
) -> None:
    rwld.start_built(capsys, bootstrap=False)
    (rwld.wt / ".env.local").unlink()
    (rwld.wt / ".env.local").mkdir()
    (rwld.wt / ".env.local" / "x").write_text("x")
    assert ".env.local/" in ignored(rwld.st(capsys))


def test_a_tracked_env_file_still_refuses_as_tracked(
    rwld: RW, capsys: pytest.CaptureFixture[str]
) -> None:
    rwld.start_built(capsys, bootstrap=False)
    rwld.g(["add", "-f", ".env.local"], rwld.wt)
    d = rwld.st(capsys)
    assert d["checks"]["tracked"]["status"] == "fail"


def test_without_setup_the_same_ignored_file_is_dirt(
    tmp_path: Path, private_home: Path, inproc: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    world = RW(tmp_path, private_home)
    world.build()
    push_files(world, {".gitignore": ".env.local\n"})
    world.start_built(capsys, bootstrap=False)
    (world.wt / ".env.local").write_text("x")
    assert ignored(world.st(capsys)) == [".env.local"]


def test_a_failure_after_the_env_files_were_written_unwinds_and_keeps_the_reservation(
    w: CW, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    main = w.clone / ".env.local"
    before = (main.read_bytes(), main.stat().st_mtime_ns)
    written: list[Path] = []
    real = setupenv.write_env_files

    def record_write(*a: Any, **k: Any) -> list[str]:
        out = real(*a, **k)
        written.extend(Path(w.clone.parent).rglob(".env.local"))
        return out

    def later(self: Any, record: Any, plan: Any, rlease: Any) -> None:
        raise self._unwind_added(
            record,
            rlease,
            what="a later step failed",
            details={"cause": "baseline_incomplete"},
            message=lambda text: text,
            step="the baseline step",
        )

    monkeypatch.setattr(setupenv, "write_env_files", record_write)
    monkeypatch.setattr(Creator, "_baseline", later)
    r = w.create(capsys, "--name", "late2")
    assert r.code == 12 and cause(r) == "baseline_incomplete", r.out
    assert any(p != main for p in written)  # the files were really written first
    assert w.count("records") == 0
    assert w.g(["worktree", "list", "--porcelain"]).count("worktree ") == 1
    assert w.g(["branch", "--list", "wt/*"]) == ""
    assert not [p for p in w.root.rglob(".env.local") if p != main]
    # no teardown script is declared: the teardown is done, so the reservation is released (#131)
    assert w.count("setup_reservations") == 0 and w.count("setup_values") == 0
    assert (main.read_bytes(), main.stat().st_mtime_ns) == before


def test_in_local_mode_the_env_file_is_exempt_and_never_listed_for_deletion(
    rwld: RW, capsys: pytest.CaptureFixture[str]
) -> None:
    rwld.g(["pull", "-q", "--ff-only", str(rwld.remote), "main"])  # the local base has the commit
    rwld.repo_cfg["local_mode"] = True
    rwld.start_built(capsys, bootstrap=False)
    (rwld.wt / "other.secret").write_text("k")
    d = rwld.st(capsys)
    assert d["checks"]["ignored"]["status"] == "pass"
    assert d["ignored_deletions"] == {"count": 1, "paths": ["other.secret"]}
