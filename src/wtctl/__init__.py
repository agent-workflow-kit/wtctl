"""wtctl."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    __version__: str


def __getattr__(name: str) -> Any:
    # The version is read from the package metadata on first use only: importing
    # ``importlib.metadata`` costs about 35 ms, and every child process of ``remove`` imports
    # this package (issue #161).
    if name == "__version__":
        from importlib.metadata import PackageNotFoundError, version

        try:
            value = version("wtctl")
        except PackageNotFoundError:
            value = "0.0.0+unknown"
        globals()["__version__"] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
