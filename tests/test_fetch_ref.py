"""``create --throwaway --fetch-ref REF [--from-url URL]`` (docs/interface.md, Throwaway create
order, "Fetching a named ref"): a ref of a fork the base mirror never holds.

No network: the fork is a local bare repository, and a git runner rewrites the https URL of the
fork to its path (the one thing a test cannot do offline is the transport), so git runs for real
and every hardening flag and environment variable is still the product's. What is not proven here
against a real forge is listed in the live-verification issue.
"""

from __future__ import annotations

import os
import socket
from pathlib import Path
from typing import Any

import pytest

from tests.createlib import REPO
from tests.helpers import Run
from tests.schemacheck import validate
from tests.test_throwaway_hostile import file_, tree_of
from tests.throwlib import TW, blob, commit_of, leaks, ref, tree_body, write_object
from wtctl import fetchref
from wtctl.errors import UsageError
from wtctl.gateway import GitResult, run_git

FORK_URL = "https://fork.example.net/alice/repo.git"
SAME_HOST_URL = "https://example.test/alice/repo.git"  # the repo id's own host (REPO)
TOKEN = "tok-secret-value-1234"


class Redirect:
    """A git runner that fetches from a local path where wtctl asked for an https URL, and
    records every call (argv and environment) as wtctl built them."""

    def __init__(self, mapping: dict[str, Path | str]) -> None:
        self.mapping = {k: str(v) for k, v in mapping.items()}
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.swap_ref: dict[str, str] = {}  # a server that answers a different ref

    def __call__(self, argv: list[str], **kw: Any) -> GitResult:
        env = dict(kw["env"])
        self.calls.append((list(argv), dict(env)))
        new = [self.mapping.get(a, self.swap_ref.get(a, a)) for a in argv]
        if new != argv:
            env["GIT_ALLOW_PROTOCOL"] = "file"  # the only change: the transport
            kw = {**kw, "env": env}
        return run_git(new, **kw)  # type: ignore[arg-type]

    def fetches(self) -> list[tuple[list[str], dict[str, str]]]:
        return [(a, e) for a, e in self.calls if "fetch" in a]


class FW(TW):
    """``TW`` plus a fork: a bare repository sharing history with the remote."""

    def build(self) -> FW:
        super().build()
        self.fork = self.tmp / "fork.git"
        self.g(["clone", "-q", "--bare", str(self.remote), str(self.fork)], self.tmp)
        self.fwork = self.tmp / "fwork"
        self.g(["clone", "-q", "-b", "main", str(self.fork), str(self.fwork)], self.tmp)
        self.g(["checkout", "-q", "-b", "pr-branch"], self.fwork)
        self.shas["f1"] = self.commit("f1", self.fwork)
        self.shas["f2"] = self.commit("f2", self.fwork)
        self.g(["push", "-q", str(self.fork), "pr-branch"], self.fwork)
        self.g(["update-ref", "refs/pull/7/head", self.shas["f2"]], self.fork)
        self.g(["tag", "-a", "-m", "release", "v1", self.shas["f1"]], self.fwork)
        self.g(["push", "-q", str(self.fork), "v1"], self.fwork)
        self.runner = Redirect({FORK_URL: self.fork, SAME_HOST_URL: self.fork})
        self.git_runner = self.runner
        return self

    def fetch_ref(self, name: str, *argv: str, url: str | None = FORK_URL, **kw: Any) -> Run:
        extra = ["--from-url", url] if url is not None else []
        return self.run("create", "--throwaway", "--repo", REPO, "--fetch-ref", name,
                        *extra, *argv, **kw)  # fmt: skip

    def got(self, name: str, *argv: str, **kw: Any) -> dict[str, Any]:
        r = self.fetch_ref(name, *argv, **kw)
        assert r.code == 0, (r.out, r.err)
        data = r.json()
        validate("wtctl/cli/create.json", data)
        return data


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> FW:
    return FW(tmp_path, private_home).build()


def usage(w: FW, r: Run) -> None:
    err = w.failed(r, 2)
    assert err["code"] == "usage"
    assert leaks(w.troot) == [] and w.records() == []


