"""``repos.<id>.bootstrap.detect``: steps from known lockfiles, opt-in (issue #193)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from tests.createlib import CW
from tests.schemacheck import validate
from tests.test_bootstrap_create import failed, pystep
from tests.test_create import ok
from wtctl import bootdetect
from wtctl.config import BootstrapStep
from wtctl.gateway import GitResult

# (lockfile, argv) exactly as documented in docs/interface.md, Bootstrap detection.
TABLE = [
    ("pnpm-lock.yaml", ["pnpm", "install", "--frozen-lockfile"]),
    ("package-lock.json", ["npm", "ci"]),
    ("uv.lock", ["uv", "sync", "--frozen"]),
    ("poetry.lock", ["poetry", "install", "--no-interaction"]),
    ("Cargo.lock", ["cargo", "fetch", "--locked"]),
    ("go.sum", ["go", "mod", "download"]),
]


def tree(*entries: tuple[str, str, str]) -> bytes:
    """``git ls-tree -z`` output from ``(mode, type, name)``."""
    return b"".join(f"{m} {t} {'a' * 40}\t{n}".encode() + b"\0" for m, t, n in entries)


# -- the table (unit) ------------------------------------------------------------------------


@pytest.mark.parametrize(("lockfile", "argv"), TABLE)
def test_each_lockfile_maps_to_one_exact_argv(lockfile: str, argv: list[str]) -> None:
    found = bootdetect.detect({lockfile, "README.md"})
    assert [(d.lockfile, d.step.argv, d.step.sh, d.step.timeout) for d in found] == [
        (lockfile, argv, False, 600)
    ]


def test_the_table_is_exactly_the_documented_one() -> None:
    assert [(r["lockfile"], r["argv"]) for r in bootdetect.table_rows()] == TABLE


def test_nothing_matches_nothing() -> None:
    assert bootdetect.detect(set()) == []
    assert bootdetect.detect({"yarn.lock", "requirements.txt", "Gemfile.lock", "bun.lockb"}) == []
    assert bootdetect.detect({"PACKAGE-LOCK.JSON", "sub/uv.lock"}) == []  # exact root names only


def test_one_tool_per_group_with_a_defined_order() -> None:
    both_node = bootdetect.detect({"package-lock.json", "pnpm-lock.yaml"})
    assert [d.step.argv[0] for d in both_node] == ["pnpm"]
    both_py = bootdetect.detect({"poetry.lock", "uv.lock"})
    assert [d.step.argv[0] for d in both_py] == ["uv"]
    everything = bootdetect.detect({n for n, _ in TABLE})
    assert [d.step.argv[0] for d in everything] == ["pnpm", "uv", "cargo", "go"]


def test_only_regular_blobs_count() -> None:
    raw = tree(
        ("120000", "blob", "package-lock.json"),  # symlink
        ("160000", "commit", "uv.lock"),  # submodule
        ("040000", "tree", "Cargo.lock"),  # directory
        ("100755", "blob", "go.sum"),
        ("100644", "blob", "poetry.lock"),
    )
    assert bootdetect.parse_root_files(raw) == {"go.sum", "poetry.lock"}
    assert bootdetect.parse_root_files(b"garbage\0\tnothing\0") == set()
    assert bootdetect.parse_root_files(b"") == set()


def test_explicit_steps_win_and_detection_adds_nothing() -> None:
    explicit = [BootstrapStep(argv=["make"])]
    steps, found = bootdetect.effective_steps(explicit, True, {"uv.lock"})
    assert steps == explicit and found == []
    assert bootdetect.effective_steps([], False, {"uv.lock"}) == ([], [])
    assert bootdetect.effective_steps([], True, None) == ([], [])


# -- create, through the CLI with a fake installer on PATH ------------------------------------


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    return CW(tmp_path, private_home).build()


MANAGERS = ("pnpm", "npm", "uv", "poetry", "cargo", "go", "yarn", "pip", "bundle")


@pytest.fixture(autouse=True)
def no_real_package_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Guard: every package manager name resolves, by default, to a stub that records the call
    and fails. A test that runs one must put its own fakes first on PATH (``installer``); a test
    that reaches a stub fails at teardown, so a real manager can never run from here."""
    guard = tmp_path / "guardbin"
    guard.mkdir()
    hits = tmp_path / "guard-hits"
    for name in MANAGERS:
        f = guard / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{hits}"\nexit 97\n')
        f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{guard}:{os.environ['PATH']}")
    yield hits
    assert not hits.exists(), f"a test ran a package manager: {hits.read_text()}"


