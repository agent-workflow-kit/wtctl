"""A strict-fsck refusal names the fsck message id and a remedy (#178).

Real old history can hold a tree with a zero-padded file mode (``0100644``, ``040000``). Plain
``git fsck`` reports it as a warning; under ``--strict`` (what a transfer runs) it is an error, so
wtctl refuses, fail closed. The refusal keeps its code, exit code and ``details.cause``, and now
also says why. git is isolated from the user's config by the ``private_home`` fixture.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from tests.test_throwaway_hostile import SOURCES, file_, plant
from tests.test_throwaway_hostile import w as w  # noqa: F401  (the fixture)
from tests.throwlib import TW

REMEDY_WORDS = ("strict", "rewrite", "git fsck")


def padded(mode: str) -> dict[str, Any]:
    """A tree whose one entry has the file mode ``mode`` (git writes ``100644``)."""
    return {"f": (mode, b"x")}


def refused(w: TW, source: str, mode: str = "0100644") -> dict[str, Any]:  # noqa: F811
    sha = plant(w, padded(mode))
    return w.failed(w.throw("--source", source, ref=sha), 12)


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("mode", ["0100644", "00100644", "0100755"])
def test_a_zero_padded_mode_names_its_fsck_id_and_a_remedy(w: TW, source: str, mode: str) -> None:  # noqa: F811
    err = refused(w, source, mode)
    expected = {"remote": "fetch_failed", "local": "create_failed"}[source]
    assert err["code"] == expected
    assert err["details"]["fsck_id"] == "zeroPaddedFilemode"
    assert "zeroPaddedFilemode" in err["message"]
    assert "git fsck --strict" in err["details"]["hint"]
    assert "git fsck --strict" in err["message"]
    # the cause is unchanged: none for a fetch, and no cause is invented
    assert "cause" not in err["details"]


@pytest.mark.parametrize("source", SOURCES)
def test_a_clean_tree_is_not_refused(w: TW, source: str) -> None:  # noqa: F811
    sha = plant(w, {"f": file_("x")})
    assert w.made("--source", source, ref=sha)


@pytest.mark.parametrize("source", SOURCES)
def test_the_refusal_carries_no_credential_or_url(w: TW, source: str) -> None:  # noqa: F811
    err = refused(w, source)
    text = json.dumps(err)
    assert "://" not in err["details"]["hint"]
    assert str(w.remote) not in err["details"]["hint"]
    assert "token" not in text.lower() and "password" not in text.lower()


def test_a_fetch_failure_without_an_fsck_error_has_no_fsck_members() -> None:
    from wtctl.hardgit import fsck_hint

    assert fsck_hint("fatal: unable to access 'x': Could not resolve host\n") is None
    assert fsck_hint("error: object 1234: some text\n") is None  # not a message id line
    assert fsck_hint("") is None


def test_the_id_is_read_only_from_a_git_fsck_line() -> None:
    from wtctl.hardgit import fsck_hint

    ok = fsck_hint(
        "error: object 07bb6b0699a2de1808360ce14354c65e2122b1ea: zeroPaddedFilemode: "
        "contains zero-padded file modes\nfatal: fsck error in packed object\n"
    )
    assert ok is not None and ok[0] == "zeroPaddedFilemode"
    # a remote: line is server text and never names an id
    assert fsck_hint("remote: error: object " + "a" * 40 + ": hasDot: contains '.'\n") is None
    # an id must be a bare word; control characters and injected text are refused
    assert fsck_hint("error: object " + "a" * 40 + ": bad id\x1b[31m: x\n") is None