# -- the working cases ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "sha"),
    [
        ("refs/heads/pr-branch", "f2"),
        ("pr-branch", "f2"),
        ("refs/pull/7/head", "f2"),
        ("refs/tags/v1", "f1"),  # an annotated tag is peeled to its commit
        ("v1", "f1"),
    ],
)
def test_a_named_ref_is_fetched_and_its_commit_checked_out(w: FW, name: str, sha: str) -> None:
    data = w.got(name)
    rec = data["record"]
    p = Path(rec["path"])
    assert rec["ref"] == w.shas[sha] and rec["source"] == "remote"
    assert rec["fetch_url"] == FORK_URL and rec["state"] == "active"
    assert data["fetched"] == {"ref": name, "url": FORK_URL, "commit": w.shas[sha]}
    assert (p / ".git" / "HEAD").read_text() == w.shas[sha] + "\n"
    assert (p / f"{sha}.txt").read_text() == sha
    assert w.tg(p, "status", "--porcelain") == ""
    assert not (p / ".git" / "FETCH_HEAD").exists()


def test_a_full_sha_is_fetched_from_the_given_url(w: FW) -> None:
    data = w.got(w.shas["f1"])
    assert data["record"]["ref"] == w.shas["f1"]
    assert data["fetched"]["commit"] == w.shas["f1"]


def test_without_a_url_the_repos_own_remote_is_used(w: FW) -> None:
    data = w.got("refs/heads/feature/remote-only", url=None)
    assert data["record"]["ref"] == w.shas["r1"]
    assert data["record"]["fetch_url"] == str(w.remote)
    assert data["fetched"]["url"] == str(w.remote)


def test_the_objects_land_in_the_throwaway_only(w: FW) -> None:
    rec = w.got("refs/heads/pr-branch")["record"]
    assert w.tg(rec["path"], "cat-file", "-t", w.shas["f2"]) == "commit"
    for gd in (w.clone / ".git", w.remote):  # neither the clone nor the repo's own remote
        r = os.system(f"git --git-dir={gd} cat-file -e {w.shas['f2']} 2>/dev/null")  # noqa: S605
        assert r != 0
    state = w.home / ".local" / "state" / "wtctl"
    assert not any(p.name == "mirrors" for p in state.rglob("*") if p.is_dir()) or all(
        not any(q.is_file() for q in p.rglob("*")) for p in state.rglob("mirrors")
    )


def test_a_missing_ref_is_ref_not_found_and_leaves_nothing(w: FW) -> None:
    err = w.failed(w.fetch_ref("refs/heads/nope"), 12)
    assert err["code"] == "ref_not_found"
    assert leaks(w.troot) == [] and w.records() == [] and w.leases() == []


def test_a_ref_that_is_not_a_commit_is_ref_not_found(w: FW) -> None:
    tree = w.g(["rev-parse", f"{w.shas['f2']}^{{tree}}"], w.fork)
    w.g(["update-ref", "refs/misc/tree", tree], w.fork)
    assert w.failed(w.fetch_ref("refs/misc/tree"), 12)["code"] == "ref_not_found"
    assert leaks(w.troot) == [] and w.records() == []


def test_an_unreachable_url_is_fetch_failed_and_leaves_nothing(w: FW, tmp_path: Path) -> None:
    other = "https://nowhere.example.net/x/y.git"
    w.runner.mapping[other] = str(tmp_path / "does-not-exist.git")
    err = w.failed(w.fetch_ref("main", url=other), 12)
    assert err["code"] == "fetch_failed"
    assert leaks(w.troot) == [] and w.records() == [] and w.leases() == []


def test_a_server_answering_another_commit_than_the_sha_asked_is_refused(w: FW) -> None:
    # the server was asked for f1 and serves f2: HEAD must be the requested commit or nothing
    w.runner.swap_ref[w.shas["f1"]] = w.shas["f2"]
    err = w.failed(w.fetch_ref(w.shas["f1"]), 12)
    assert err["code"] == "ref_not_found"
    assert leaks(w.troot) == [] and w.records() == []


def test_the_depth_option_applies(w: FW) -> None:
    rec = w.got("refs/heads/pr-branch", "--depth", "1")["record"]
    assert rec["depth"] == 1
    assert w.tg(rec["path"], "rev-list", "--count", "HEAD") == "1"


def test_dry_run_fetches_nothing(w: FW) -> None:
    data = w.got("refs/heads/pr-branch", "--dry-run")
    assert data["dry_run"] is True and data["record"]["ref"] is None
    assert data["fetched"] == {"ref": "refs/heads/pr-branch", "url": FORK_URL, "commit": None}
    assert w.runner.fetches() == [] and leaks(w.troot) == [] and w.records() == []


