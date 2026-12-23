"""``wtctl config suggest`` (docs/interface.md, config suggest): prints a commented repo entry,
writes nothing, enables nothing."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.helpers import Run, run_cli
from tests.schemacheck import validate
from wtctl.config import load_config


def git(cwd: Path, *argv: str) -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null"}
    r = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *argv],
        cwd=cwd, env=env, capture_output=True, text=True, check=True,
    )  # fmt: skip
    return r.stdout.strip()


def make_repo(path: Path, branch: str = "main", origin: str | None = None) -> Path:
    path.mkdir(parents=True)
    git(path, "init", "-q", "-b", branch)
    git(path, "commit", "-q", "--allow-empty", "-m", "c1")
    if origin:
        git(path, "remote", "add", "origin", origin)
    return path


@pytest.fixture
def world(tmp_path: Path, private_home: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "work").mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(json.dumps({"root": str(tmp_path / "wtroot")}))
    return tmp_path


def suggest(capsys: pytest.CaptureFixture[str], w: Path, *argv: str) -> Run:
    return run_cli(capsys, "--config", str(w / "config.yaml"), "config", "suggest", *argv)


def uncomment(text: str) -> str:
    """What a user does: remove the `# ` of the lines that have it; `## ` prose stays a comment."""
    return "\n".join(line[2:] if line.startswith("# ") else line for line in text.splitlines())


def parse(text: str, w: Path) -> dict:
    doc = yaml.safe_load(uncomment(text))
    cfg = w / "uncommented.yaml"
    cfg.write_text(json.dumps({"root": str(w / "wtroot"), **doc}))
    load_config(str(cfg))  # wtctl's own validation, no-remote rules included
    validate("wtctl/config.json", {**doc})
    return doc


def snapshot(w: Path, home: Path) -> dict[str, bytes]:
    out = {}
    for base in (w, home):
        for p in sorted(base.rglob("*")):
            if p.is_file() and ".git/" not in str(p) and p.name != "uncommented.yaml":
                out[str(p)] = p.read_bytes()
    return out


def test_no_remote_repo(capsys, world, private_home, monkeypatch) -> None:
    repo = make_repo(world / "work" / "my-project", branch="trunk")
    monkeypatch.chdir(repo)
    before = snapshot(world, private_home)
    r = suggest(capsys, world)
    assert r.code == 0, r.err
    assert r.out.startswith("## ")
    assert "review before use" in r.out.lower()
    doc = parse(r.out, world)
    entry = doc["repos"]["local/my-project"]
    assert entry == {
        "clone": os.path.realpath(repo), "base": "trunk", "local_mode": True, "remote": None,
    }  # fmt: skip
    assert all(line.startswith("#") for line in r.out.splitlines())
    for key in ("setup", "bootstrap", "copy_env", "auto_clone", "hooks"):
        assert key not in entry
    assert snapshot(world, private_home) == before


def test_state_is_not_created(capsys, world, private_home, monkeypatch) -> None:
    monkeypatch.chdir(make_repo(world / "work" / "a"))
    assert suggest(capsys, world).code == 0
    # the hardened git may create wtctl's empty private temp directory; never a file
    assert [p for p in private_home.rglob("*") if not p.is_dir()] == []


def test_repo_with_origin(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "x", origin="https://example.com/team/proj.git")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    assert r.code == 0, r.err
    doc = parse(r.out, world)
    assert doc == {
        "repos": {"example.com/team/proj": {"clone": os.path.realpath(repo), "base": "main"}}
    }


def test_json(capsys, world, monkeypatch) -> None:
    monkeypatch.chdir(make_repo(world / "work" / "j"))
    r = suggest(capsys, world, "--json")
    data = r.json()
    validate("wtctl/cli/config-suggest.json", data)
    assert data["repo"] == "local/j" and data["exists"] is False
    assert data["fragment"] == suggest(capsys, world).out
    assert data["fragment"] and "local_mode" in data["fragment"]


def test_here_flag_is_accepted(capsys, world, monkeypatch) -> None:
    monkeypatch.chdir(make_repo(world / "work" / "h"))
    assert suggest(capsys, world, "--here").code == 0


def test_dry_run_is_a_usage_error(capsys, world, monkeypatch) -> None:
    monkeypatch.chdir(make_repo(world / "work" / "h"))
    assert suggest(capsys, world, "--dry-run").code == 2


def test_existing_entry_by_clone(capsys, world, private_home, monkeypatch) -> None:
    repo = make_repo(world / "work" / "e")
    cfg = {"root": str(world / "wtroot"), "repos": {"local/e": {
        "clone": str(repo), "base": "main", "local_mode": True, "remote": None}}}  # fmt: skip
    (world / "config.yaml").write_text(json.dumps(cfg))
    monkeypatch.chdir(repo)
    before = snapshot(world, private_home)
    r = suggest(capsys, world)
    assert r.code == 0
    assert "already" in r.out
    assert all(line.startswith("## ") for line in r.out.splitlines())
    assert snapshot(world, private_home) == before
    j = suggest(capsys, world, "--json").json()
    validate("wtctl/cli/config-suggest.json", j)
    assert j["exists"] is True and j["fragment"] is None and j["repo"] == "local/e"


def test_existing_entry_by_id_with_other_clone(capsys, world, private_home, monkeypatch) -> None:
    repo = make_repo(world / "work" / "e")
    other = make_repo(world / "work2" / "e")
    cfg = {"root": str(world / "wtroot"), "repos": {"local/e": {
        "clone": str(other), "base": "main", "local_mode": True, "remote": None}}}  # fmt: skip
    (world / "config.yaml").write_text(json.dumps(cfg))
    monkeypatch.chdir(repo)
    before = snapshot(world, private_home)
    r = suggest(capsys, world)
    assert r.code == 0 and "already" in r.out
    assert all(line.startswith("## ") for line in r.out.splitlines())
    assert snapshot(world, private_home) == before


def test_not_a_repository(capsys, world, monkeypatch) -> None:
    d = world / "work" / "plain"
    d.mkdir()
    monkeypatch.chdir(d)
    r = suggest(capsys, world)
    assert r.code == 10, r.err
    assert r.out == ""


def test_detached_head_no_remote(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "d")
    git(repo, "checkout", "-q", "--detach")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    assert r.code == 0, r.err
    assert "base" in r.out and "detached" in r.out.lower()
    doc = yaml.safe_load(uncomment(r.out))
    assert "base" not in doc["repos"]["local/d"]


def test_detached_head_with_origin_is_a_valid_entry(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "d", origin="https://example.com/a/b")
    git(repo, "checkout", "-q", "--detach")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    doc = parse(r.out, world)
    assert "base" not in doc["repos"]["example.com/a/b"]


def test_subdirectory_and_linked_worktree(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "main-clone")
    sub = repo / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    r = suggest(capsys, world)
    assert parse(r.out, world)["repos"]["local/main-clone"]["clone"] == os.path.realpath(repo)
    linked = world / "work" / "linked"
    git(repo, "worktree", "add", "-q", "-b", "other", str(linked))
    monkeypatch.chdir(linked)
    r = suggest(capsys, world)
    assert r.code == 0, r.err
    entry = parse(r.out, world)["repos"]["local/main-clone"]
    assert entry["clone"] == os.path.realpath(repo)
    assert entry["base"] == "main"  # the clone's checked-out branch, not the worktree's


def test_directory_name_is_made_an_id(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "My Repo (é)")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    assert r.code == 0, r.err
    doc = parse(r.out, world)
    (rid,) = doc["repos"]
    assert rid.startswith("local/") and " " not in rid and rid.isascii()
    validate("wtctl/cli/config-suggest.json", suggest(capsys, world, "--json").json())


def test_directory_name_with_no_usable_id(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "...")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    assert r.code == 2 and r.out == ""


HOSTILE_BRANCHES = [
    'x"\n  evil: true',  # rejected by git itself; kept to prove the guard
    "a#b",
    'q"uote',
    "back\\slash",
    "'single'",
    "é-ünï-日本",
    "colon-ish{}[],&*!|>%@`",
    "-dash",
    "null",
    "yes",
    "1e3",
]


@pytest.mark.parametrize("branch", HOSTILE_BRANCHES)
def test_hostile_branch_names(capsys, world, monkeypatch, branch: str) -> None:
    repo = make_repo(world / "work" / "hb")
    try:
        git(repo, "checkout", "-q", "-b", branch)
    except subprocess.CalledProcessError:
        pytest.skip("git refuses this branch name")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    assert r.code == 0, r.err
    assert r.out.isascii()
    doc = parse(r.out, world)
    assert doc["repos"]["local/hb"]["base"] == branch
    assert set(doc["repos"]["local/hb"]) == {"clone", "base", "local_mode", "remote"}
    assert all(line.startswith("#") for line in r.out.splitlines())


@pytest.mark.parametrize(
    "dirname",
    [
        'we"ird',
        "back\\slash",
        "new\nline",
        "tab\tname",
        "hash # x",
        "uni\u202ebidi",
        "e\x1b[31mred",
    ],
)
def test_hostile_clone_paths(capsys, world, monkeypatch, dirname: str) -> None:
    repo = make_repo(world / "work" / dirname)
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    if "\n" in dirname:  # the hardened git refuses a newline in a path: a usage error
        assert r.code == 2 and r.out == "", (r.out, r.err)
        return
    assert r.code == 0, r.err
    assert all(line.startswith("#") for line in r.out.splitlines())
    assert "\x1b" not in r.out and r.out.isascii()
    doc = parse(r.out, world)
    (entry,) = doc["repos"].values()
    assert entry["clone"] == os.path.realpath(repo)
    assert set(entry) == {"clone", "base", "local_mode", "remote"}


def test_undecodable_path_is_refused(capsys, world, monkeypatch) -> None:
    raw = os.fsencode(world / "work") + b"/bad\xff"
    os.mkdir(raw)
    git(Path(os.fsdecode(raw)), "init", "-q", "-b", "main")
    monkeypatch.chdir(os.fsdecode(raw))
    r = suggest(capsys, world)
    assert r.code == 2 and r.out == ""


def test_origin_with_credentials_is_not_echoed(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "c", origin="https://user:s3cret@example.com/team/p.git")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    assert "s3cret" not in r.out + r.err
    assert "example.com/team/p" in r.out


def test_origin_with_no_usable_id(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "o", origin="/some/local/path")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    assert r.code == 10 and r.out == ""


def test_other_remote_than_origin_counts_as_no_remote(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "u")
    git(repo, "remote", "add", "upstream", "https://example.com/a/b")
    monkeypatch.chdir(repo)
    assert "local/u" in suggest(capsys, world).out


def test_inside_the_throwaway_root_is_refused(capsys, world, monkeypatch) -> None:
    root = world / "wtroot" / "throwaway"
    repo = make_repo(root / "t1")
    monkeypatch.chdir(repo)
    assert suggest(capsys, world).code == 2


def test_git_directory_is_not_a_repository(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "g")
    monkeypatch.chdir(repo / ".git")
    assert suggest(capsys, world).code == 10


def test_runs_no_project_code(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "p")
    marker = world / "ran"
    hook = repo / ".git" / "hooks" / "reference-transaction"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    git(repo, "config", "core.fsmonitor", f"touch {marker}")
    monkeypatch.chdir(repo)
    assert suggest(capsys, world).code == 0
    assert not marker.exists()


@pytest.mark.parametrize(
    "text", ['a"b', "a\nb: c", "\\", "#x", "é", "\U0001f600", "\x00\x7f", "' - "]
)
def test_quote_round_trips_and_stays_one_ascii_line(text: str) -> None:
    from wtctl.confsuggest import quote

    q = quote(text)
    assert q.isascii() and "\n" not in q and q.isprintable()
    assert yaml.safe_load("k: " + q) == {"k": text}


def test_quote_refuses_lone_surrogates() -> None:
    from wtctl.confsuggest import quote
    from wtctl.errors import UsageError

    with pytest.raises(UsageError):
        quote("a\udcffb")


def test_origin_matched_by_clone_url_like_create_here(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "t", origin="/srv/git/thing.git")
    cfg = {"root": str(world / "wtroot"), "repos": {"example.com/team/thing": {
        "clone": str(world / "elsewhere"), "clone_url": "/srv/git/thing.git"}}}  # fmt: skip
    (world / "config.yaml").write_text(json.dumps(cfg))
    monkeypatch.chdir(repo)
    r = suggest(capsys, world, "--json")
    assert r.code == 0, r.err
    assert r.json()["repo"] == "example.com/team/thing"


def test_empty_origin_url_is_exit_10(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "eo", origin="https://example.com/a/b")
    git(repo, "config", "remote.origin.url", "")
    monkeypatch.chdir(repo)
    assert suggest(capsys, world).code == 10


def test_empty_among_several_origin_urls_is_exit_10(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "es", origin="https://example.com/a/b")
    git(repo, "config", "--add", "remote.origin.url", "")
    monkeypatch.chdir(repo)
    assert suggest(capsys, world).code == 10


def test_unreadable_head_is_exit_10(capsys, world, monkeypatch) -> None:
    repo = make_repo(world / "work" / "uh")
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/b\tc\n")
    monkeypatch.chdir(repo)
    r = suggest(capsys, world)
    assert r.code == 10, r.err
    assert r.out == ""
