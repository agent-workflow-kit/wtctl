"""Build a git fixture once per process and copy it per test.

A world (a bare remote, a work tree and a clone) takes a dozen git processes to build and many
tests build the identical one. ``copy_template`` builds it once (``build``, run in a private
directory) and copies the tree for each caller; absolute paths git stored in config files are
rewritten to the new location. Each pytest-xdist worker is its own process, so each builds its own
template; nothing is shared between workers or tests (the copy is a full copy, no hard links).

Only files named ``config`` are rewritten; reflogs, ``FETCH_HEAD`` and the like keep the template
path. A template must therefore not contain worktrees, ``.git`` pointer files or alternates.
"""

from __future__ import annotations

import atexit
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

_templates: dict[object, Path] = {}
_scratch: list[Path] = []


def _cleanup() -> None:
    for p in _scratch:
        shutil.rmtree(p, ignore_errors=True)


atexit.register(_cleanup)


def template(key: object, build: Callable[[Path, Path], None]) -> Path:
    """The directory ``build(root, home)`` filled, built on first use per ``key``."""
    if key not in _templates:
        root = Path(tempfile.mkdtemp(prefix="wtctl-tpl-"))
        _scratch.append(root)
        tree = root / "tree"
        tree.mkdir()
        home = root / "home"
        home.mkdir()
        build(tree, home)
        _templates[key] = tree
    return _templates[key]


def copy_template(key: object, build: Callable[[Path, Path], None], dest: Path) -> None:
    """Copy the template for ``key`` into the existing directory ``dest``.

    Text files named ``config`` under the copy get the template path replaced by ``dest``.
    """
    src = template(key, build)
    for child in src.iterdir():
        target = dest / child.name
        if child.is_dir():
            shutil.copytree(child, target, symlinks=True)
        else:
            shutil.copy2(child, target, follow_symlinks=False)
    old = str(src)
    new = str(dest)
    for cfg in dest.rglob("config"):
        if cfg.is_file() and not cfg.is_symlink():
            text = cfg.read_text()
            if old in text:
                cfg.write_text(text.replace(old, new))
