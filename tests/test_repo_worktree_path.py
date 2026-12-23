"""``repos.<id>.worktree_path``: a per-repo template over the global one (issue #188)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.createlib import CW, REPO
from tests.helpers import run_cli
from tests.test_config import cfg_file, invalid
from wtctl.config import load_config

LOCAL = "local/app"


@pytest.fixture
def home(private_home: Path) -> Path:
    return private_home


@pytest.fixture(autouse=True)
def clean_wtctl_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in list(os.environ):
        if name.startswith("WTCTL_"):
            monkeypatch.delenv(name)


@pytest.fixture
def w(tmp_path: Path, private_home: Path) -> CW:
    return CW(tmp_path, private_home).build()


def two_kinds(w: CW, template: str | None, local_template: str | None = None) -> str:
    """A config with a remote repo (``REPO``) and a no-remote ``local/app`` in a second clone."""
    clone2 = w.tmp / "clone2"
    w.g(["clone", "-q", "--branch", "main", str(w.remote), str(clone2)], w.tmp)
    remote_cfg = dict(w.repo_cfg)
    local_cfg = {"remote": None, "local_mode": True, "clone": str(clone2), "base": "main"}
    if template is not None:
        remote_cfg["worktree_path"] = template
    if local_template is not None:
        local_cfg["worktree_path"] = local_template
    path = w.tmp / "config2.yaml"
    path.write_text(json.dumps({**w.top, "repos": {REPO: remote_cfg, LOCAL: local_cfg}}))
    return str(path)


def create(capsys, cfg: str, repo: str, name: str):  # noqa: ANN001, ANN201
    return run_cli(
        capsys, "--config", cfg, "--json", "--actor", "auto:tester",
        "create", "--repo", repo, "--name", name,
    )  # fmt: skip


def test_two_kinds_land_one_component_below_the_root(w: CW, capsys) -> None:  # noqa: ANN001
    cfg = two_kinds(w, "{root}/{name}", "{root}/{name}")
    root = w.root.resolve() / "worktrees"
    a = create(capsys, cfg, REPO, "one")
    b = create(capsys, cfg, LOCAL, "two")
    assert a.code == 0 and b.code == 0, (a.out, b.out)
    assert a.json()["record"]["path"] == str(root / "one")
    assert b.json()["record"]["path"] == str(root / "two")


def test_the_per_repo_template_beats_the_global_one(w: CW, capsys) -> None:  # noqa: ANN001
    w.top["worktree_path"] = "{root}/g-{name}"
    cfg = two_kinds(w, "{root}/r-{name}", None)
    root = w.root.resolve() / "worktrees"
    a = create(capsys, cfg, REPO, "one")
    b = create(capsys, cfg, LOCAL, "two")
    assert a.json()["record"]["path"] == str(root / "r-one")  # per repo
    assert b.json()["record"]["path"] == str(root / "g-two")  # no per-repo key: the global template


def test_without_the_key_the_default_layout_is_unchanged(w: CW, capsys) -> None:  # noqa: ANN001
    cfg = two_kinds(w, None)
    root = w.root.resolve() / "worktrees"
    a = create(capsys, cfg, REPO, "one")
    b = create(capsys, cfg, LOCAL, "two")
    assert a.json()["record"]["path"] == str(root / "example.test" / "org" / "repo" / "one")
    assert b.json()["record"]["path"] == str(root / "local" / "app" / "two")


def test_the_record_id_keeps_equal_names_apart_at_one_component(w: CW, capsys) -> None:  # noqa: ANN001
    cfg = two_kinds(w, "{root}/{id}", "{root}/{id}")
    a = create(capsys, cfg, REPO, "same")
    b = create(capsys, cfg, LOCAL, "same")
    assert a.code == 0 and b.code == 0, (a.out, b.out)
    root = w.root.resolve() / "worktrees"
    for r in (a, b):
        assert Path(r.json()["record"]["path"]).parent == root
        assert Path(r.json()["record"]["path"]).name.startswith("wt-")
    assert a.json()["record"]["path"] != b.json()["record"]["path"]


def test_the_same_name_in_two_repos_collides_without_a_variable_that_tells_them_apart(
    w: CW,
    capsys,  # noqa: ANN001
) -> None:
    cfg = two_kinds(w, "{root}/{name}", "{root}/{name}")
    assert create(capsys, cfg, REPO, "same").code == 0
    r = create(capsys, cfg, LOCAL, "same")
    assert r.code == 20, r.out
    err = r.json()["error"]
    assert err["reason"] == "path_exists", err
    assert len(w.records()) == 1


def test_a_per_repo_template_with_the_repo_path_keeps_equal_names_apart(
    w: CW,
    capsys,  # noqa: ANN001
) -> None:
    cfg = two_kinds(w, "{root}/repo-{name}", "{root}/app-{name}")
    assert create(capsys, cfg, REPO, "same").code == 0
    assert create(capsys, cfg, LOCAL, "same").code == 0


@pytest.mark.parametrize("template", ["{root}/../x/{name}", "{root}/a/../../x/{name}"])
def test_a_per_repo_template_cannot_leave_the_root(w: CW, capsys, template: str) -> None:  # noqa: ANN001
    cfg = two_kinds(w, template)
    r = create(capsys, cfg, REPO, "one")
    assert r.code == 2
    assert w.records() == [] and not (w.tmp / "x").exists()


@pytest.mark.parametrize(
    "template", ["{root}/{host}/{path}", "/abs/{name}", "{root}{name}", "", "{root}/a\n{name}", 3]
)
def test_an_invalid_per_repo_template_exits_2_naming_the_key(home: Path, template: object) -> None:
    data = json.dumps({"repos": {"h.com/o/r": {"worktree_path": template}}})
    err = invalid(cfg_file(home, data))
    assert "repos.h.com/o/r.worktree_path" in err.message


@pytest.mark.parametrize("template", ["{root}/{name}", "{root}/{id}", "{root}/{path}-{name}"])
def test_a_valid_per_repo_template_loads(home: Path, template: str) -> None:
    c = load_config(
        cfg_file(home, json.dumps({"repos": {"h.com/o/r": {"worktree_path": template}}}))
    )
    assert c.repo("h.com/o/r").worktree_path == template


def test_the_resolution_chain(home: Path) -> None:
    c = load_config(cfg_file(home, "{}"))
    assert c.repo("h.com/o/r").worktree_path == "{root}/{host}/{path}/{name}"
    c = load_config(cfg_file(home, 'worktree_path: "{root}/g/{name}"\n'))
    assert c.repo("h.com/o/r").worktree_path == "{root}/g/{name}"
    c = load_config(
        cfg_file(
            home,
            'worktree_path: "{root}/g/{name}"\n'
            'repos:\n  h.com/o/r:\n    worktree_path: "{root}/{name}"\n',
        )
    )
    assert c.repo("h.com/o/r").worktree_path == "{root}/{name}"
    assert c.repo("h.com/o/other").worktree_path == "{root}/g/{name}"


def test_the_env_override_applies_to_repos_without_the_key(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WTCTL_WORKTREE_PATH", "{root}/env/{name}")
    c = load_config(
        cfg_file(
            home, 'repos:\n  h.com/o/r:\n    worktree_path: "{root}/{name}"\n  h.com/o/s: {}\n'
        )
    )
    assert c.repo("h.com/o/r").worktree_path == "{root}/{name}"
    assert c.repo("h.com/o/s").worktree_path == "{root}/env/{name}"


def test_a_per_repo_worktree_root_is_the_root_of_a_per_repo_template(w: CW, capsys) -> None:  # noqa: ANN001
    own = w.tmp / "own-root"
    own.mkdir()
    remote_cfg = {**w.repo_cfg, "worktree_root": str(own), "worktree_path": "{root}/sub-{name}"}
    path = w.tmp / "config3.yaml"
    path.write_text(json.dumps({**w.top, "repos": {REPO: remote_cfg}}))
    r = create(capsys, str(path), REPO, "one")
    assert r.code == 0, r.out
    assert r.json()["record"]["path"] == str(own.resolve() / "sub-one")
