"""Name, branch and path derivation (docs/interface.md, Identifiers > Names, Create order 7)."""

from __future__ import annotations

import re

import pytest

from wtctl import naming

NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


@pytest.mark.parametrize(
    ("branch", "want"),
    [
        ("feature/login", "feature-login"),
        ("a//b", "a-b"),
        ("---x", "x"),
        (".hidden/x", "hidden-x"),
        ("-.-.x", "x"),
        ("fix_it.v2", "fix_it.v2"),
        ("naïve/résumé", "na-ve-r-sum-"),
        ("a%b", "a-b"),
        ("x" * 100, "x" * 64),
        ("///", ""),
        ("", ""),
    ],
)
def test_name_from_branch(branch: str, want: str) -> None:
    assert naming.name_from_branch(branch) == want


@pytest.mark.parametrize(
    "hostile",
    [
        "../../etc/passwd",
        "a/../b",
        "x\ny",
        "x\x00y",
        "‮evil",
        "é",
        "..",
        "a\\b",
        "${HOME}",
        "{name}",
        "💥/x",
        "\ud800x",
    ],
)
def test_derived_names_always_match_the_grammar(hostile: str) -> None:
    got = naming.name_from_branch(hostile)
    assert got == "" or NAME.fullmatch(got)


def test_derived_name_never_contains_a_separator_or_traversal() -> None:
    for hostile in ["../../x", "a/../b", "..", "...x", "a..b"]:
        got = naming.name_from_branch(hostile)
        assert "/" not in got
        assert got not in (".", "..")
        assert not got.startswith(".")


def test_name_from_id_is_the_eight_characters() -> None:
    assert naming.name_from_id("wt-abcdefg2") == "abcdefg2"


def test_suffix_fits_64_characters_by_cutting_the_base() -> None:
    base = "a" * 64
    got = naming.suffixed(base, 12)
    assert got.endswith("-12") and len(got) == 64 and NAME.fullmatch(got)
    assert naming.suffixed("abc", 2) == "abc-2"


def test_candidates_start_with_the_base_then_suffixes() -> None:
    it = naming.candidates("abc")
    assert [next(it) for _ in range(3)] == ["abc", "abc-2", "abc-3"]


def test_candidates_are_bounded() -> None:
    assert len(list(naming.candidates("abc"))) == naming.MAX_SUFFIX


def test_render_branch_prefix_and_template() -> None:
    got = naming.render_branch(
        "user/", "wt/{name}-{date}-{id}", name="n1", record_id="wt-abcdefg2", date="20260102"
    )
    assert got == "user/wt/n1-20260102-wt-abcdefg2"


def test_render_branch_keeps_unknown_braces_literally() -> None:
    got = naming.render_branch(
        "", "{evil.__class__}/{name}", name="n", record_id="wt-aaaaaaaa", date="d"
    )
    assert got == "{evil.__class__}/n"


def test_render_branch_substitutes_only_once() -> None:
    # a name cannot smuggle a placeholder (the grammar has no braces), but the renderer must not
    # re-expand its own output either
    got = naming.render_branch("", "{name}", name="a", record_id="wt-aaaaaaaa", date="d")
    assert got == "a"


def test_render_path_default_template() -> None:
    got = naming.render_path(
        "{root}/{host}/{path}/{name}",
        root="/r",
        host="example.test:8443",
        path="org/repo",
        name="n",
        record_id="wt-aaaaaaaa",
    )
    assert got == "/r/example.test_8443/org/repo/n"


def test_render_path_with_id() -> None:
    got = naming.render_path(
        "{root}/{id}", root="/r", host="h", path="p", name="n", record_id="wt-aaaaaaaa"
    )
    assert got == "/r/wt-aaaaaaaa"


@pytest.mark.parametrize("template", ["{root}/../x", "{root}/a/../../x", "{root}//{name}/.."])
def test_render_path_refuses_a_result_outside_the_root(template: str) -> None:
    with pytest.raises(ValueError):
        naming.render_path(
            template, root="/r", host="h", path="p", name="n", record_id="wt-aaaaaaaa"
        )


def test_render_path_refuses_a_result_that_is_the_root() -> None:
    with pytest.raises(ValueError):
        naming.render_path(
            "{root}/", root="/r", host="h", path="p", name="n", record_id="wt-aaaaaaaa"
        )


