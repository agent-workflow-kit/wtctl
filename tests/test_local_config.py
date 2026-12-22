"""Local mode config in the commands (issues #117, #118, #119).

``validate`` checks the config (create in local mode: ``test_local_create``; a repo with no
remote: ``test_no_remote``; removal: ``test_local_removal``).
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


def test_local_mode_refuses_a_pushed_but_unmerged_worktree(
    capsys: pytest.CaptureFixture[str], world: CW
) -> None:
    world.repo_cfg["local_mode"] = True
    made = world.create(capsys, "--name", "n")
    assert made.code == 0, made.err
    tree = Path(made.json()["record"]["path"])
    pushed = world.commit("work", tree)
    world.g(["push", "-q", "origin", "HEAD"], tree)
    assert world.g(["rev-list", "--count", f"main..{pushed}"]) != "0"  # not in the local base
    refused = world.cli(capsys, "remove", made.json()["record"]["id"], "--yes")
    assert refused.code == 20, (refused.out, refused.err)
    assert refused.json()["error"]["reason"] == "unpushed"
    assert tree.is_dir()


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
    for warning in r.json()["warnings"]:
        assert "cannot be removed without --force" in warning["message"]
        assert "yet" not in warning["message"]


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
