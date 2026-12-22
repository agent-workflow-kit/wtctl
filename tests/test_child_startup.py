"""The walk child starts fast: importing it pulls no package-metadata machinery (issue #161)."""

from __future__ import annotations

import importlib.metadata
import subprocess
import sys

import wtctl


def test_the_child_modules_do_not_import_package_metadata() -> None:
    code = (
        "import sys, wtctl.fsafe_child\n"
        "bad = [m for m in ('importlib.metadata', 'email.message') if m in sys.modules]\n"
        "print(bad)\n"
    )
    r = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert r.stdout.strip() == "[]"


def test_the_version_is_still_available_on_demand() -> None:
    assert wtctl.__version__ == importlib.metadata.version("wtctl")
    assert "__version__" in vars(wtctl)  # cached by the first access


def test_a_missing_distribution_falls_back_to_an_unknown_version() -> None:
    code = (
        "import importlib.metadata as m\n"
        "def fail(name):\n"
        "    raise m.PackageNotFoundError(name)\n"
        "m.version = fail\n"
        "import wtctl\n"
        "print(wtctl.__version__)\n"
    )
    r = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert r.stdout.strip() == "0.0.0+unknown"