def test_the_guard_catches_an_unfaked_package_manager(
    no_real_package_manager: Path, tmp_path: Path
) -> None:
    r = subprocess.run(["npm", "ci"], capture_output=True, check=False, timeout=15)  # noqa: S603, S607
    assert r.returncode == 97
    assert no_real_package_manager.read_text() == "npm ci\n"
    no_real_package_manager.unlink()  # expected here: keep the teardown assertion quiet


@pytest.fixture
def installer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake package managers on PATH; each appends ``<name> <args>`` to the returned log. A real
    package manager is never run (the fakes shadow every name, ``go`` included)."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    log = tmp_path / "installs.log"
    for name in ("pnpm", "npm", "uv", "poetry", "cargo", "go", "yarn", "pip", "bundle"):
        f = bindir / name
        f.write_text(f'#!/bin/sh\necho "{name} $*" >> "{log}"\n')
        f.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return log


def lines(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def push_files(w: CW, files: dict[str, str | None]) -> None:
    """Commit ``files`` to the remote's main (``None`` makes a symlink to an outside target)."""
    for name, content in files.items():
        p = w.work / name
        if content is None:
            p.symlink_to("/etc/hostname")
        else:
            p.write_text(content)
    w.g(["add", "-f", "."], w.work)
    w.g(["commit", "-q", "-m", "lockfiles"], w.work)
    w.g(["push", "-q", str(w.remote), "main"], w.work)


@pytest.mark.parametrize(("lockfile", "argv"), TABLE)
def test_detect_on_runs_the_exact_argv(
    w: CW,
    capsys,
    installer: Path,
    lockfile: str,
    argv: list[str],  # noqa: ANN001
) -> None:
    push_files(w, {lockfile: "{}"})
    w.repo_cfg["bootstrap"] = {"detect": True}
    data = ok(w.create(capsys))
    boot = data["bootstrap"]
    assert boot["state"] == "ok"
    assert [s["argv"] for s in boot["steps"]] == [argv]
    assert lines(installer) == [" ".join(argv)]
    assert "planned_steps" not in boot


def test_detect_off_is_unchanged_and_runs_nothing(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {"package-lock.json": "{}", "uv.lock": ""})
    ok_default = ok(w.create(capsys))
    assert ok_default["bootstrap"] == {
        "state": "none", "steps": [], "created_paths_count": 0, "tracked_changes": []
    }  # fmt: skip
    w.repo_cfg["bootstrap"] = {"detect": False}
    again = ok(w.create(capsys))
    assert again["bootstrap"]["state"] == "none"
    assert lines(installer) == []


def test_no_lockfile_means_no_bootstrap(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    w.repo_cfg["bootstrap"] = {"detect": True}
    data = ok(w.create(capsys))
    assert data["bootstrap"]["state"] == "none" and data["bootstrap"]["steps"] == []
    assert lines(installer) == []


def test_groups_run_in_table_order_one_tool_each(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {n: "x" for n, _ in TABLE})
    w.repo_cfg["bootstrap"] = {"detect": True}
    data = ok(w.create(capsys))
    assert lines(installer) == [
        "pnpm install --frozen-lockfile",
        "uv sync --frozen",
        "cargo fetch --locked",
        "go mod download",
    ]
    assert data["bootstrap"]["state"] == "ok"


def test_explicit_steps_win(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {"package-lock.json": "{}"})
    w.repo_cfg["bootstrap"] = {"detect": True, "steps": [pystep("print('mine')")]}
    data = ok(w.create(capsys))
    assert [s["output_tail"] for s in data["bootstrap"]["steps"]] == ["mine\n"]
    assert lines(installer) == []


def test_no_bootstrap_and_auto_false_disable_detection(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {"package-lock.json": "{}"})
    w.repo_cfg["bootstrap"] = {"detect": True}
    data = ok(w.create(capsys, "--no-bootstrap"))
    assert data["bootstrap"]["state"] == "none"
    w.repo_cfg["bootstrap"] = {"detect": True, "auto": False}
    assert ok(w.create(capsys))["bootstrap"]["state"] == "none"
    assert lines(installer) == []


def test_a_symlinked_or_special_lockfile_is_ignored(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {"package-lock.json": None, "uv.lock": None})
    sub = w.work / "Cargo.lock"
    sub.mkdir()
    (sub / "x").write_text("x")
    w.g(["add", "-f", "."], w.work)
    w.g(["commit", "-q", "-m", "dir"], w.work)
    w.g(["push", "-q", str(w.remote), "main"], w.work)
    w.repo_cfg["bootstrap"] = {"detect": True}
    data = ok(w.create(capsys))
    assert data["bootstrap"]["state"] == "none"
    assert lines(installer) == []


def test_a_lockfile_below_the_root_is_ignored(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    (w.work / "pkg").mkdir()
    push_files(w, {"pkg/package-lock.json": "{}"})
    w.repo_cfg["bootstrap"] = {"detect": True}
    assert ok(w.create(capsys))["bootstrap"]["state"] == "none"
    assert lines(installer) == []


def test_a_failing_installer_is_bootstrap_failed(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {"package-lock.json": "{}"})
    npm = installer.parent / "fakebin" / "npm"
    npm.write_text("#!/bin/sh\necho boom\nexit 3\n")
    w.repo_cfg["bootstrap"] = {"detect": True}
    err = failed(w.create(capsys))
    assert err["code"] == "bootstrap_failed"
    assert err["details"]["step"]["argv"] == ["npm", "ci"]
    assert err["details"]["step"]["exit"] == 3


def test_installer_environment_follows_the_usual_rules(
    w: CW,
    capsys,
    installer: Path,
    monkeypatch: pytest.MonkeyPatch,  # noqa: ANN001
) -> None:
    monkeypatch.setenv("WT_TEST_TOKEN", "sekrit")
    w.top["hosts"] = {"example.test": {"token_env": "WT_TEST_TOKEN"}}
    push_files(w, {"package-lock.json": "{}"})
    npm = installer.parent / "fakebin" / "npm"
    out = w.tmp / "env.json"
    npm.write_text(
        f'#!/bin/sh\n{sys.executable} -c "import os,json;'
        f"json.dump(dict(os.environ), open('{out}','w'))\"\n"
    )
    w.repo_cfg["bootstrap"] = {"detect": True, "env": {"FROM_CFG": "1"}}
    ok(w.create(capsys))
    env = json.loads(out.read_text())
    assert "WT_TEST_TOKEN" not in env and env["FROM_CFG"] == "1"


def test_throwaways_are_never_bootstrapped(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {"package-lock.json": "{}"})
    w.repo_cfg["bootstrap"] = {"detect": True}
    sha = w.g(["rev-parse", "HEAD"], w.work)
    data = ok(w.create(capsys, "--throwaway", "--ref", sha))
    assert data["bootstrap"] is None
    assert lines(installer) == []


# -- dry run ---------------------------------------------------------------------------------


def test_dry_run_shows_the_steps_and_runs_nothing(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {"pnpm-lock.yaml": "x", "Cargo.lock": "x"})
    w.g(["pull", "-q", "--ff-only"])  # --dry-run fetches nothing: the clone must have the commit
    w.repo_cfg["bootstrap"] = {"detect": True}
    data = ok(w.create(capsys, "--dry-run"))
    validate("wtctl/cli/create.json", data)
    assert data["dry_run"] is True
    assert data["bootstrap"]["state"] == "none" and data["bootstrap"]["steps"] == []
    assert data["bootstrap"]["planned_steps"] == [
        {"argv": ["pnpm", "install", "--frozen-lockfile"], "timeout": 600,
         "source": "detect", "lockfile": "pnpm-lock.yaml"},
        {"argv": ["cargo", "fetch", "--locked"], "timeout": 600,
         "source": "detect", "lockfile": "Cargo.lock"},
    ]  # fmt: skip
    assert lines(installer) == []
    assert w.records() == []


def test_dry_run_warns_when_the_start_commit_is_not_in_the_clone(
    w: CW,
    capsys,  # noqa: ANN001
) -> None:
    push_files(w, {"package-lock.json": "{}"})  # the clone has not fetched it
    w.repo_cfg["bootstrap"] = {"detect": True}
    data = ok(w.create(capsys, "--dry-run"))
    assert data["bootstrap"]["planned_steps"] == []
    assert any("bootstrap.detect" in x for x in data["warnings"])


def test_dry_run_with_explicit_steps_no_bootstrap_and_auto_off(w: CW, capsys) -> None:  # noqa: ANN001
    push_files(w, {"package-lock.json": "{}"})
    w.repo_cfg["bootstrap"] = {"detect": True, "steps": [pystep("pass", timeout=5)]}
    planned = ok(w.create(capsys, "--dry-run"))["bootstrap"]["planned_steps"]
    assert [(p["source"], p["timeout"]) for p in planned] == [("config", 5)]
    assert "lockfile" not in planned[0]
    assert ok(w.create(capsys, "--dry-run", "--no-bootstrap"))["bootstrap"]["planned_steps"] == []
    w.repo_cfg["bootstrap"] = {"detect": True, "auto": False}
    assert ok(w.create(capsys, "--dry-run"))["bootstrap"]["planned_steps"] == []


def test_dry_run_without_detect_has_no_new_member(w: CW, capsys) -> None:  # noqa: ANN001
    push_files(w, {"package-lock.json": "{}"})
    data = ok(w.create(capsys, "--dry-run"))
    assert data["bootstrap"] == {
        "state": "none", "steps": [], "created_paths_count": 0, "tracked_changes": []
    }  # fmt: skip


# -- config ----------------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["yes", 1, None, "true", [], {}])
def test_detect_must_be_a_boolean(w: CW, capsys, bad: object) -> None:  # noqa: ANN001
    w.repo_cfg["bootstrap"] = {"detect": bad}
    r = w.create(capsys, "--dry-run")
    assert r.code == 2


# -- validate (offline) ----------------------------------------------------------------------


def _validate(capsys, tmp_path: Path, repos: dict) -> dict:  # noqa: ANN001
    from tests.test_validate import config, run_validate

    root = tmp_path / "wt"
    root.mkdir(exist_ok=True)
    r = run_validate(capsys, "--json", "--config", config(tmp_path, root=str(root), repos=repos))
    assert r.code == 0, r.err
    data = r.json()
    validate("wtctl/cli/validate.json", data)
    return data


def test_validate_shows_the_table_for_a_repo_with_detect(capsys, tmp_path: Path) -> None:  # noqa: ANN001
    data = _validate(capsys, tmp_path, {"h/o/r": {"bootstrap": {"detect": True}}})
    (entry,) = data["checks"]["bootstrap_detect"]
    assert entry["repo"] == "h/o/r" and entry["mode"] == "detect"
    assert [(r["lockfile"], r["argv"]) for r in entry["lockfiles"]] == TABLE
    assert data["warnings"] == []


def test_validate_explicit_steps_win_with_a_warning(capsys, tmp_path: Path) -> None:  # noqa: ANN001
    steps = [{"argv": ["make", "deps"], "timeout": 9}]
    data = _validate(capsys, tmp_path, {"h/o/r": {"bootstrap": {"detect": True, "steps": steps}}})
    (entry,) = data["checks"]["bootstrap_detect"]
    assert entry == {
        "repo": "h/o/r",
        "mode": "explicit_steps",
        "steps": [{"argv": ["make", "deps"], "timeout": 9}],
    }
    assert [w["code"] for w in data["warnings"]] == ["bootstrap_detect_ignored"]
    assert data["warnings"][0]["key"] == "repos.h/o/r.bootstrap.detect"


def test_validate_auto_off(capsys, tmp_path: Path) -> None:  # noqa: ANN001
    data = _validate(capsys, tmp_path, {"h/o/r": {"bootstrap": {"detect": True, "auto": False}}})
    assert data["checks"]["bootstrap_detect"] == [{"repo": "h/o/r", "mode": "auto_off"}]


def test_validate_output_is_unchanged_without_detect(capsys, tmp_path: Path) -> None:  # noqa: ANN001
    data = _validate(
        capsys, tmp_path, {"h/o/r": {"bootstrap": {"steps": [{"argv": ["make"]}]}}, "h/o/s": {}}
    )
    assert set(data["checks"]) == {"root", "search_roots", "git"}
    assert data["warnings"] == []


def test_the_human_rerun_uses_detection_too(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    push_files(w, {"uv.lock": "x"})
    w.repo_cfg["bootstrap"] = {"detect": True}
    rec = ok(w.create(capsys, "--no-bootstrap"))["record"]
    assert lines(installer) == []
    r = w.cli(capsys, "bootstrap", rec["id"], human=True)
    assert r.code == 0, (r.out, r.err)
    assert lines(installer) == ["uv sync --frozen"]


def test_a_rerun_with_nothing_detected_changes_no_state(w: CW, capsys, installer: Path) -> None:  # noqa: ANN001
    w.repo_cfg["bootstrap"] = {"detect": True}
    rec = ok(w.create(capsys))["record"]  # no lockfile: state none
    r = w.cli(capsys, "bootstrap", rec["id"], human=True)
    assert r.code == 0, (r.out, r.err)
    data = r.json()
    assert data["bootstrap"]["state"] == "none" and data["bootstrap"]["steps"] == []
    assert any("no lockfile detected" in x for x in data["warnings"])
    assert w.records()[0]["bootstrap_state"] == "none"
    assert lines(installer) == []


def test_a_rerun_with_nothing_detected_but_copied_env_keeps_state_and_empties_steps(
    w: CW,
    capsys,  # noqa: ANN001
    installer: Path,
) -> None:
    push_files(w, {"uv.lock": "x"})
    w.repo_cfg["bootstrap"] = {"detect": True}
    rec = ok(w.create(capsys))["record"]
    assert lines(installer) == ["uv sync --frozen"]
    assert w.records()[0]["bootstrap_state"] == "ok"
    wt = Path(rec["path"])
    w.g(["rm", "-q", "uv.lock"], wt)  # the worktree's HEAD no longer holds a lockfile
    w.g(["commit", "-q", "-m", "drop lockfile"], wt)
    (w.clone / ".env").write_text("K=v\n")
    w.repo_cfg["copy_env"] = [".env"]
    runs = "SELECT MAX(run) AS n FROM bootstrap_runs WHERE record_id = ?"
    before = w.rows(runs, rec["id"])[0]["n"]
    r = w.cli(capsys, "bootstrap", rec["id"], "--copy-env", human=True)
    assert r.code == 0, (r.out, r.err)
    data = r.json()
    assert any("no lockfile detected" in x for x in data["warnings"])
    assert data["bootstrap"]["state"] == "ok" and w.records()[0]["bootstrap_state"] == "ok"
    assert data["bootstrap"]["steps"] == []
    assert w.rows(runs, rec["id"])[0]["n"] == before + 1
    assert (wt / ".env").exists()
    assert lines(installer) == ["uv sync --frozen"]  # no second install


def test_every_binary_of_the_table_is_guarded() -> None:
    assert {e.argv[0] for e in bootdetect.TABLE} <= set(MANAGERS)


def test_create_reads_the_lockfiles_once_and_runs_what_it_read(
    w: CW,
    capsys,  # noqa: ANN001
    installer: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    push_files(w, {"uv.lock": "x"})
    w.repo_cfg["bootstrap"] = {"detect": True}
    real = bootdetect.read_root_files
    calls: list[str] = []

    def spy(git, treeish, **kw):  # noqa: ANN001, ANN003, ANN202
        calls.append(treeish)
        return real(git, treeish, **kw)

    monkeypatch.setattr(bootdetect, "read_root_files", spy)
    data = ok(w.create(capsys))
    assert calls == ["HEAD"]
    assert [s["argv"] for s in data["bootstrap"]["steps"]] == [["uv", "sync", "--frozen"]]


def test_unreadable_lockfiles_warn_and_run_nothing(
    w: CW,
    capsys,  # noqa: ANN001
    installer: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    push_files(w, {"uv.lock": "x"})
    w.repo_cfg["bootstrap"] = {"detect": True}
    monkeypatch.setattr(bootdetect, "read_root_files", lambda *a, **k: None)
    data = ok(w.create(capsys))
    assert data["bootstrap"]["state"] == "none"
    assert "bootstrap.detect: the lockfiles of the worktree could not be read" in data["warnings"]
    assert lines(installer) == []


class FakeGit:
    def __init__(self, result: GitResult, content: bytes = b"") -> None:
        self.result, self.content, self.kw = result, content, {}

    def run(self, args, **kw):  # noqa: ANN001, ANN003, ANN201
        self.kw = kw
        Path(kw["stdout_path"]).write_bytes(self.content)
        return self.result


def test_the_tree_listing_is_capped_and_over_the_cap_is_unreadable() -> None:
    good = FakeGit(GitResult(0, b"", b""), tree(("100644", "blob", "uv.lock")))
    assert bootdetect.read_root_files(good, "HEAD") == {"uv.lock"}
    assert good.kw["max_stdout_bytes"] == bootdetect.MAX_TREE_BYTES
    over = FakeGit(GitResult(-9, b"", b"", output_limit=True), tree(("100644", "blob", "uv.lock")))
    assert bootdetect.read_root_files(over, "HEAD") is None
    assert bootdetect.read_root_files(FakeGit(GitResult(128, b"", b"")), "HEAD") is None
    assert (
        bootdetect.read_root_files(FakeGit(GitResult(0, b"", b"", timed_out=True)), "HEAD") is None
    )


def test_planned_steps_and_validate_show_sh_only_when_true(w: CW, capsys, tmp_path: Path) -> None:  # noqa: ANN001
    w.repo_cfg["bootstrap"] = {
        "detect": True,
        "steps": [{"argv": ["make deps && make"], "sh": True}, {"argv": ["make"]}],
    }
    planned = ok(w.create(capsys, "--dry-run"))["bootstrap"]["planned_steps"]
    validate("wtctl/cli/create.json", ok(w.create(capsys, "--dry-run")))
    assert planned[0]["sh"] is True and "sh" not in planned[1]
    data = _validate(
        capsys, tmp_path, {"h/o/r": {"bootstrap": {"detect": True, "steps": [
            {"argv": ["a && b"], "sh": True}, {"argv": ["c"]}]}}}
    )  # fmt: skip
    (entry,) = data["checks"]["bootstrap_detect"]
    assert entry["steps"][0]["sh"] is True and "sh" not in entry["steps"][1]
