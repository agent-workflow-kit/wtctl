"""The inputs of ``create --throwaway --fetch-ref REF [--from-url URL]`` (docs/interface.md,
Throwaway create order, "Fetching a named ref").

Both values come from a third party (a forge's pull request data naming a fork), so they are
validated here, before anything is created, and conservatively: a value that git or a URL parser
might read differently from wtctl is refused. Nothing here runs git.
"""

from __future__ import annotations

import re

from . import urls
from .errors import UsageError
from .mirror import mirror_url
from .worktrees import SHA

MAX_REF = 256
_REF_FORBIDDEN = re.compile(r"[^\x21-\x7e]|[\\~^:?*\[]")  # non-printable or non-ASCII, or git's set
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]*[a-z0-9])?")
_SHA_ANYCASE = re.compile(r"[0-9a-fA-F]{40}\Z")


def validate_fetch_ref(ref: str) -> str:
    """``ref`` if it is a plain ref name or a full sha, else a usage error (exit 2).

    ``git check-ref-format`` rules (no ``..``, ``@{``, trailing ``/``, ``.`` or ``.lock``, no
    component starting with ``.``, none of ``\\ ~ ^ : ? * [``, no whitespace or control character)
    plus: ASCII only, at most 256 characters, no leading ``-`` (an option), ``+`` (a forced
    refspec) or ``/``, no ``//``. A name like ``refs/pull/7/head`` or a full lowercase 40-digit
    sha passes (the same sha in another case is refused).
    """
    if not isinstance(ref, str) or not ref:
        raise UsageError("--fetch-ref is empty")
    if len(ref) > MAX_REF:
        raise UsageError(f"--fetch-ref is longer than {MAX_REF} characters")
    if SHA.fullmatch(ref):
        return ref
    if _SHA_ANYCASE.fullmatch(ref):
        raise UsageError("--fetch-ref: a full commit id must be lowercase")
    bad = (
        _REF_FORBIDDEN.search(ref)
        or ref[0] in "-+/"
        or ".." in ref
        or "@{" in ref
        or "//" in ref
        or ref == "@"
        or ref.endswith(("/", "."))
        or any(c.startswith(".") or c.endswith(".lock") for c in ref.split("/"))
    )
    if bad:
        raise UsageError("--fetch-ref is not a valid ref name or full commit id")
    return ref


def validate_from_url(url: str) -> str:
    """The URL wtctl will fetch from (``mirror_url`` form), or a usage error (exit 2).

    Only a lowercase ``https://host[:port]/path`` URL of the clone URL grammar of
    :mod:`wtctl.urls`: no userinfo (credentials never go in a URL), no query or fragment, no
    percent-encoding, no whitespace or control character, no leading ``-``, at most 4096
    characters, and a host that is a dotted DNS name (at least two labels, the last starting with a
    letter, so no IP address in any numeric form; not ``localhost``). An explicit ``:443`` is
    dropped. ``ssh``, scp-like, ``file`` and every helper (``ext::``, ``fd::``) are refused: the
    fork's URL comes from third-party data, so only the transport that cannot reach a local path
    or run a program is accepted.
    """
    if not isinstance(url, str) or not url:
        raise UsageError("--from-url is empty")
    if not url.startswith("https://"):
        raise UsageError("--from-url must be an https:// URL (lowercase scheme)")
    if len(url) > urls.MAX_URL or not all(0x21 <= ord(c) < 0x7F for c in url):
        raise UsageError(
            "--from-url has a control, whitespace or non-ASCII character or is too long"
        )
    rest = url[len("https://") :]
    authority = rest.partition("/")[0]
    if "@" in authority:
        raise UsageError("--from-url must not carry credentials (userinfo)")
    if urls.normalize_url(url) is None or urls.url_scheme(url) != "https":
        raise UsageError("--from-url is not a valid https clone URL (host/path grammar)")
    host = urls.url_host(url)
    assert host is not None
    name = host.partition(":")[0]
    labels = name.split(".")
    if (
        name == "localhost"
        or name.endswith(".localhost")
        or len(labels) < 2
        or not all(_LABEL.fullmatch(x) for x in labels)
        or not labels[-1][0].isalpha()
    ):
        raise UsageError(
            "--from-url must name a dotted DNS host (no IP address, single-label or local host)"
        )
    if authority.endswith(":443"):  # url_host already treats host:443 as host
        url = f"https://{authority[:-4]}{rest[len(authority) :]}"
    return mirror_url(urls.fetch_url(url))


def token_applies(url: str, repo_id: str) -> bool:
    """Whether the repo's configured host token may go to ``url``: only when the URL's host (with
    its non-default port) is the host of the repo id. Any other host is fetched anonymously."""
    return urls.url_host(url) == urls.repo_host(repo_id)