def test_render_path_refuses_a_newline() -> None:
    with pytest.raises(ValueError):
        naming.render_path(
            "{root}/a\nb", root="/r", host="h", path="p", name="n", record_id="wt-aaaaaaaa"
        )


# -- the last component must become an admin entry name wtctl accepts (#195) ---------------------


def _render(template: str) -> str:
    return naming.render_path(
        template, root="/r", host="h", path="p", name="n", record_id="wt-aaaaaaaa"
    )


@pytest.mark.parametrize(
    ("template", "want"),
    [
        ("{root}/{name}", "/r/n"),
        ("{root}/x {name}", "/r/x n"),  # git turns the space into `-`: accepted today
        ("{root}/a:b~c^d?e*f[g\\h{name}", "/r/a:b~c^d?e*f[g\\hn"),  # every one git replaces
        ("{root}/a\tb{name}", "/r/a\tbn"),  # a control character git replaces
        ("{root}/{name}\x1b[0m\x07", "/r/n\x1b[0m\x07"),  # ESC, `[` and BEL are all replaced
        ("{root}/x/{name}.lock", "/r/x/n.lock"),
        ("{root}/{name}..x", "/r/n..x"),
        ("{root}/{name}.", "/r/n."),
        ("{root}/{name}/", "/r/n"),
        ("{root}/{name}.-_", "/r/n.-_"),
        ("{root}/" + "a" * 200 + "{name}", "/r/" + "a" * 200 + "n"),
    ],
)
def test_render_path_keeps_a_last_component_git_names_acceptably(template: str, want: str) -> None:
    assert _render(template) == want


@pytest.mark.parametrize(
    "template",
    [
        "{root}/ {name}",  # git turns a leading space into `-`
        "{root}/\t{name}",
        "{root}/-{name}",  # a leading dash
        "{root}/.{name}",  # a leading dot
        "{root}/{name}\u00e9\u4e2d",  # non-ASCII
        "{root}/{{name}}",  # git keeps `{`
        "{root}/{{{name}",
        "{root}/@{name}",
        "{root}/{name}@{x",
        "{root}/{name}\u2024x",  # a one-dot-leader lookalike for `.`
        "{root}/\uff41{name}",  # a fullwidth `a`
        "{root}/{name}\u00a0x",  # no-break space (git keeps it)
        "{root}/{name}'",
        "{root}/{name}\x80",
        "{root}/{name}\u202e",  # a bidi override
        "{root}/x/\u00e9",
        "{root}/{name}/ ",  # a trailing space is kept literally
        "{root}/" + "\u00e9" * 300,
        "{root}/{name}\U0001f600",
    ],
)
def test_render_path_refuses_a_last_component_that_is_not_an_admin_name(template: str) -> None:
    with pytest.raises(ValueError, match="last path component"):
        _render(template)


@pytest.mark.parametrize("template", ["{root}/{name}/..", "{root}/{name}/."])
def test_render_path_dot_components_are_still_refused(template: str) -> None:
    with pytest.raises(ValueError):
        _render(template)


@pytest.mark.parametrize("template", ["{root}/{name}\x00", "{root}/{name}\n"])
def test_render_path_nul_and_newline_keep_their_own_refusal(template: str) -> None:
    with pytest.raises(naming.PathNewlineError):
        _render(template)


def test_render_path_accepts_a_255_byte_last_component() -> None:
    last = "a" * 254 + "n"
    assert _render("{root}/" + "a" * 254 + "{name}") == "/r/" + last


def test_render_path_refuses_a_256_byte_last_component() -> None:
    with pytest.raises(ValueError, match="255 bytes"):
        _render("{root}/" + "a" * 255 + "{name}")


def test_render_path_refuses_128_two_byte_characters() -> None:
    # 256 UTF-8 bytes: refused (non-ASCII, and over the limit either way)
    with pytest.raises(ValueError, match="last path component"):
        _render("{root}/" + "\u00e9" * 128)


def test_render_path_refuses_a_lone_surrogate_without_a_codec_error() -> None:
    with pytest.raises(ValueError, match="not usable"):
        _render("{root}/\ud800")
