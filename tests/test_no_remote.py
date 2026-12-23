"""A repo with no remote (``remote: null``): clone resolution, create, throwaway, locate, validate
(docs/interface.md, Local mode > No remote), against real git and a gateway that fails the test on
any network git command."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import REPO, Spy
from tests.helpers import Run
from tests.reclib import RC
from tests.schemacheck import validate

LOCAL = "local/solo"
NETWORK = {"fetch", "clone", "ls-remote", "push", "pull", "remote", "submodule", "fetch-pack"}


class NoNetwork(Spy):
    """A git runner that records, and refuses, every network git command."""

    def __init__(self) -> None:
        def before(sub: str, argv: list[str], kw: dict[str, Any]) -> None:
            if sub in NETWORK:
                self.violations.append(list(argv))
                raise AssertionError(f"network git command: {argv}")

        super().__init__(before=before)
        self.violations: list[list[str]] = []


class NR(RC):
    """``RC`` plus ``local/solo``: a plain ``git init`` repository with no remote."""

    def build(self) -> NR:
        super().build()
        self.solo = self.tmp / "solo"
        self.solo.mkdir()
        self.g(["init", "-q", "-b", "main"], self.solo)
        self.solo_sha = self.commit("s1", self.solo)
        self.solo_cfg: dict[str, Any] = {
            "remote": None, "local_mode": True, "base": "main", "clone": str(self.solo),
        }  # fmt: skip
        self.git_runner = NoNetwork()
        self.mirrors = self.home / ".local" / "state" / "wtctl"
        return self

    def config(self) -> str:
        repos = {LOCAL: self.solo_cfg, REPO: self.repo_cfg}
        path = self.tmp / "config.yaml"
        # auto_clone is on: it must still never clone a repo with no remote
        path.write_text(json.dumps({**self.top, "auto_clone": True, "repos": repos}))
        return str(path)

    def made(self, *argv: str, **kw: Any) -> dict[str, Any]:  # worktree create of LOCAL
        r = self.run("create", "--repo", LOCAL, *argv, **kw)
        assert r.code == 0, (r.out, r.err)
        validate("wtctl/cli/create.json", r.json())
        return r.json()["record"]

    def solo_throw(self, *argv: str) -> Run:
        return self.run("create", "--throwaway", "--repo", LOCAL, "--ref", self.solo_sha, *argv)

    def no_network(self, *, ran: bool = True) -> None:
        assert isinstance(self.git_runner, NoNetwork)
        assert self.git_runner.violations == []
        assert bool(self.git_runner.calls) == ran  # git went through the guarded gateway

    def error(self, r: Run, code: str, exit_code: int) -> dict[str, Any]:
        assert r.code == exit_code, (r.out, r.err)
        validate("wtctl/cli/error.json", r.json())
        assert r.json()["error"]["code"] == code
        return r.json()["error"]


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> NR:
    return NR(tmp_path, private_home).build()


# -- locate and clone -------------------------------------------------------------------------


def test_locate_resolves_the_configured_path_without_a_url(w: NR) -> None:
    r = w.run("locate", LOCAL)
    assert r.code == 0, (r.out, r.err)
    data = r.json()
    validate("wtctl/cli/locate.json", data)
    assert data == {
        "repo": LOCAL, "clone_path": str(w.solo), "common_dir": str(w.solo / ".git"),
        "source": "config", "fetch_url": None, "default_branch": None,
    }  # fmt: skip
    row = w.rows("SELECT * FROM clones WHERE repo = ?", LOCAL)[0]
    assert row["fetch_url"] is None and row["mirror_path"] is None
    w.no_network()


def test_a_remote_the_clone_happens_to_have_is_ignored(w: NR) -> None:
    w.g(["remote", "add", "origin", "https://example.test/other/thing.git"], w.solo)
    r = w.run("locate", LOCAL)
    assert r.code == 0 and r.json()["fetch_url"] is None, (r.out, r.err)
    w.no_network()


def test_locate_ignores_discovered_and_recorded_clones(w: NR) -> None:
    w.top["search_roots"] = [str(w.tmp)]
    other = w.tmp / "elsewhere"
    other.mkdir()
    w.g(["init", "-q", "-b", "main"], other)
    w.solo_cfg["clone"] = str(w.solo)
    assert w.run("locate", LOCAL).json()["clone_path"] == str(w.solo)
    w.solo_cfg["clone"] = str(w.tmp / "absent")  # recorded row and search roots do not stand in
    w.error(w.run("locate", LOCAL), "not_found", 10)
    assert not (w.tmp / "absent").exists()


def test_a_missing_clone_is_not_found_and_never_cloned(w: NR) -> None:
    w.solo_cfg["clone"] = str(w.tmp / "absent")
    for argv in (("locate", LOCAL), ("clone", LOCAL)):
        err = w.error(w.run(*argv), "not_found", 10)
        assert "no remote" in err["message"] or "cannot be cloned" in err["message"]
    assert not (w.tmp / "absent").exists() and w.count("clones") == 0
    w.no_network()


def test_a_directory_that_is_not_a_clone_is_remote_mismatch(w: NR) -> None:
    plain = w.tmp / "plain"
    plain.mkdir()
    w.solo_cfg["clone"] = str(plain)
    w.error(w.run("locate", LOCAL), "remote_mismatch", 12)
    (plain / ".git").mkdir()  # a .git directory that is no repository
    w.error(w.run("locate", LOCAL), "remote_mismatch", 12)
    assert w.count("clones") == 0


def test_a_clone_that_borrows_objects_is_remote_mismatch(w: NR) -> None:
    info = w.solo / ".git" / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_text("/elsewhere\n")
    w.error(w.run("locate", LOCAL), "remote_mismatch", 12)


def test_clone_returns_an_existing_clone_and_re_accepts_a_changed_identity(w: NR) -> None:
    r = w.run("clone", LOCAL)
    assert r.code == 0, (r.out, r.err)
    validate("wtctl/cli/clone.json", r.json())
    assert r.json()["cloned"] is False and r.json()["fetch_url"] is None
    # the directory is replaced by another repository: locate warns, clone (human) re-accepts
    old = w.solo.with_name("solo-old")
    w.solo.rename(old)
    w.solo.mkdir()
    w.g(["init", "-q", "-b", "main"], w.solo)
    w.commit("s1", w.solo)
    assert w.run("clone", LOCAL).code == 13
    ok = w.run("clone", LOCAL, "--yes", human=True)
    assert ok.code == 0, (ok.out, ok.err)
    assert ok.json()["anchors"] and ok.json()["fetch_url"] is None
    w.no_network()


def test_a_repo_with_a_remote_is_unaffected(w: NR) -> None:
    w.git_runner = None  # the guard is for the repo with no remote
    r = w.run("locate", REPO)
    assert r.code == 0 and r.json()["fetch_url"] == str(w.remote)


def test_a_symlinked_clone_path_resolves(w: NR) -> None:
    link = w.tmp / "solo-link"
    link.symlink_to(w.solo)
    w.solo_cfg["clone"] = str(link)
    r = w.run("locate", LOCAL)
    assert r.code == 0, (r.out, r.err)
    assert Path(r.json()["common_dir"]).resolve() == (w.solo / ".git").resolve()
    w.made("--name", "viasymlink")
    w.no_network()


def make_nested(w: NR) -> None:
    sub = w.solo / "sub"
    sub.mkdir()
    w.solo_cfg["clone"] = str(sub)  # a directory inside a clone is not a clone


def make_git_file(w: NR) -> None:
    other = w.tmp / "gitfile"
    other.mkdir()
    (other / ".git").write_text(f"gitdir: {w.solo / '.git'}\n")
    w.solo_cfg["clone"] = str(other)


def make_git_symlink(w: NR) -> None:
    other = w.tmp / "gitlink"
    other.mkdir()
    (other / ".git").symlink_to(w.solo / ".git")
    w.solo_cfg["clone"] = str(other)


@pytest.mark.parametrize("shape", [make_nested, make_git_file, make_git_symlink])
def test_a_directory_that_is_not_a_clone_root_is_remote_mismatch(w: NR, shape: Any) -> None:
    shape(w)
    for argv in (("locate", LOCAL), ("create", "--repo", LOCAL, "--name", "n")):
        w.error(w.run(*argv), "remote_mismatch", 12)
    assert w.count("records") == 0
    w.no_network()


def test_a_sha256_clone_is_refused_by_create_as_for_any_repo(w: NR) -> None:
    sha = w.tmp / "sha"
    sha.mkdir()
    try:
        w.g(["init", "-q", "-b", "main", "--object-format=sha256"], sha)
    except Exception:  # noqa: BLE001 - git without sha256 support
        pytest.skip("git without --object-format=sha256")
    w.commit("s1", sha)
    w.solo_cfg["clone"] = str(sha)
    assert w.run("locate", LOCAL).code == 0
    err = w.error(w.run("create", "--repo", LOCAL, "--name", "wide"), "create_failed", 12)
    assert "sha256" in err["message"] and "only sha1" in err["message"]
    assert w.count("records") == 0
    w.no_network()


def test_create_after_the_clone_directory_was_swapped_creates_nothing(w: NR) -> None:
    assert w.run("locate", LOCAL).code == 0  # the clone is recorded
    old = w.solo.with_name("solo-old")
    w.solo.rename(old)
    w.solo.mkdir()
    w.g(["init", "-q", "-b", "main"], w.solo)
    w.commit("other", w.solo)
    r = w.run("create", "--repo", LOCAL, "--name", "swapped")
    assert r.code != 0, (r.out, r.err)
    assert w.count("records") == 0
    assert not list(w.tmp.glob("**/swapped"))
    w.no_network()


def test_a_stray_origin_with_pushurl_and_insteadof_changes_nothing(w: NR) -> None:
    w.g(["remote", "add", "origin", "https://example.test/other/thing.git"], w.solo)
    w.g(["config", "remote.origin.pushurl", "ssh://example.test/other/thing.git"], w.solo)
    w.g(["config", "url.https://elsewhere.test/.insteadOf", "https://example.test/"], w.solo)
    r = w.run("locate", LOCAL)
    assert r.code == 0 and r.json()["fetch_url"] is None, (r.out, r.err)
    rec = w.made("--name", "stray")
    assert rec["remote"] is None and rec["fetch_url"] is None
    assert not list(w.mirrors.rglob("*.git"))
    w.no_network()


# -- create -----------------------------------------------------------------------------------


def test_create_makes_a_worktree_without_a_mirror(w: NR) -> None:
    rec = w.made("--name", "one")
    assert rec["remote"] is None and rec["fetch_url"] is None
    assert rec["base"] == "refs/heads/main" and rec["base_sha"] == w.solo_sha
    assert (Path(rec["path"]) / "s1.txt").read_text() == "s1"
    assert rec["created_branch"] is True
    assert (
        not list(w.mirrors.rglob("*.git"))
        and w.rows("SELECT mirror_path FROM clones")[0][0] is None
    )
    # a second create, and a dry run
    assert w.run("create", "--repo", LOCAL, "--name", "two", "--dry-run").code == 0
    w.made("--name", "two")
    w.no_network()


def test_create_of_existing_and_new_branches_and_detached(w: NR) -> None:
    w.g(["branch", "feat", "main"], w.solo)
    existing = w.made("--branch", "feat", "--name", "e")
    assert existing["base"] is None and existing["created_branch"] is False
    detached = w.made("--detach", "--name", "d")
    assert detached["branch"] is None and detached["base_sha"] == w.solo_sha
    w.no_network()


def test_create_with_a_ref_or_base_the_clone_lacks_is_ref_not_found(w: NR) -> None:
    r = w.run("create", "--repo", LOCAL, "--name", "a", "--ref", "1" * 40)
    w.error(r, "ref_not_found", 12)
    w.error(w.run("create", "--repo", LOCAL, "--name", "b", "--base", "nope"), "ref_not_found", 12)
    w.error(w.run("create", "--repo", LOCAL, "--name", "c", "--branch", "x", "--base", "nope"),
            "ref_not_found", 12)  # fmt: skip
    assert w.count("records") == 0
    w.no_network()


def test_there_are_no_remote_only_branches(w: NR) -> None:
    # the existing remote-only branch of the other repo is not reachable through LOCAL
    r = w.run("create", "--repo", LOCAL, "--name", "t", "--branch", "feature/remote-only")
    assert r.code == 0 and r.json()["record"]["created_branch"] is True
    w.no_network()


# -- throwaways -------------------------------------------------------------------------------


def test_a_throwaway_copies_the_clone(w: NR) -> None:
    for argv in ((), ("--source", "local"), ("--depth", "1"), ("--depth", "0")):
        r = w.solo_throw(*argv)
        assert r.code == 0, (argv, r.out, r.err)
        data = r.json()["record"]
        validate("wtctl/cli/create.json", r.json())
        assert data["source"] == "local" and data["fetch_url"] == str(w.solo)
    w.no_network()


@pytest.mark.parametrize(
    "argv", [("--source", "remote"), ("--source", "remote", "--depth", "1"), ("--depth", "5")]
)
def test_a_throwaway_that_needs_a_url_is_a_usage_error(w: NR, argv: tuple[str, ...]) -> None:
    r = w.solo_throw(*argv)
    w.error(r, "usage", 2)
    assert w.count("records") == 0
    w.no_network(ran=False)  # refused before any git ran


def test_an_explicit_depth_with_the_local_source_is_still_checked_as_before(w: NR) -> None:
    w.error(w.solo_throw("--source", "local", "--depth", "5"), "usage", 2)


def test_a_throwaway_of_a_missing_commit_is_ref_not_found_and_never_remote(w: NR) -> None:
    for argv in ((), ("--source", "local")):
        r = w.run("create", "--throwaway", "--repo", LOCAL, "--ref", "2" * 40, *argv)
        w.error(r, "ref_not_found", 12)
    w.no_network()


def test_a_throwaway_of_an_unresolved_clone_ends_with_the_resolution_error(w: NR) -> None:
    w.solo_cfg["clone"] = str(w.tmp / "absent")
    w.error(w.solo_throw(), "not_found", 10)
    plain = w.tmp / "plain"
    plain.mkdir()
    w.solo_cfg["clone"] = str(plain)
    w.error(w.solo_throw(), "remote_mismatch", 12)
    assert w.count("records") == 0
    w.no_network()


def test_a_throwaway_of_a_shallow_clone_cannot_copy_full_history(w: NR) -> None:
    (w.solo / ".git" / "shallow").write_text(w.solo_sha + "\n")
    w.error(w.solo_throw("--depth", "0"), "create_failed", 12)
    w.no_network()


# -- status and remove of a worktree without a remote (containment: tests/test_local_removal.py) --


@pytest.mark.parametrize("argv", [("status",), ("remove", "--dry-run"), ("remove", "--yes")])
def test_status_and_remove_apply_containment_to_a_worktree_without_a_remote(
    w: NR, argv: tuple[str, ...]
) -> None:
    rec = w.made("--name", "one")
    work = w.commit("w1", Path(rec["path"]))
    r = w.run(argv[0], rec["id"], *argv[1:], human=True)
    if argv[0] == "status" or "--dry-run" in argv:
        assert r.code == 0, (r.out, r.err)
        assert r.json()["would_remove"] is False and r.json()["reason"] == "unmerged"
    else:
        assert r.code == 20, (r.out, r.err)
        assert r.json()["error"]["reason"] == "unmerged"
    assert Path(rec["path"]).is_dir()
    assert w.g(["rev-parse", rec["branch"]], w.solo) == work
    assert w.rows("SELECT state FROM records WHERE id = ?", rec["id"])[0][0] == "active"
    w.no_network()


# -- validate ---------------------------------------------------------------------------------


def probe(w: NR) -> dict[str, Any]:
    r = w.run("validate", "--probe")
    assert r.code == 0, (r.out, r.err)
    validate("wtctl/cli/validate.json", r.json())
    return r.json()["probe"]


def test_validate_probe_verifies_the_clone_without_a_remote(w: NR) -> None:
    got = probe(w)
    assert {"repo": LOCAL, "status": "ok"} in got["clones"]
    assert [x["repo"] for x in got["remotes"]] == [REPO]  # no entry for LOCAL
    assert [i for i in got["remotes"] if i["repo"] == LOCAL] == []


def test_validate_probe_reports_a_directory_that_is_not_a_clone(w: NR) -> None:
    plain = w.tmp / "plain"
    plain.mkdir()
    w.solo_cfg["clone"] = str(plain)
    assert {"repo": LOCAL, "status": "failed", "reason": "not_a_clone"} in probe(w)["clones"]
    (plain / ".git").mkdir()
    assert {"repo": LOCAL, "status": "failed", "reason": "not_a_clone"} in probe(w)["clones"]
    w.solo_cfg["clone"] = str(w.tmp / "absent")
    assert {"repo": LOCAL, "status": "skipped", "reason": "missing"} in probe(w)["clones"]


# -- adopt ------------------------------------------------------------------------------------


def test_adopt_identifies_a_repo_without_a_remote_by_its_clone(w: NR) -> None:
    tree = w.tmp / "mine"
    w.g(["worktree", "add", "-q", "-b", "adb", str(tree)], w.solo)
    r = w.run("adopt", str(tree), human=True)
    assert r.code == 0, (r.out, r.err)
    rec = r.json()["record"]
    assert rec["repo"] == LOCAL and rec["remote"] is None and rec["fetch_url"] is None
    w.no_network()


def test_adopt_without_repo_ignores_a_stray_origin_of_the_one_matching_repo(w: NR) -> None:
    w.g(["remote", "add", "origin", "https://example.test/other/thing.git"], w.solo)
    tree = w.tmp / "mine"
    w.g(["worktree", "add", "-q", "-b", "adb", str(tree)], w.solo)
    r = w.run("adopt", str(tree), human=True)
    assert r.code == 0, (r.out, r.err)
    assert r.json()["record"]["repo"] == LOCAL and r.json()["record"]["remote"] is None
    w.no_network()


def test_adopt_still_reads_origin_when_no_repo_without_a_remote_matches(w: NR) -> None:
    w.git_runner = None
    tree = w.tmp / "theirs"
    w.g(["worktree", "add", "-q", "-b", "adc", str(tree)], w.clone)
    r = w.run("adopt", str(tree), human=True)
    assert r.code == 0, (r.out, r.err)
    assert r.json()["record"]["repo"] == REPO


def test_two_repos_without_a_remote_may_not_share_a_clone(w: NR, tmp_path: Path) -> None:
    twin = {**w.solo_cfg}
    base_config = w.config

    def two() -> str:
        path = Path(base_config())
        data = json.loads(path.read_text())
        data["repos"]["local/twin"] = twin
        path.write_text(json.dumps(data))
        return str(path)

    w.config = two  # type: ignore[method-assign]
    w.error(w.run("locate", LOCAL), "config_invalid", 2)
    link = w.tmp / "solo-link"
    link.symlink_to(w.solo)
    twin["clone"] = str(link)  # the same directory through a symlink
    err = w.error(w.run("locate", LOCAL), "config_invalid", 2)
    assert "local/twin" in err["message"] and LOCAL in err["message"]
    twin["clone"] = str(w.solo / ".." / "solo")  # and through a dotted path
    w.error(w.run("locate", LOCAL), "config_invalid", 2)
    other = w.tmp / "solo-two"
    other.mkdir()
    w.g(["init", "-q", "-b", "main"], other)
    twin["clone"] = str(other)
    assert w.run("locate", LOCAL).code == 0


# -- reconcile --------------------------------------------------------------------------------


def test_a_moved_clone_of_a_repo_without_a_remote_is_reported_moved(w: NR) -> None:
    rec = w.made("--name", "one")
    new = w.tmp / "solo-moved"
    w.solo.rename(new)
    w.solo_cfg["clone"] = str(new)
    data = w.reconciled()
    assert w.kinds(data) == ["moved_clone"]
    assert data["reports"][0]["clone_path"] == str(new)
    assert w.row(rec["id"])["clone_path"] == str(w.solo)  # nothing is re-bound by reconcile
    w.no_network()


# -- a record without a remote whose repo has one now (review round 1, R1 and R2) ---------------


def with_a_remote_now(w: NR) -> None:
    """The repo is reconfigured with a remote after the worktree was made."""
    w.solo_cfg.update({"remote": "origin", "local_mode": False})
    w.solo_cfg.pop("base", None)


@pytest.mark.parametrize(
    "argv",
    [("status",), ("remove", "--dry-run"), ("remove", "--yes"), ("remove", "--force", "--yes")],
)
def test_a_record_without_a_remote_is_refused_once_its_repo_has_one(
    w: NR, argv: tuple[str, ...]
) -> None:
    rec = w.made("--name", "one")
    work = w.commit("w1", Path(rec["path"]))
    with_a_remote_now(w)
    r = w.run(argv[0], rec["id"], *argv[1:], human=True)
    err = w.error(r, "remote_mismatch", 12)
    assert err["details"]["cause"] == "no_remote"
    assert Path(rec["path"]).is_dir()
    assert w.g(["rev-parse", rec["branch"]], w.solo) == work
    assert w.rows("SELECT state FROM records WHERE id = ?", rec["id"])[0][0] == "active"
    assert not list(w.mirrors.rglob("*.git"))  # no mirror was built
    w.no_network()


def test_reconcile_of_a_record_without_a_remote_never_fetches_or_deletes(w: NR) -> None:
    rec = w.made("--name", "one")
    w.vanish(rec)
    with_a_remote_now(w)
    w.settle_missing(rec["id"], runs=3)
    data = w.reconciled()
    assert "fetch_failed" not in w.kinds(data)
    assert w.row(rec["id"])["state"] != "removed"
    assert not list(w.mirrors.rglob("*.git"))
    w.no_network()


def test_reconcile_of_a_missing_worktree_without_a_remote_reports_no_fetch_failure(
    w: NR,
) -> None:
    rec = w.made("--name", "one")
    w.vanish(rec)
    reports: list[str] = []
    for _ in range(3):
        reports += w.kinds(w.reconciled())
        w.clock.advance(2 * 3600)
    assert "fetch_failed" not in reports
    assert w.row(rec["id"])["state"] != "removed"
    assert not list(w.mirrors.rglob("*.git"))
    w.no_network()
