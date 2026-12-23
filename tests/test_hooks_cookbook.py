"""docs/hooks.md: the example scripts under docs/examples/hooks run end to end.

Each test drives the real scripts with the real ``wtctl`` (a one-line shim that runs
``python -m wtctl``), a scratch repository, a private HOME and XDG tree, stdin from /dev/null
or a stand-in payload, and no network. No caller is involved: the payloads are stand-ins.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

EXAMPLES = Path(__file__).resolve().parent.parent / "docs" / "examples" / "hooks"
CREATE = EXAMPLES / "wtctl-create.sh"
REMOVE = EXAMPLES / "wtctl-remove.sh"
FINISH = EXAMPLES / "wtctl-finish.sh"

pytestmark = pytest.mark.skipif(shutil.which("python3") is None, reason="needs python3")


class World:
    def __init__(self, tmp: Path, home: Path) -> None:
        self.tmp = tmp
        self.clone = tmp / "repo"
        self.root = tmp / "worktrees"
        bindir = tmp / "bin"
        bindir.mkdir()
        shim = bindir / "wtctl"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -m wtctl "$@"\n')
        shim.chmod(0o755)
        self.env = {
            "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(home),
            "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(home / ".local" / "state"),
            "XDG_DATA_HOME": str(home / ".local" / "share"),
            "XDG_CACHE_HOME": str(home / ".cache"),
            "TMPDIR": str(tmp),
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.test",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.test",
            "LC_ALL": "C",
        }
        self.git("init", "-q", "-b", "main", str(self.clone), cwd=tmp)
        self.commit("c1")

    def git(self, *argv: str, cwd: Path | None = None) -> str:
        r = subprocess.run(
            ["git", *argv], cwd=cwd or self.clone, env=self.env, stdin=subprocess.DEVNULL,
            capture_output=True, text=True, timeout=30,
        )  # fmt: skip
        assert r.returncode == 0, (argv, r.stderr)
        return r.stdout.strip()

    def commit(self, name: str, cwd: Path | None = None) -> str:
        cwd = cwd or self.clone
        (cwd / f"{name}.txt").write_text(name)
        self.git("add", ".", cwd=cwd)
        self.git("commit", "-q", "-m", name, cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def configure(self, extra: str = "") -> None:
        """The documented local-mode example, with the placeholders filled in."""
        text = (EXAMPLES / "config-local.yaml").read_text()
        text = text.replace("/path/to/repo", str(self.clone))
        text = text.replace("/path/to/worktrees", str(self.root))
        cfg = Path(self.env["XDG_CONFIG_HOME"]) / "wtctl" / "config.yaml"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(text + extra)

    def run(
        self,
        script: Path,
        payload: object | str | None,
        env: dict[str, str] | None = None,
        timeout: int = 120,
    ) -> subprocess.CompletedProcess[str]:
        stdin = None
        if payload is not None:
            stdin = payload if isinstance(payload, str) else json.dumps(payload)
        return subprocess.run(
            [str(script)], input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
            env={**self.env, **(env or {})}, capture_output=True, text=True, timeout=timeout,
        )  # fmt: skip

    def create(self, name: str = "feat", env: dict[str, str] | None = None) -> Path:
        r = self.run(CREATE, {"name": name, "cwd": str(self.clone)}, env)
        assert r.returncode == 0, r.stderr
        return Path(r.stdout.strip())

    def remove(
        self, path: Path | str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self.run(REMOVE, {"worktree_path": str(path)}, env)


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> World:
    world = World(tmp_path, private_home)
    world.configure()
    return world


def one_line(text: str) -> str:
    assert text.endswith("\n") and text.count("\n") == 1, repr(text)
    return text[:-1]


# -- create -----------------------------------------------------------------------------------


def test_create_prints_only_the_path(w: World) -> None:
    r = w.run(CREATE, {"name": "feat", "cwd": str(w.clone), "session_id": "x"})
    assert r.returncode == 0, r.stderr
    path = Path(one_line(r.stdout))
    assert path == w.root / "app-feat"  # one level below the worktree root
    assert path.is_dir() and (path / "c1.txt").is_file()
    assert w.git("branch", "--show-current", cwd=path) == "wt/feat"
    record = json.loads(
        subprocess.run(
            ["wtctl", "--json", "show", str(path)],
            env=w.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout
    )  # fmt: skip
    assert [h["holder"] if isinstance(h, dict) else h for h in record["holders"]] == ["hook"]


def test_create_runs_no_project_bootstrap(w: World) -> None:
    marker = w.tmp / "ran"
    w.configure(
        "    bootstrap:\n      steps:\n"
        f'        - argv: ["touch", "{marker}"]\n'
    )  # fmt: skip
    w.create("feat")
    assert not marker.exists()


def test_create_from_head_with_base_starts_at_the_checked_out_commit(w: World) -> None:
    w.git("switch", "-q", "-c", "topic")
    head = w.commit("c2")
    r = w.run(CREATE, {"name": "ontop", "cwd": str(w.clone)},
              {"WTCTL_HOOK_FROM_HEAD": "1", "WTCTL_HOOK_BASE": "main"})  # fmt: skip
    assert r.returncode == 0, r.stderr
    path = Path(one_line(r.stdout))
    assert w.git("rev-parse", "HEAD", cwd=path) == head


def test_create_from_head_detached_without_base_fails_with_the_error_line(w: World) -> None:
    w.git("checkout", "-q", "--detach")
    r = w.run(CREATE, {"name": "x", "cwd": str(w.clone)}, {"WTCTL_HOOK_FROM_HEAD": "1"})
    assert r.returncode == 2
    assert r.stdout == ""
    assert r.stderr.startswith("wtctl: usage: ")
    assert r.stderr.count("\n") == 1


def test_create_failure_outside_a_repository(w: World) -> None:
    elsewhere = w.tmp / "nothing"
    elsewhere.mkdir()
    r = w.run(CREATE, {"name": "x", "cwd": str(elsewhere)})
    assert r.returncode == 10
    assert r.stdout == ""
    assert r.stderr.startswith("wtctl: not_found: ")
    assert r.stderr.count("\n") == 1


def test_create_failure_name_in_use_by_another_holder_keeps_stdout_empty(w: World) -> None:
    w.create("same")
    # same name, other holder (made directly): wtctl refuses with path_exists
    other = subprocess.run(
        ["wtctl", "create", "--here", "--name", "same", "--holder", "other", "--no-bootstrap",
         "--actor", "auto:other"],
        cwd=w.clone, env=w.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip
    assert other.returncode == 20
    r = w.run(CREATE, {"name": "same", "cwd": str(w.clone)})
    assert r.returncode == 0  # same name and holder: the first call's record, same path
    assert one_line(r.stdout) == str(w.root / "app-same")


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "not json",
        "[]",
        "{}",
        '{"name": 7}',
        '{"name": ""}',
        '{"name": "-rf"}',
        '{"name": ".hidden"}',
        '{"name": "a/b"}',
        '{"name": "a b"}',
        '{"name": "a\\nb"}',
        '{"name": "$(touch PWNED)"}',
        '{"name": "`touch PWNED`"}',
        '{"name": "x;touch PWNED"}',
        '{"name": "caf\\u00e9"}',
        json.dumps({"name": "n" * 65}),
        '{"name": "ok", "cwd": "relative/dir"}',
    ],
)
def test_create_rejects_hostile_payloads(w: World, payload: str) -> None:
    r = w.run(CREATE, payload)
    assert r.returncode == 2
    assert r.stdout == ""
    assert r.stderr.startswith("wtctl: usage: ") and r.stderr.count("\n") == 1
    assert not (w.tmp / "PWNED").exists() and not Path("PWNED").exists()
    assert not w.root.exists() or not any(w.root.iterdir())


def test_create_accepts_a_64_character_name(w: World) -> None:
    name = "n" * 64
    assert w.create(name).name == "app-" + name


@pytest.mark.parametrize(
    "env",
    [
        {"WTCTL_HOOK_CALLER": "bad caller"},
        {"WTCTL_HOOK_CALLER": "x" * 65},
        {"WTCTL_HOOK_LEASE_WAIT": "0s"},
        {"WTCTL_HOOK_LEASE_WAIT": "5"},
        {"WTCTL_HOOK_BASE": "--upload-pack=x"},
        {"WTCTL_HOOK_BASE": "a b"},
    ],
)
def test_create_rejects_hostile_settings(w: World, env: dict[str, str]) -> None:
    r = w.run(CREATE, {"name": "x", "cwd": str(w.clone)}, env)
    assert r.returncode == 2 and r.stdout == "" and r.stderr.startswith("wtctl: usage: ")


def test_create_failure_ref_not_found_prints_nothing_on_stdout(w: World) -> None:
    # A bootstrap-free failure with the real CLI: a missing base branch.
    r = w.run(CREATE, {"name": "x", "cwd": str(w.clone)},
              {"WTCTL_HOOK_FROM_HEAD": "1", "WTCTL_HOOK_BASE": "nope"})  # fmt: skip
    assert r.returncode == 12 and r.stdout == ""
    assert r.stderr.startswith("wtctl: ref_not_found: ")


def fake_wtctl(w: World, body: str) -> Path:
    fake = w.tmp / "fake-wtctl"
    fake.write_text("#!/bin/sh\n" + body)
    fake.chmod(0o755)
    return fake


def test_create_exit_12_with_a_kept_path_on_wtctl_stdout_prints_nothing(w: World) -> None:
    # wtctl exits 12 and prints the kept worktree's path on stdout (a failed post-create
    # script or env-file write); the real CLI cannot get here without project setup, so a
    # fake wtctl stands in. The script must drop that path.
    fake = fake_wtctl(
        w,
        "echo /path/to/kept\necho 'wtctl: create_failed: post-create failed (kept)' >&2\nexit 12\n",
    )
    r = w.run(CREATE, {"name": "x", "cwd": str(w.clone)}, {"WTCTL_BIN": str(fake)})
    assert r.returncode == 12 and r.stdout == ""
    assert r.stderr == "wtctl: create_failed: post-create failed (kept)\n"


def test_create_twice_with_the_same_name_and_holder_returns_the_same_path(w: World) -> None:
    first = w.run(CREATE, {"name": "same", "cwd": str(w.clone)})
    second = w.run(CREATE, {"name": "same", "cwd": str(w.clone)})
    assert first.returncode == 0 and second.returncode == 0, (first.stderr, second.stderr)
    assert one_line(first.stdout) == one_line(second.stdout) == str(w.root / "app-same")


@pytest.mark.parametrize(
    "payload",
    [
        '{"name": "ok1\\n"}',
        '{"name": "ok1\\u0000"}',
        '{"name": "ok1", "cwd": "/tmp\\n"}',
        '{"name": "ok1", "cwd": "/tmp\\u0000"}',
        '{"name": "ok1", "cwd": 5}',
        '{"name": "ok1", "cwd": ""}',
        '{"name": "ok1", "cwd": null}',
        '{"name": "ok1", "cwd": ["/tmp"]}',
    ],
)
def test_create_rejects_trailing_newlines_nul_and_a_non_string_cwd(w: World, payload: str) -> None:
    r = w.run(CREATE, payload)
    assert r.returncode == 2 and r.stdout == ""
    assert r.stderr.startswith("wtctl: usage: ") and r.stderr.count("\n") == 1
    assert not w.root.exists() or not any(w.root.iterdir())


def test_create_accepts_a_payload_without_cwd(w: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # an absent "cwd" stays allowed: the current directory is the repository
    r = subprocess.run(
        [str(CREATE)], input='{"name": "nocwd"}', cwd=w.clone, env=w.env,
        capture_output=True, text=True, timeout=120,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    assert one_line(r.stdout) == str(w.root / "app-nocwd")


@pytest.mark.parametrize("script", ["create", "remove"])
def test_a_sigterm_ends_the_script_without_going_on(w: World, script: str) -> None:
    started = w.tmp / "fake-started"
    answer = "/path/to/wt" if script == "create" else "{}"
    fake = fake_wtctl(w, f"touch {started}\nsleep 2\necho '{answer}'\nexit 0\n")
    payload = (
        {"name": "x", "cwd": str(w.clone)} if script == "create" else {"worktree_path": "/p/x"}
    )
    stdin_file = w.tmp / "sigterm-payload.json"
    stdin_file.write_text(json.dumps(payload))
    with stdin_file.open() as stdin:
        proc = subprocess.Popen(
            [str(CREATE if script == "create" else REMOVE)],
            stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env={**w.env, "WTCTL_BIN": str(fake)}, text=True,
        )  # fmt: skip
    try:
        deadline = time.monotonic() + 30
        while not started.exists():
            assert time.monotonic() < deadline, "the fake wtctl never started"
            time.sleep(0.05)
        proc.terminate()  # the exact pid we started
        out, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)
    assert proc.returncode == 143
    assert out == ""
    assert not list(w.tmp.glob("wtctl-create.*")) and not list(w.tmp.glob("wtctl-remove.*"))


# -- remove -----------------------------------------------------------------------------------


def test_remove_removed(w: World) -> None:
    path = w.create("feat")
    r = w.remove(path)
    assert (r.returncode, r.stdout, r.stderr) == (0, "removed\n", "")
    assert not path.exists()


def test_remove_refused_unmerged_in_local_mode_then_finish_then_removed(w: World) -> None:
    path = w.create("feat")
    w.commit("work", cwd=path)
    r = w.remove(path)
    assert r.returncode == 20 and r.stdout == "refused_unmerged\n"
    assert r.stderr.startswith("wtctl: refused: ") and r.stderr.rstrip().endswith("(unmerged)")
    assert r.stderr.count("\n") == 1
    assert path.is_dir()
    f = finish(w)
    assert f.returncode == 0, f.stderr
    assert one_line(f.stdout) == w.git("rev-parse", "main")
    assert (w.clone / "work.txt").is_file()
    r = w.remove(path)
    assert (r.returncode, r.stdout) == (0, "removed\n"), r.stderr
    assert not path.exists()


def test_remove_squash_merge_is_still_refused(w: World) -> None:
    path = w.create("feat")
    w.commit("work", cwd=path)
    w.git("merge", "--squash", "wt/feat")
    w.git("commit", "-q", "-m", "squashed")
    r = w.remove(path)
    assert r.returncode == 20 and r.stdout == "refused_unmerged\n"
    assert path.is_dir()


def test_remove_refused_in_use_with_a_live_process(w: World) -> None:
    path = w.create("feat")
    sleeper = subprocess.Popen(
        ["sleep", "60"], cwd=path, env=w.env, stdin=subprocess.DEVNULL, start_new_session=True
    )
    try:
        r = w.remove(path, {"WTCTL_HOOK_WAIT_IDLE": "1s"})
    finally:
        sleeper.terminate()  # the exact child we started
        sleeper.wait(timeout=10)
    assert r.returncode == 20 and r.stdout == "refused_in_use\n"
    assert r.stderr.rstrip().endswith("(in_use)") and r.stderr.count("\n") == 1
    assert path.is_dir()


def test_remove_refused_in_use_when_dirty(w: World) -> None:
    path = w.create("feat")
    (path / "scratch.txt").write_text("uncommitted")
    r = w.remove(path)
    assert r.returncode == 20 and r.stdout == "refused_in_use\n"
    assert r.stderr.rstrip().endswith("(dirty)")


def test_remove_busy_when_a_lease_is_held(w: World) -> None:
    path = w.create("feat")
    marker = w.tmp / "hook-running"
    w.configure(
        "hooks:\n  pre-remove:\n"
        f'    - cmd: "touch {marker} && sleep 8"\n      timeout: 30\n'
    )  # fmt: skip
    payload = w.tmp / "payload.json"
    payload.write_text(json.dumps({"worktree_path": str(path)}))
    with payload.open() as stdin:
        first = subprocess.Popen(
            [str(REMOVE)], stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=w.env, text=True,
        )  # fmt: skip
    try:
        deadline = time.monotonic() + 60
        while not marker.exists():
            assert time.monotonic() < deadline, "the pre-remove hook never started"
            time.sleep(0.1)
        r = w.remove(path, {"WTCTL_HOOK_LEASE_WAIT": "1s"})
    finally:
        out, err = first.communicate(timeout=120)
    assert r.returncode == 12 and r.stdout == "busy\n"
    assert r.stderr.startswith("wtctl: busy: ") and r.stderr.count("\n") == 1
    assert (first.returncode, out) == (0, "removed\n"), err  # the first call was undisturbed


def test_remove_error_for_an_unknown_path(w: World) -> None:
    r = w.remove(w.root / "app-ghost")
    assert r.returncode == 10 and r.stdout == "error\n"
    assert r.stderr.startswith("wtctl: not_found: ") and r.stderr.count("\n") == 1


def test_remove_a_second_time_is_an_error_not_a_loop(w: World) -> None:
    path = w.create("feat")
    assert w.remove(path).stdout == "removed\n"
    r = w.remove(path)
    assert r.returncode == 10 and r.stdout == "error\n"


def test_remove_with_a_vetoing_hook_is_an_error(w: World) -> None:
    path = w.create("feat")
    w.configure('hooks:\n  pre-remove:\n    - cmd: "exit 1"\n')
    r = w.remove(path)
    assert r.returncode == 11 and r.stdout == "error\n"
    assert path.is_dir()


@pytest.mark.parametrize(
    "payload",
    [
        "",
        "[]",
        "{}",
        '{"worktree_path": 3}',
        '{"worktree_path": "relative/feat"}',
        '{"worktree_path": "-rf"}',
        '{"worktree_path": "/path/with\\nnewline/feat"}',
    ],
)
def test_remove_rejects_hostile_payloads(w: World, payload: str) -> None:
    r = w.run(REMOVE, payload)
    assert r.returncode == 2 and r.stdout == "error\n"
    assert r.stderr.startswith("wtctl: usage: ") and r.stderr.count("\n") == 1


@pytest.mark.parametrize(
    "path", ["/path/to/--force", "/path/to/a b", "/", "/path/$(touch PWNED)", "/p/`touch PWNED`"]
)
def test_remove_passes_an_odd_absolute_path_as_one_argument(w: World, path: str) -> None:
    # An absolute path cannot be read as an option; wtctl finds no record for it. Nothing is run.
    r = w.run(REMOVE, {"worktree_path": path})
    assert r.returncode == 10 and r.stdout == "error\n"
    assert r.stderr.startswith("wtctl: not_found: ") and r.stderr.count("\n") == 1
    assert not (w.tmp / "PWNED").exists()


def test_remove_wtctl_with_no_json_answer_is_an_error(w: World) -> None:
    fake = w.tmp / "fake-wtctl"
    fake.write_text("#!/bin/sh\necho 'not json'\nexit 0\n")
    fake.chmod(0o755)
    r = w.remove(w.root / "app-x", {"WTCTL_BIN": str(fake)})
    assert r.returncode == 1 and r.stdout == "error\n"
    assert r.stderr.startswith("wtctl: error: ") and r.stderr.count("\n") == 1


@pytest.mark.parametrize(
    ("answer", "code", "want"),
    [
        ('{"outcome": "refused_other"}', 20, "refused_other"),
        ('{"outcome": "bogus"}', 20, "error"),
        ("{}", 20, "error"),
        ('{"outcome": "removed"}', 20, "error"),
        ('{"outcome": "refused_unmerged"}', 0, "refused_unmerged"),
    ],
)
def test_remove_maps_the_outcome_member(w: World, answer: str, code: int, want: str) -> None:
    fake = w.tmp / "fake-wtctl"
    fake.write_text(
        f"#!/bin/sh\necho 'wtctl: refused: nope (x)' >&2\nprintf '%s' '{answer}'\nexit {code}\n"
    )
    fake.chmod(0o755)
    r = w.remove(w.root / "app-x", {"WTCTL_BIN": str(fake)})
    assert r.stdout == want + "\n"
    assert r.returncode != 0


# -- finish (plain git) -----------------------------------------------------------------------


def finish(
    w: World, branch: str = "wt/feat", base: str = "main"
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(FINISH), str(w.clone), branch, base],
        env=w.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip


def test_finish_fast_forwards(w: World) -> None:
    path = w.create("feat")
    tip = w.commit("work", cwd=path)
    r = finish(w)
    assert r.returncode == 0, r.stderr
    assert w.git("rev-parse", "main") == tip == one_line(r.stdout)
    assert w.git("rev-list", "--merges", "main") == ""


def test_finish_makes_a_merge_commit_when_the_base_moved(w: World) -> None:
    path = w.create("feat")
    tip = w.commit("work", cwd=path)
    w.commit("elsewhere")
    r = finish(w)
    assert r.returncode == 0, r.stderr
    merged = one_line(r.stdout)
    assert w.git("rev-parse", f"{merged}^2") == tip
    assert w.remove(path).stdout == "removed\n"


def test_finish_refuses_a_dirty_main_tree(w: World) -> None:
    path = w.create("feat")
    w.commit("work", cwd=path)
    (w.clone / "untracked.txt").write_text("x")
    r = finish(w)
    assert r.returncode == 20 and r.stdout == ""
    assert w.git("rev-parse", "main") == w.git("rev-parse", "HEAD")
    assert not (w.clone / "work.txt").exists()


def test_finish_refuses_when_the_main_checkout_is_on_another_branch(w: World) -> None:
    w.create("feat")
    w.git("switch", "-q", "-c", "other")
    assert finish(w).returncode == 20


def test_finish_leaves_a_conflict_to_a_person_and_touches_nothing(w: World) -> None:
    path = w.create("feat")
    (path / "c1.txt").write_text("worktree side")
    w.git("commit", "-aq", "-m", "w", cwd=path)
    (w.clone / "c1.txt").write_text("main side")
    w.git("commit", "-aq", "-m", "m")
    before = w.git("rev-parse", "HEAD")
    r = finish(w)
    assert r.returncode == 21 and r.stdout == ""
    assert w.git("rev-parse", "HEAD") == before
    assert w.git("status", "--porcelain") == ""


@pytest.mark.parametrize("branch", ["", "-x", "a b", "a;b", "$(x)"])
def test_finish_rejects_hostile_names(w: World, branch: str) -> None:
    assert finish(w, branch=branch).returncode == 2
    assert finish(w, base=branch).returncode == 2


def test_finish_with_the_wrong_number_of_arguments(w: World) -> None:
    r = subprocess.run([str(FINISH)], env=w.env, capture_output=True, text=True)
    assert r.returncode == 2


# -- config and settings examples -------------------------------------------------------------


def test_config_examples_validate_and_use_a_shallow_layout(w: World) -> None:
    for name, repo_id in (
        ("config-local.yaml", "local/app"),
        ("config-remote.yaml", "github.com/example/app"),
    ):
        data = yaml.safe_load((EXAMPLES / name).read_text())
        assert list(data["repos"]) == [repo_id]
        assert data["repos"][repo_id]["worktree_path"] == "{root}/app-{name}"
        text = (EXAMPLES / name).read_text()
        text = text.replace("/path/to/repo", str(w.clone)).replace(
            "/path/to/worktrees", str(w.root)
        )
        cfg = w.tmp / f"{name}"
        cfg.write_text(text)
        r = subprocess.run(
            ["wtctl", "--config", str(cfg), "validate"],
            env=w.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        )  # fmt: skip
        assert r.returncode == 0, (name, r.stdout, r.stderr)


def test_config_suggest_output_is_the_starting_point_of_the_local_example(w: World) -> None:
    # No config yet: suggest prints the commented entry the example is derived from.
    cfg = Path(w.env["XDG_CONFIG_HOME"]) / "wtctl" / "config.yaml"
    cfg.unlink()
    r = subprocess.run(
        ["wtctl", "config", "suggest"],
        cwd=w.clone, env=w.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    lines = [ln[2:] for ln in r.stdout.splitlines() if ln.startswith("# ")]
    entry = yaml.safe_load("\n".join(lines))
    ((repo_id, fields),) = entry["repos"].items()
    assert repo_id == "local/repo"
    assert fields["local_mode"] is True and fields["remote"] is None and fields["base"] == "main"
    assert set(fields) == {"clone", "base", "local_mode", "remote"}


def test_settings_example_registers_both_hooks() -> None:
    data = json.loads((EXAMPLES / "settings.example.json").read_text())
    hooks = data["hooks"]
    assert set(hooks) == {"WorktreeCreate", "WorktreeRemove"}
    for event, script in (
        ("WorktreeCreate", "wtctl-create.sh"),
        ("WorktreeRemove", "wtctl-remove.sh"),
    ):
        (entry,) = hooks[event]
        (hook,) = entry["hooks"]
        assert hook["type"] == "command" and hook["command"].endswith("/" + script)
        assert (EXAMPLES / script).stat().st_mode & 0o111


@pytest.mark.parametrize(
    ("file", "field"), [("create.json", "name"), ("remove.json", "worktree_path")]
)
def test_stand_in_payloads_are_objects_with_the_field(file: str, field: str) -> None:
    data = json.loads((EXAMPLES / "payloads" / file).read_text())
    assert isinstance(data[field], str)


def test_scripts_are_executable_and_strict() -> None:
    for script in (CREATE, REMOVE, FINISH):
        assert script.stat().st_mode & 0o111
        text = script.read_text()
        assert text.startswith("#!/bin/sh\n") and "\nset -eu\n" in text
        assert "eval " not in text


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
@pytest.mark.parametrize("script", [CREATE, REMOVE, FINISH], ids=lambda p: p.name)
def test_scripts_are_shellcheck_clean(script: Path) -> None:
    r = subprocess.run(["shellcheck", "-s", "sh", str(script)], capture_output=True, text=True)
    assert r.returncode == 0, r.stdout


def test_config_suggest_for_a_repo_with_a_remote_gives_clone_and_base_only(w: World) -> None:
    w.git("remote", "add", "origin", "https://github.com/example/app.git")
    (Path(w.env["XDG_CONFIG_HOME"]) / "wtctl" / "config.yaml").unlink()
    r = subprocess.run(
        ["wtctl", "config", "suggest"],
        cwd=w.clone, env=w.env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip
    assert r.returncode == 0, r.stderr
    lines = [ln[2:] for ln in r.stdout.splitlines() if ln.startswith("# ")]
    ((repo_id, fields),) = yaml.safe_load("\n".join(lines))["repos"].items()
    assert repo_id == "github.com/example/app"
    assert set(fields) == {"clone", "base"}


# -- review round 1: remove hardening ---------------------------------------------------------


def test_remove_non_string_outcome_is_an_error_with_a_clean_stderr(w: World) -> None:
    deep = "[" * 100000
    for answer in ('{"error": {"outcome": [1]}}', '{"error": {"outcome": {"a": 1}}}', deep):
        fake = fake_wtctl(
            w,
            f"echo 'wtctl: refused: nope (x)' >&2\nprintf '%s' '{answer}'\nexit 20\n",
        )
        r = w.remove(w.root / "app-x", {"WTCTL_BIN": str(fake)})
        assert r.stdout == "error\n", answer[:30]
        assert r.stderr == "wtctl: refused: nope (x)\n", (answer[:30], r.stderr[:200])


def test_remove_strips_control_characters_from_the_error_line(w: World) -> None:
    fake = fake_wtctl(
        w,
        "printf 'wtctl: refused: \\033]0;title\\007red\\033[31m\\177 (x)\\n' >&2\n"
        'printf \'%s\' \'{"error": {"outcome": "refused_other"}}\'\nexit 20\n',
    )
    r = w.remove(w.root / "app-x", {"WTCTL_BIN": str(fake)})
    assert r.stdout == "refused_other\n"
    assert r.stderr == "wtctl: refused: ]0;titlered[31m (x)\n"


@pytest.mark.parametrize("path", ["/p/feat\\n", "/p/feat\\u0000x"])
def test_remove_rejects_a_trailing_newline_or_nul_in_the_path(w: World, path: str) -> None:
    r = w.run(REMOVE, '{"worktree_path": "' + path + '"}')
    assert r.returncode == 2 and r.stdout == "error\n"
    assert r.stderr.startswith("wtctl: usage: ") and r.stderr.count("\n") == 1


# refused_other is covered with a fake wtctl only (test_remove_maps_the_outcome_member). The real
# CLI has no cheap case: removing the main clone is not_found, an adopted worktree is
# confirmation_required, and changing the repo config after create (adding a bootstrap step)
# still removes cleanly, so repo_config_changed is not reachable that way.


# -- review round 1: finish hardening ---------------------------------------------------------


def test_finish_uses_the_branch_not_a_tag_of_the_same_name(w: World) -> None:
    path = w.create("feat")
    tip = w.commit("work", cwd=path)
    w.commit("elsewhere")
    old = w.git("rev-parse", "refs/heads/main~1")
    w.git("tag", "wt/feat", old)  # a tag named like the branch, pointing elsewhere
    w.git("tag", "main", old)  # and one named like the base
    r = finish(w)
    assert r.returncode == 0, r.stderr
    merged = one_line(r.stdout)
    assert w.git("rev-parse", f"{merged}^2") == tip
    assert w.git("rev-parse", "refs/heads/main") == merged


def test_finish_fast_forward_uses_the_branch_not_a_tag(w: World) -> None:
    path = w.create("feat")
    tip = w.commit("work", cwd=path)
    w.git("tag", "wt/feat", w.git("rev-parse", "refs/heads/main"))
    r = finish(w)
    assert r.returncode == 0, r.stderr
    assert w.git("rev-parse", "refs/heads/main") == tip


def test_finish_refuses_to_overwrite_an_ignored_file_of_the_main_checkout(w: World) -> None:
    (w.clone / ".gitignore").write_text("secret.txt\n")
    w.git("add", ".gitignore")
    w.git("commit", "-q", "-m", "ignore")
    path = w.create("feat")
    (path / "secret.txt").write_text("from the branch")
    w.git("add", "-f", "secret.txt", cwd=path)
    w.git("commit", "-q", "-m", "w", cwd=path)
    (w.clone / "secret.txt").write_text("local only")
    before = w.git("rev-parse", "refs/heads/main")
    r = finish(w)
    assert r.returncode == 20 and r.stdout == ""
    assert "ignored" in r.stderr and "secret.txt" in r.stderr
    assert (w.clone / "secret.txt").read_text() == "local only"
    assert w.git("rev-parse", "refs/heads/main") == before


def test_finish_merges_when_the_ignored_file_is_not_in_the_branch(w: World) -> None:
    (w.clone / ".gitignore").write_text("secret.txt\n")
    w.git("add", ".gitignore")
    w.git("commit", "-q", "-m", "ignore")
    path = w.create("feat")
    tip = w.commit("work", cwd=path)
    (w.clone / "secret.txt").write_text("local only")
    r = finish(w)
    assert r.returncode == 0, r.stderr
    assert w.git("rev-parse", "refs/heads/main") == tip == one_line(r.stdout)
    assert (w.clone / "secret.txt").read_text() == "local only"


def test_finish_does_not_run_the_repository_fsmonitor(w: World) -> None:
    marker = w.tmp / "fsmonitor-ran"
    hook = w.tmp / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    w.git("config", "core.fsmonitor", str(hook))
    path = w.create("feat")
    w.commit("work", cwd=path)
    marker.unlink(missing_ok=True)
    r = finish(w)
    assert r.returncode == 0, r.stderr
    assert not marker.exists()


def git_shim(w: World, merge_tree: str, version: str | None = None) -> dict[str, str]:
    """A `git` on PATH that fakes `merge-tree` (and optionally `--version`); all else is real."""
    real = shutil.which("git", path=w.env["PATH"])
    assert real is not None
    shimdir = w.tmp / "gitshim"
    shimdir.mkdir()
    shim = shimdir / "git"
    version_case = (
        f'    --version) echo "git version {version}"; exit 0 ;;\n' if version is not None else ""
    )
    shim.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  case "$a" in\n'
        f"{version_case}"
        f"    merge-tree) {merge_tree} ;;\n"
        "  esac\n"
        "done\n"
        f'exec "{real}" "$@"\n'
    )
    shim.chmod(0o755)
    return {"PATH": f"{shimdir}{os.pathsep}{w.env['PATH']}"}


def diverge(w: World) -> Path:
    path = w.create("feat")
    w.commit("work", cwd=path)
    w.commit("elsewhere")
    return path


def test_finish_a_merge_tree_failure_is_an_error_not_a_conflict(w: World) -> None:
    diverge(w)
    shim = git_shim(w, "echo 'fatal: boom' >&2; exit 128")
    before = w.git("rev-parse", "HEAD")
    r = subprocess.run(
        [str(FINISH), str(w.clone), "wt/feat", "main"], env={**w.env, **shim},
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip
    assert r.returncode == 1 and r.stdout == ""
    assert "boom" in r.stderr and "conflict" not in r.stderr
    assert w.git("rev-parse", "HEAD") == before


def run_finish_with(w: World, shim: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(FINISH), str(w.clone), "wt/feat", "main"], env={**w.env, **shim},
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip


def test_finish_a_check_ignore_failure_fails_closed(w: World) -> None:
    path = w.create("feat")
    w.commit("work", cwd=path)
    before = w.git("rev-parse", "HEAD")
    shim = git_shim(w, "exit 0")
    shimgit = Path(shim["PATH"].split(os.pathsep)[0]) / "git"
    shimgit.write_text(
        shimgit.read_text().replace(
            "    merge-tree)",
            "    check-ignore) echo 'fatal: boom' >&2; exit 128 ;;\n    merge-tree)",
            1,
        )
    )
    r = run_finish_with(w, shim)
    assert r.returncode == 1 and r.stdout == ""
    assert "check-ignore failed" in r.stderr and "boom" in r.stderr
    assert w.git("rev-parse", "HEAD") == before
    assert w.git("rev-parse", "refs/heads/main") == before


def test_finish_with_a_symlinked_directory_in_the_main_checkout_fails_closed(w: World) -> None:
    (w.clone / ".gitignore").write_text("d\n")
    w.git("add", ".gitignore")
    w.git("commit", "-q", "-m", "ignore")
    path = w.create("feat")
    (path / "d").mkdir()
    (path / "d" / "f").write_text("x")
    w.git("add", "-f", "d/f", cwd=path)
    w.git("commit", "-q", "-m", "w", cwd=path)
    elsewhere = w.tmp / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "f").write_text("keep")
    (w.clone / "d").symlink_to(elsewhere)
    before = w.git("rev-parse", "refs/heads/main")
    r = finish(w)
    assert r.returncode != 0 and r.stdout == ""
    assert w.git("rev-parse", "refs/heads/main") == before
    assert (elsewhere / "f").read_text() == "keep"


def test_finish_a_real_conflict_is_still_exit_21_through_a_merge_tree_status_of_1(
    w: World,
) -> None:
    diverge(w)
    shim = git_shim(w, "exit 1")
    r = subprocess.run(
        [str(FINISH), str(w.clone), "wt/feat", "main"], env={**w.env, **shim},
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip
    assert r.returncode == 21 and "conflict" in r.stderr


def test_finish_needs_git_2_38(w: World) -> None:
    diverge(w)
    shim = git_shim(w, "exit 0", version="2.37.9")
    before = w.git("rev-parse", "HEAD")
    r = subprocess.run(
        [str(FINISH), str(w.clone), "wt/feat", "main"], env={**w.env, **shim},
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
    )  # fmt: skip
    assert r.returncode == 1 and r.stdout == ""
    assert "needs git 2.38 or newer (wtctl itself needs 2.34.1)" in r.stderr
    assert w.git("rev-parse", "HEAD") == before


def test_create_a_lone_surrogate_in_the_payload_is_a_clean_rejection(w: World) -> None:
    r = w.run(CREATE, '{"name":"a\\ud800"}', {"WTCTL_BIN": "/bin/false"})
    assert r.returncode == 2 and r.stdout == ""
    assert r.stderr.startswith("wtctl: usage: ") and r.stderr.count("\n") == 1
    assert "Traceback" not in r.stderr


def test_remove_a_lone_surrogate_in_the_payload_is_a_clean_rejection(w: World) -> None:
    r = w.run(REMOVE, '{"worktree_path":"/a\\ud800"}', {"WTCTL_BIN": "/bin/false"})
    assert r.returncode == 2 and r.stdout == "error\n"
    assert r.stderr.startswith("wtctl: usage: ") and r.stderr.count("\n") == 1
    assert "Traceback" not in r.stderr
