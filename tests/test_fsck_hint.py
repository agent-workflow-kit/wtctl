"""A strict-fsck refusal names the fsck message id and a remedy (#178).

Real old history can hold a tree with a zero-padded file mode (``0100644``, ``040000``). Plain
``git fsck`` reports it as a warning; under ``--strict`` (what a transfer runs) it is an error, so
wtctl refuses, fail closed. The refusal keeps its code, exit code and ``details.cause``, and now
also says why. git is isolated from the user's config by the ``private_home`` fixture.
"""

from __future__ import annotations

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


ID_LINE = "error: object " + "a" * 40 + ": zeroPaddedFilemode: contains zero-padded file modes\n"


def _failed(stderr: str, rc: int = 128, **kw: Any) -> Any:
    from wtctl.gateway import GitResult

    return GitResult(rc, b"", stderr.encode(), **kw)


def _error_from(r: Any, code: str = "fetch_failed") -> Any:
    from wtctl.hardgit import classify_fetch, outcome_error

    return outcome_error(
        classify_fetch(r),
        r,
        failure_code=code,
        operation="mirror refresh",
        limit=("network_timeout", 120),
    )


def _error(stderr: str, code: str = "fetch_failed", rc: int = 128, **kw: Any) -> Any:
    return _error_from(_failed(stderr, rc, **kw), code)


def test_the_refusal_carries_no_credential_or_url() -> None:
    """Scrub the stderr as ``run_network_git`` does (``NetworkAuth.scrub``) before classifying."""
    from wtctl.credentials import NetworkAuth, Secret

    token = "s3cr3t-tok-0123"
    raw_url = f"https://user:{token}@host/x.git/"
    raw = _failed(ID_LINE + f"fatal: unable to access '{raw_url}': failed\n")
    assert token.encode() in raw.stderr  # the premise: the unscrubbed text does carry it
    auth = NetworkAuth("https", hostport="host", _token=Secret(token))
    err = _error_from(auth.scrub(raw))
    assert err is not None
    assert err.fields["details"]["fsck_id"] == "zeroPaddedFilemode"
    # the message and the details are both checked (``fields`` holds only the details)
    for text in (err.message, repr(err.fields["details"])):
        assert token not in text and "user:tok" not in text and raw_url not in text
    assert "://" not in err.fields["details"]["hint"]


@pytest.mark.parametrize("code", ["fetch_failed", "clone_failed"])
def test_a_clone_refusal_carries_the_id_too(code: str) -> None:
    err = _error(ID_LINE + "fatal: fsck error in packed object\n", code=code)
    assert err.code == code
    assert err.fields["details"]["fsck_id"] == "zeroPaddedFilemode"
    assert "git fsck --strict" in err.fields["details"]["hint"]


def test_a_timeout_wins_over_an_fsck_line() -> None:
    err = _error(ID_LINE, timed_out=True)
    assert err.fields["details"] == {
        "cause": "timeout",
        "operation": "mirror refresh",
        "limit_setting": "network_timeout",
        "limit_seconds": 120,
    }
    assert "fsck" not in err.message


def test_a_network_failure_has_no_fsck_members() -> None:
    err = _error("fatal: unable to access 'https://h/x': Could not resolve host: h\n")
    assert err.fields["details"] == {"cause": "network_unreachable"}


@pytest.mark.parametrize(
    "injected, code",
    [
        ("fatal: Authentication failed for 'x'\n", "fetch_failed"),
        ("fatal: unable to access 'x': Could not resolve host: h\n", "fetch_failed"),
    ],
)
def test_an_injected_line_cannot_hide_a_real_fsck_refusal(injected: str, code: str) -> None:
    err = _error(ID_LINE + injected)
    assert err.code == code
    assert err.fields["details"]["fsck_id"] == "zeroPaddedFilemode"
    assert "cause" not in err.fields["details"]


def test_a_checked_failure_without_an_id_line_has_no_fsck_id() -> None:
    from wtctl.errors import WtctlError
    from wtctl.packs import _checked

    with pytest.raises(WtctlError) as ei:
        _checked(_failed("fatal: bad pack header\n", 128), "git index-pack")
    assert "fsck_id" not in (ei.value.fields.get("details") or {})
    with pytest.raises(WtctlError) as ei:
        _checked(_failed(ID_LINE, 128), "git index-pack")
    assert ei.value.fields["details"]["fsck_id"] == "zeroPaddedFilemode"


def test_a_cr_overwritten_progress_line_still_names_the_id() -> None:
    from wtctl.hardgit import fsck_hint

    ok = fsck_hint("Receiving objects:  33%\rerror: object " + "a" * 40 + ": hasDot: x\n")
    assert ok is not None and ok[0] == "hasDot"
    # server text stays excluded even with a CR inside it
    assert fsck_hint("remote: x\rerror: object " + "a" * 40 + ": hasDot: x\n") is None


def test_the_sha_is_40_or_64_hex_digits() -> None:
    from wtctl.hardgit import fsck_hint

    for n, expect in ((40, True), (64, True), (41, False), (63, False), (65, False)):
        got = fsck_hint("error: object " + "a" * n + ": hasDot: x\n")
        assert (got is not None) is expect, n


@pytest.mark.parametrize("msg_id", ["gitmodulesUrl", "duplicateEntries"])
def test_an_error_severity_id_gets_the_hint(msg_id: str) -> None:
    from wtctl.hardgit import fsck_hint

    got = fsck_hint("error: object " + "b" * 40 + f": {msg_id}: text\n")
    assert got is not None and got[0] == msg_id
