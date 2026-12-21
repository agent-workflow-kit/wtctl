"""Local mode and ``remote: null`` in the commands, before they can honor them (issue #117).

``validate`` checks the config; a command that needs a remote refuses a repo without one and
changes nothing; ``local_mode`` alone changes no removal yet (create in local mode:
``test_local_create``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.createlib import CW, REPO
from tests.helpers import Run, run_cli
from tests.schemacheck import validate

LOCAL = "local/x"


@pytest.fixture
def world(tmp_path: Path, private_home: Path) -> CW:
    w = CW(tmp_path, private_home).build()
    return w


def no_remote(w: CW, clone: Path | None = None) -> None:
    """Make the world's config name one repo without a remote."""
    cfg = {"remote": None, "local_mode": True, "base": "main", "clone": str(clone or w.clone)}
    w.config = lambda: _write(w, {LOCAL: cfg})  # type: ignore[method-assign]


def _write(w: CW, repos: dict[str, object]) -> str:
    import json

    path = w.tmp / "config.yaml"
    path.write_text(json.dumps({**w.top, "auto_clone": True, "repos": repos}))
    return str(path)


def assert_refused(w: CW, r: Run) -> None:
    assert r.code == 2, (r.out, r.err)
    error = r.json()["error"]
    validate("wtctl/cli/error.json", r.json())
    assert error["code"] == "usage"
    assert "remote: null" in error["message"]
    assert w.count("records") == 0
    assert w.count("clones") == 0


@pytest.mark.parametrize("missing_clone", [False, True])
@pytest.mark.parametrize(
    "argv",
    [
        ("locate", LOCAL),
        ("clone", LOCAL),
        ("create", "--repo", LOCAL),
        ("create", "--repo", LOCAL, "--dry-run"),
        ("create", "--throwaway", "--repo", LOCAL, "--ref", "0" * 40),
        ("create", "--throwaway", "--repo", LOCAL, "--ref", "0" * 40, "--source", "local"),
        ("create", "--throwaway", "--repo", LOCAL, "--ref", "0" * 40, "--source", "remote"),
    ],
)
def test_commands_refuse_a_repo_without_a_remote(
    capsys: pytest.CaptureFixture[str], world: CW, argv: tuple[str, ...], missing_clone: bool
) -> None:
    clone = world.tmp / "absent" if missing_clone else None
    no_remote(world, clone)
    before = world.snapshot()
    assert_refused(world, world.cli(capsys, *argv))
    assert world.snapshot() == before
    assert not (world.tmp / "absent").exists()  # never cloned from a URL built from the id


def test_adopt_refuses_a_repo_without_a_remote(
    capsys: pytest.CaptureFixture[str], world: CW
) -> None:
    tree = world.tmp / "mine"
    world.g(["worktree", "add", "-q", str(tree), "local-b"])
    no_remote(world)
    assert_refused(world, world.cli(capsys, "adopt", str(tree), "--repo", LOCAL, human=True))


def test_local_mode_alone_changes_no_removal(capsys: pytest.CaptureFixture[str], world: CW) -> None:
    world.repo_cfg["local_mode"] = True
    made = world.create(capsys, "--name", "n")
    assert made.code == 0, made.err
    tree = Path(made.json()["record"]["path"])
    pushed = world.commit("work", tree)
    world.g(["push", "-q", "origin", "HEAD"], tree)
    assert world.g(["rev-list", "--count", f"main..{pushed}"]) != "0"  # not in the local base
    # pushed but unmerged is still removable today; #120 flips this to a refusal
    removed = world.cli(capsys, "remove", made.json()["record"]["id"], "--yes")
    assert removed.code == 0, (removed.out, removed.err)


# -- validate ---------------------------------------------------------------------------


def run_validate(capsys: pytest.CaptureFixture[str], w: CW, *argv: str) -> Run:
    return run_cli(capsys, "--config", w.config(), "validate", "--json", *argv)


def test_validate_warns_for_local_mode_without_a_base(
    capsys: pytest.CaptureFixture[str], world: CW
) -> None:
    repos = {
        "h.example/o/b": {"local_mode": True},
        "h.example/o/a": {"local_mode": True},
        "h.example/o/based": {"local_mode": True, "base": "main"},
        "h.example/o/off": {},
        LOCAL: {"remote": None, "local_mode": True, "base": "main", "clone": str(world.clone)},
    }
    world.config = lambda: _write(world, repos)  # type: ignore[method-assign]
    r = run_validate(capsys, world)
    assert r.code == 0, r.err
    validate("wtctl/cli/validate.json", r.json())
    got = [(w["code"], w["key"]) for w in r.json()["warnings"]]
    assert got == [
        ("local_mode_no_base", "repos.h.example/o/a.base"),
        ("local_mode_no_base", "repos.h.example/o/b.base"),
    ]
    assert "warning: repos.h.example/o/a.base: " in r.err
    for warning in r.json()["warnings"]:  # #120 restores the unqualified wording
        assert "does not apply local mode yet" in warning["message"]


def test_validate_probe_of_a_repo_without_a_remote(
    capsys: pytest.CaptureFixture[str], world: CW
) -> None:
    no_remote(world)
    r = run_validate(capsys, world, "--probe")
    assert r.code == 0, r.err
    data = r.json()
    validate("wtctl/cli/validate.json", data)
    assert data["probe"]["clones"] == [{"repo": LOCAL, "status": "skipped"}]
    assert data["probe"]["remotes"] == []
    assert data["warnings"] == []


def test_refused_repo_does_not_break_other_repos(
    capsys: pytest.CaptureFixture[str], world: CW
) -> None:
    repos = {
        REPO: world.repo_cfg,
        LOCAL: {"remote": None, "local_mode": True, "base": "main", "clone": str(world.clone)},
    }
    world.config = lambda: _write(world, repos)  # type: ignore[method-assign]
    assert world.create(capsys, "--name", "n").code == 0
    assert world.cli(capsys, "list").code == 0
    assert world.cli(capsys, "reconcile", human=True).code == 0
