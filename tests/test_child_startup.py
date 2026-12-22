"""The walk child starts fast: importing it pulls no package-metadata machinery (issue #161)."""

from __future__ import annotations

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
    assert isinstance(wtctl.__version__, str) and wtctl.__version__
    assert wtctl.__version__ == wtctl.__version__