def test_the_normal_output_has_no_fetched_member(w: FW) -> None:
    r = w.throw("--source", "remote")
    assert r.code == 0 and "fetched" not in r.json()


# -- hardening of the fetch call --------------------------------------------------------------


def test_the_fetch_is_hardened_and_never_lazy(w: FW) -> None:
    rec = w.got("refs/heads/pr-branch")["record"]
    argv, env = w.runner.fetches()[-1]
    assert argv[argv.index("--") + 1 :] == [FORK_URL, "refs/heads/pr-branch"]
    assert "--no-tags" in argv and "--no-recurse-submodules" in argv
    assert not any(a.startswith("--filter") for a in argv)  # no partial clone requested
    assert env["GIT_NO_LAZY_FETCH"] == "1"
    assert env["GIT_CONFIG_NOSYSTEM"] == "1" and env["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert "core.hooksPath=/dev/null" in argv and "core.fsmonitor=" in argv
    keys = w.tg(rec["path"], "config", "--list")
    assert not any(
        k.startswith(("remote.", "url.", "include", "extensions.partial"))
        for k in (line.partition("=")[0] for line in keys.splitlines())
    )
    assert not (Path(rec["path"]) / ".git" / "objects" / "info" / "alternates").exists()


def test_a_server_that_allows_filters_still_gives_a_complete_repository(w: FW) -> None:
    w.g(["config", "uploadpack.allowFilter", "true"], w.fork)
    rec = w.got("refs/heads/pr-branch")["record"]
    assert w.tg(rec["path"], "fsck", "--full", "--no-dangling") is not None
    assert "promisor" not in w.tg(rec["path"], "config", "--list")


def test_the_protocol_allowlist_of_the_fetch_is_https_only(w: FW) -> None:
    w.got("refs/heads/pr-branch")
    # the product's own env, before the test runner swapped the transport for a local path
    for argv, _env in w.runner.fetches():
        assert FORK_URL in argv
    assert w.runner.fetches()
    seen = [env for argv, env in w.runner.calls if FORK_URL in argv]
    assert seen and all(e["GIT_ALLOW_PROTOCOL"] == "https" for e in seen)


# -- credentials ------------------------------------------------------------------------------


def header_of(env: dict[str, str]) -> str | None:
    n = int(env.get("GIT_CONFIG_COUNT", "0"))
    for i in range(n):
        if env[f"GIT_CONFIG_KEY_{i}"].endswith(".extraHeader"):
            return env[f"GIT_CONFIG_VALUE_{i}"]
    return None


def with_token(w: FW, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WTCTL_TEST_TOKEN", TOKEN)
    w.top["hosts"] = {"example.test": {"token_env": "WTCTL_TEST_TOKEN"},
                      "fork.example.net": {"token_env": "WTCTL_TEST_TOKEN"}}  # fmt: skip


def test_a_token_goes_only_to_the_repos_own_host(w: FW, monkeypatch: pytest.MonkeyPatch) -> None:
    with_token(w, monkeypatch)
    w.got("refs/heads/pr-branch", url=SAME_HOST_URL)
    assert header_of(w.runner.fetches()[-1][1]) is not None
    # a fork on another host is anonymous, even when that host has a token configured
    w.got("refs/heads/pr-branch", url=FORK_URL)
    assert header_of(w.runner.fetches()[-1][1]) is None


def test_no_token_or_credential_reaches_output_log_audit_or_state(
    w: FW, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_token(w, monkeypatch)
    r = w.fetch_ref("refs/heads/pr-branch", url=SAME_HOST_URL)
    assert r.code == 0
    blob_ = r.out + r.err + str(w.log_events()) + str(w.audit_records())
    blob_ += str([dict(x) for x in w.records()])
    assert TOKEN not in blob_
    import base64

    assert base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode() not in blob_
    ev = [e for e in w.log_events() if e["event"] == "throwaway_create"]
    assert ev and ev[-1]["details"]["fetch_ref"] == "refs/heads/pr-branch"
    assert ev[-1]["details"]["commit"] == w.shas["f2"]


# -- usage errors -----------------------------------------------------------------------------


BAD_URLS = [
    "-https://fork.example.net/a/b.git",
    "--upload-pack=touch /tmp/pwn",
    "ext::sh -c touch% /tmp/pwn",
    "fd::3",
    "file:///etc",
    "file://localhost/etc",
    "/abs/path/repo.git",
    "./relative",
    "~/repo",
    "ssh://git@fork.example.net/a/b.git",
    "git@fork.example.net:a/b.git",
    "http://fork.example.net/a/b.git",
    "git://fork.example.net/a/b.git",
    "HTTPS://fork.example.net/a/b.git",
    "https://user@fork.example.net/a/b.git",
    "https://user:pw@fork.example.net/a/b.git",
    "https://:pw@fork.example.net/a/b.git",
    "https://fork.example.net/a/b.git?x=1",
    "https://fork.example.net/a/b.git#frag",
    "https://fork.example.net/a/b c.git",
    "https://fork.example.net/a/b.git\n",
    "https://fork.example.net/a/b.git\x00",
    "https://fork.example.net/a/\x1b[31m.git",
    " https://fork.example.net/a/b.git",
    "https://fork.example.net/a/b.git ",
    "https://fork .example.net/a/b.git",
    "https://fork.example.net/%2e%2e/b.git",
    "https://fork.example.net/a/../b.git",
    "https://fork.example.net/a/./b.git",
    "https://fork.example.net/a\\b.git",
    "https://fork.example.net/",
    "https://fork.example.net",
    "https://",
    "https:///a/b.git",
    "https://127.0.0.1/a/b.git",
    "https://2130706433/a/b.git",
    "https://10.0.0.1:8443/a/b.git",
    "https://localhost/a/b.git",
    "https://git.localhost/a/b.git",
    "https://[::1]/a/b.git",
    "https://0x7f000001/a/b",
    "https://0x7f.0x0.0x0.0x1/a/b",
    "https://127.0.0.0x1/a/b",
    "https://10.0x1/a/b",
    "https://0xa9fea9fe/a/b",
    "https://metadata/a/b",
    "https://a.1/a/b",
    "https://a.0x1/a/b",
    "https://a.-b.com/a/b",
    "https://a-.com/a/b",
    "https://fork.example.net:0/a/b.git",
    "https://fork.example.net:99999/a/b.git",
    "https://exämple.net/a/b.git",
    "https://fork.example.net/ä/b.git",
    "https://fork.example.net/" + "a" * 5000,
    "https://" + "a" * 300 + ".net/a/b.git",
    "",
]


@pytest.mark.parametrize("url", BAD_URLS)
def test_hostile_urls_are_usage_errors_before_anything_is_created(w: FW, url: str) -> None:
    usage(w, w.fetch_ref("refs/heads/pr-branch", url=url))
    assert w.runner.fetches() == [] and w.count("ids") == 0


@pytest.mark.parametrize(
    "url",
    [
        "https://fork.example.net/a/b.git",
        "https://fork.example.net:8443/a/b",
        "https://example.test/org/repo",
        "https://a.b.c.example.org/x/y/z.git",
        "https://1.example.org/x/y",
    ],
)
def test_the_url_validator_accepts_the_clone_url_grammar(url: str) -> None:
    out = fetchref.validate_from_url(url)
    assert out.endswith(".git") and "@" not in out
    host = out[len("https://") :].partition("/")[0].partition(":")[0]
    with pytest.raises(OSError):  # no inet_aton reading (decimal, octal, hex) makes it an address
        socket.inet_aton(host)


def test_an_explicit_443_is_dropped_from_the_url(w: FW) -> None:
    assert fetchref.validate_from_url("https://fork.example.net:443/a/b") == (
        "https://fork.example.net/a/b.git"
    )
    assert fetchref.validate_from_url("https://fork.example.net:8443/a/b") == (
        "https://fork.example.net:8443/a/b.git"
    )
    w.runner.mapping["https://fork.example.net/alice/repo.git"] = str(w.fork)
    data = w.got("refs/heads/pr-branch", url="https://fork.example.net:443/alice/repo.git")
    assert ":443" not in data["fetched"]["url"]
    assert all(":443" not in a for argv, _ in w.runner.fetches() for a in argv)
    assert fetchref.token_applies(fetchref.validate_from_url("https://example.test:443/a/b"), REPO)


def test_not_found_is_classified_only_on_git_own_lines(w: FW) -> None:
    def server_says(err: bytes) -> Any:
        def run(argv: list[str], **kw: Any) -> GitResult:
            if "fetch" in argv:
                return GitResult(128, b"", err)
            return run_git(argv, **kw)

        return run

    w.git_runner = server_says(b"remote: fatal: couldn't find remote ref x\nfatal: bad\n")
    assert w.failed(w.fetch_ref("refs/heads/x"), 12)["code"] == "fetch_failed"
    w.git_runner = server_says(b"remote: not our ref abc\nfatal: unable to access\n")
    assert w.failed(w.fetch_ref("refs/heads/x"), 12)["code"] == "fetch_failed"
    w.git_runner = server_says(b"fatal: couldn't find remote ref refs/heads/x\n")
    assert w.failed(w.fetch_ref("refs/heads/x"), 12)["code"] == "ref_not_found"


BAD_REFS = [
    "-x",
    "--upload-pack=touch /tmp/pwn",
    "-",
    "+refs/heads/x",
    "+",
    "/refs/heads/x",
    "a..b",
    "a b",
    "a\nb",
    "a\tb",
    "a\x00b",
    "a:b",
    "refs/heads/*",
    "a*",
    "a~1",
    "a^",
    "a^{commit}",
    "a?",
    "a[",
    "a\\b",
    "a@{1}",
    "@{-1}",
    "@",
    "a.lock",
    "refs/heads/a.lock/b",
    "a/.hidden",
    ".hidden",
    "a/",
    "a.",
    "a//b",
    "//a",
    "x" * 257,
    "é",
    "a\u202eb",
    "a\x7fb",
    "HEAD:refs/heads/x",
    "a\u0000",
    "refs/heads/x:refs/heads/y",
    "",
]


@pytest.mark.parametrize("name", BAD_REFS)
def test_hostile_ref_names_are_usage_errors_before_anything_is_created(w: FW, name: str) -> None:
    usage(w, w.fetch_ref(name))
    assert w.runner.fetches() == [] and w.count("ids") == 0


@pytest.mark.parametrize(
    "name",
    [
        "main",
        "refs/pull/12345/head",
        "feature/a-b_c.d",
        "v1.0.0",
        "x" * 256,
        "a" * 40,
        "refs/merge-requests/3/head",
        "HEAD",
    ],
)
def test_the_ref_validator_accepts_ordinary_names(name: str) -> None:
    assert fetchref.validate_fetch_ref(name) == name


@pytest.mark.parametrize("name", ["A" * 40, "ABCDEF0123" * 4, "a" * 39 + "B"])
def test_a_non_lowercase_40_hex_ref_is_a_usage_error(w: FW, name: str) -> None:
    with pytest.raises(UsageError):
        fetchref.validate_fetch_ref(name)
    usage(w, w.fetch_ref(name))
    assert w.runner.fetches() == []


def test_a_full_sha_ref_is_accepted_by_the_validator() -> None:
    assert fetchref.validate_fetch_ref("a" * 40) == "a" * 40


def test_option_combinations_that_make_no_sense_are_usage_errors(w: FW) -> None:
    sha = w.shas["f2"]
    cases = [
        ["create", "--throwaway", "--repo", REPO, "--from-url", FORK_URL, "--ref", sha],
        ["create", "--throwaway", "--repo", REPO, "--from-url", FORK_URL],
        ["create", "--throwaway", "--repo", REPO, "--fetch-ref", "main", "--ref", sha],
        ["create", "--throwaway", "--repo", REPO, "--fetch-ref", "main", "--source", "local"],
        ["create", "--throwaway", "--repo", REPO, "--fetch-ref", "main", "--branch", "b"],
        ["create", "--throwaway", "--repo", REPO, "--fetch-ref", "main", "--detach"],
        ["create", "--throwaway", "--repo", REPO, "--fetch-ref", "main", "--depth", "-1"],
        ["create", "--repo", REPO, "--fetch-ref", "main"],  # not a throwaway
        ["create", "--repo", REPO, "--from-url", FORK_URL],
        ["create", "--repo", REPO, "--detach", "--fetch-ref", "main", "--from-url", FORK_URL],
        ["create", "--here", "--fetch-ref", "main"],
        ["create", "--here", "--fetch-ref", "main", "--from-url", FORK_URL],
        ["create", "--here", "--throwaway", "--fetch-ref", "main"],
    ]
    for argv in cases:
        usage(w, w.run(*argv))
    assert w.runner.fetches() == [] and w.count("ids") == 0


def test_the_source_remote_and_auto_are_accepted_with_a_fetch_ref(w: FW) -> None:
    for src in ("remote", "auto"):
        assert w.got("refs/heads/pr-branch", "--source", src)["record"]["source"] == "remote"


def test_a_repo_with_no_remote_is_refused_clearly(w: FW) -> None:
    local = "local/solo"
    cfg = w.tmp / "local.yaml"
    import json

    cfg.write_text(
        json.dumps(
            {
                **w.top,
                "repos": {
                    local: {
                        "remote": None,
                        "local_mode": True,
                        "base": "main",
                        "clone": str(w.clone),
                    }
                },
            }
        )
    )
    w.config = lambda: str(cfg)  # type: ignore[method-assign]
    r = w.run("create", "--throwaway", "--repo", local, "--fetch-ref", "main")
    err = w.failed(r, 2)
    assert err["code"] == "usage" and "no remote" in err["message"], err
    assert w.runner.fetches() == [] and w.records() == []


def test_the_old_ref_option_is_unchanged(w: FW) -> None:
    rec = w.made("--source", "remote")
    assert rec["ref"] == w.shas["c3"]
    r = w.run("create", "--throwaway", "--repo", REPO)
    assert w.failed(r, 2)["code"] == "usage"


# -- hostile fetched content ------------------------------------------------------------------


def plant_fork(w: FW, spec: dict[str, Any], name: str = "evil") -> str:
    gd = w.fork
    sha = commit_of(gd, tree_of(gd, spec), parent=w.shas["c3"])
    ref(gd, f"refs/heads/{name}", sha)
    return sha


@pytest.mark.parametrize("name", [".git", ".GIT", "git~1", ".git ", ".git."])
def test_a_fetched_tree_naming_dot_git_is_refused_and_leaves_nothing(w: FW, name: str) -> None:
    plant_fork(w, {name: file_("gitdir: /elsewhere\n"), "f": file_()})
    err = w.failed(w.fetch_ref("refs/heads/evil"), 12)
    assert err["code"] == "fetch_failed"
    assert leaks(w.troot) == [] and w.records() == [] and w.leases() == []


def test_a_fetched_dot_git_directory_planting_hooks_is_refused(w: FW, tmp_path: Path) -> None:
    hook = f"#!/bin/sh\ntouch {tmp_path}/hit\n".encode()
    plant_fork(w, {".git": {"hooks": {"post-checkout": ("100755", hook)}}, "f": file_()})
    assert w.failed(w.fetch_ref("refs/heads/evil"), 12)["code"] == "fetch_failed"
    assert not (tmp_path / "hit").exists() and leaks(w.troot) == []


def test_a_symlinked_gitmodules_in_the_fetched_tree_is_refused(w: FW, tmp_path: Path) -> None:
    plant_fork(w, {".gitmodules": ("120000", str(tmp_path / "x").encode())})
    assert w.failed(w.fetch_ref("refs/heads/evil"), 12)["code"] == "fetch_failed"
    assert leaks(w.troot) == [] and w.records() == []


def test_submodules_and_planted_config_run_nothing_and_clone_nothing(w: FW, tmp_path: Path) -> None:
    marker = tmp_path / "hit"
    mods = '[submodule "s"]\n\tpath = sub\n\turl = https://sub.example.net/x/y.git\n'
    cfg = f"[core]\n\thooksPath = {tmp_path}/hooks\n\tfsmonitor = touch {marker}\n"
    attrs = "* filter=evil\n"
    (tmp_path / "hooks").mkdir()
    (tmp_path / "hooks" / "post-checkout").write_text(f"#!/bin/sh\ntouch {marker}\n")
    (tmp_path / "hooks" / "post-checkout").chmod(0o755)
    plant_fork(w, {
        ".gitmodules": file_(mods), ".gitattributes": file_(attrs), "config": file_(cfg),
        "gitconfig": file_(cfg), "sub": ("160000", w.shas["c1"]), "f": file_("x"),
    })  # fmt: skip
    rec = w.got("refs/heads/evil")["record"]
    p = Path(rec["path"])
    assert not marker.exists()
    assert (p / "sub").is_dir() and os.listdir(p / "sub") == []  # a gitlink: an empty directory
    assert not (p / ".git" / "modules").exists()
    keys = w.tg(p, "config", "--list")
    assert "core.hookspath" not in keys.lower() and "submodule" not in keys.lower()
    assert (
        [x for x in os.listdir(p / ".git" / "hooks")] == []
        if (p / ".git" / "hooks").exists()
        else True
    )
    assert not any(c[0][:1] == ["clone"] for c in w.runner.calls)
    assert len(w.runner.fetches()) == 1  # no submodule or lazy fetch followed


def test_a_gitmodules_with_a_command_update_is_refused_by_the_fetch(w: FW, tmp_path: Path) -> None:
    mods = (
        '[submodule "s"]\n\tpath = sub\n\turl = https://x.example.net/a/b\n'
        f"\tupdate = !touch {tmp_path}/hit\n"
    )
    plant_fork(w, {".gitmodules": file_(mods), "sub": ("160000", w.shas["c1"])})
    assert w.failed(w.fetch_ref("refs/heads/evil"), 12)["code"] == "fetch_failed"
    assert not (tmp_path / "hit").exists() and leaks(w.troot) == []


def test_a_symlink_in_the_fetched_tree_is_created_as_a_link_and_never_followed(
    w: FW, tmp_path: Path
) -> None:
    (tmp_path / "outside").mkdir()
    out = str(tmp_path / "outside").encode()
    gd = w.fork
    inner = tree_of(gd, {"pwned": file_("pwned")})
    link = blob(gd, out)
    tree = write_object(gd, "tree", tree_body([("120000", "link", link), ("40000", "link", inner)]))
    sha = commit_of(gd, tree, parent=w.shas["c3"])
    ref(gd, "refs/heads/evil", sha)
    assert w.failed(w.fetch_ref("refs/heads/evil"), 12)["code"] == "fetch_failed"
    assert not (tmp_path / "outside" / "pwned").exists() and leaks(w.troot) == []


def test_a_tree_past_the_size_bounds_is_refused_through_the_same_check(
    w: FW, monkeypatch: pytest.MonkeyPatch
) -> None:
    import wtctl.packs as packs

    monkeypatch.setattr(packs, "MAX_TREE_ENTRIES", 2)
    err = w.failed(w.fetch_ref("refs/heads/pr-branch"), 12)
    assert err["code"] == "create_failed" and err["details"]["cause"] == "tree_too_large"
    assert leaks(w.troot) == [] and w.records() == []


def test_a_fetch_that_times_out_is_a_clean_failure(w: FW) -> None:
    def hang(argv: list[str], **kw: Any) -> GitResult:
        if "fetch" in argv:
            return GitResult(-9, b"", b"", timed_out=True)
        return run_git(argv, **kw)

    w.git_runner = hang
    err = w.failed(w.fetch_ref("refs/heads/pr-branch"), 12)
    assert err["code"] == "fetch_failed"
    assert leaks(w.troot) == [] and w.records() == [] and w.leases() == []


@pytest.mark.parametrize(
    ("depth_args", "setting", "seconds"),
    [((), "network_timeout", 77), (("--depth", "0"), "clone_timeout", 10800)],
)
def test_a_throwaway_fetch_that_times_out_names_the_operation_and_limit(
    w: FW, depth_args: tuple[str, ...], setting: str, seconds: int
) -> None:
    w.top = {**w.top, "network_timeout": "77s", "clone_timeout": "3h"}
    limits: list[float] = []

    def hang(argv: list[str], **kw: Any) -> GitResult:
        if "fetch" in argv:
            limits.append(kw["timeout"])
            err = b"fatal: unable to access 'https://user:hunter2-token@forge.invalid/r/'\n"
            return GitResult(-9, b"", err, timed_out=True)
        return run_git(argv, **kw)

    w.git_runner = hang
    err = w.failed(w.fetch_ref("refs/heads/pr-branch", *depth_args), 12)
    assert err["code"] == "fetch_failed"
    d = err["details"]
    assert d["cause"] == "timeout" and d["operation"] == "throwaway fetch"
    assert d["limit_setting"] == setting and d["limit_seconds"] == seconds
    assert int(limits[-1]) == seconds  # the limit the call really ran under
    assert err["message"] == (
        f"git failed (throwaway fetch timed out after the {setting} limit of {seconds}s)"
    )
    assert "hunter2" not in err["message"] and "hunter2" not in str(d)


def test_the_requested_ref_is_never_a_refspec_with_a_destination(w: FW) -> None:
    w.got("refs/heads/pr-branch")
    argv, _ = w.runner.fetches()[-1]
    assert ":" not in argv[-1] and not argv[-1].startswith("+")
