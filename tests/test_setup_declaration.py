"""The setup declaration: strict parsing, the schema's rules and the config keys (issue #127)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from tests.schemacheck import _registry
from wtctl.config import load_config
from wtctl.errors import WtctlError
from wtctl.setupdecl import check_lease_wait, script_path
from wtctl.setupload import SetupError, parse_declaration

GOOD = """\
version: 1
variables:
  - name: PORT
    file: .env.local
    integer: {min: 3100, max: 3999, skip_used_ports: true}
  - name: DB_NAME
    file: .env.local
    identifier: {min_length: 12}
scripts:
  post-create:
    run: [./scripts/db-setup.sh]
    timeout: 900
  pre-remove:
    run: [./scripts/db-teardown.sh]
"""

REPO = "example.test/org/repo"


def parse(text: str | bytes) -> object:
    data = text.encode() if isinstance(text, str) else text
    return parse_declaration(".worktree", data)


def rejected(text: str | bytes) -> str:
    with pytest.raises(SetupError) as exc:
        parse(text)
    return exc.value.message


def doc(**over: Any) -> str:
    base: dict[str, Any] = {
        "version": 1,
        "variables": [{"name": "PORT", "file": ".env", "integer": {"min": 1, "max": 5}}],
    }
    base.update(over)
    return json.dumps({k: v for k, v in base.items() if v is not None})  # JSON is YAML


def test_the_documented_example_is_accepted() -> None:
    decl = parse(GOOD)
    assert decl.env_files() == [".env.local"]  # type: ignore[attr-defined]
    assert set(decl.scripts_by_event()) == {"post-create", "pre-remove"}  # type: ignore[attr-defined]
    assert decl.scripts_by_event()["post-create"].timeout == 900  # type: ignore[attr-defined]
    assert decl.scripts_by_event()["pre-remove"].timeout == 600  # type: ignore[attr-defined]


# -- YAML hazards ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "version: 1\nvariables: &a\n  - name: A\n    file: .env\n    integer: {min: 1, max: 2}\n",
        "version: &v 1\nscripts: {post-create: {run: [x]}}\nx: *v\n",
        "version: 1\nversion: 1\nscripts: {post-create: {run: [x]}}\n",
        "version: 1\n1: 2\nscripts: {post-create: {run: [x]}}\n",
        "<<: {version: 1}\nscripts: {post-create: {run: [x]}}\n",
        "version: 1\nscripts: {post-create: {run: [x]}}\n---\nversion: 1\n",
        "version: !!python/object/apply:os.system [id]\n",
        "version: !!float 1\nscripts: {post-create: {run: [x]}}\n",
        "- version: 1\n",
        "",
        "null",
        "version: 1\nscripts: {post-create: {run: !!binary eA==}}\n",
        "version: 1\nscripts: {post-create: {run: [x], timeout: 0x10}}\n",
        "version: 1\nscripts: {post-create: {run: [x], timeout: 1_0}}\n",
    ],
    ids=lambda t: repr(t[:30]),
)
def test_yaml_hazards_are_refused(text: str) -> None:
    rejected(text)


def test_deeply_nested_and_huge_documents_are_refused() -> None:
    rejected("version: 1\nx: " + "[" * 200 + "]" * 200 + "\n")
    rejected("version: 1\nscripts: {post-create: {run: [" + ", ".join(["x"] * 20000) + "]}}\n")
    # the byte cap, with a document that would otherwise be fine
    rejected(doc(scripts={"post-create": {"run": ["x" * (256 * 1024)]}}))


def test_not_utf8_and_nul_are_refused() -> None:
    rejected(b"version: 1\nvariables: \xff\xfe\n")
    rejected('version: 1\nscripts: {post-create: {run: ["a\\u0000b"]}}\n')
    rejected(b"version: 1\x00\n")


def test_error_messages_never_quote_values() -> None:
    secret = "hunter2hunter2"
    msg = rejected(
        f"version: 1\nvariables: [{{name: {secret}-{secret}, file: x}}]\nbad: {secret}\n"
    )
    assert secret not in msg


# -- shape ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        doc(version=2),
        doc(version="1"),
        doc(version=True),
        doc(version=1.0),
        doc(unknown=1),
        doc(variables=[]),  # neither variables nor scripts
        doc(variables=None),
        doc(variables=[{"name": "A", "file": ".env"}]),  # no generator
        doc(
            variables=[
                {
                    "name": "A",
                    "file": ".env",
                    "integer": {"min": 1, "max": 2},
                    "identifier": {},
                }
            ]
        ),
        doc(variables=[{"name": "A", "file": ".env", "integer": {"min": 1, "max": 2}, "x": 1}]),
        doc(variables=[{"name": "A", "file": ".env", "integer": {"min": 1}}]),
        doc(variables=[{"name": "A", "file": ".env", "integer": {"min": True, "max": 2}}]),
        doc(variables=[{"name": "A", "file": ".env", "integer": {"min": 1.0, "max": 2}}]),
        doc(variables=[{"name": "A", "file": ".env", "integer": {"min": 5, "max": 4}}]),
        doc(variables=[{"name": "A", "file": ".env", "integer": {"min": -1, "max": 4}}]),
        doc(variables=[{"name": "A", "file": ".env", "integer": {"min": 0, "max": 2**31}}]),
        doc(
            variables=[
                {
                    "name": "A",
                    "file": ".env",
                    "integer": {"min": 80, "max": 90, "skip_used_ports": True},
                }
            ]
        ),
        doc(
            variables=[
                {
                    "name": "A",
                    "file": ".env",
                    "integer": {"min": 2000, "max": 70000, "skip_used_ports": True},
                }
            ]
        ),
        doc(variables=[{"name": "A", "file": ".env", "identifier": {"min_length": 7}}]),
        doc(variables=[{"name": "A", "file": ".env", "identifier": {"max_length": 64}}]),
        doc(
            variables=[
                {"name": "A", "file": ".env", "identifier": {"min_length": 20, "max_length": 10}}
            ]
        ),
        # max_length below the default min_length of 12
        doc(variables=[{"name": "A", "file": ".env", "identifier": {"max_length": 10}}]),
        doc(variables=[{"name": f"V{i}", "file": ".env", "identifier": {}} for i in range(65)]),
        doc(
            variables=[
                {"name": "A", "file": ".env", "identifier": {}},
                {"name": "A", "file": ".env2", "identifier": {}},
            ]
        ),
        doc(scripts={}),
        doc(scripts={"post-create": {"run": []}}),
        doc(scripts={"post-create": {"run": ""}}),
        doc(scripts={"post-create": {"run": "echo hi"}}),  # a string is never a command
        doc(scripts={"post-create": {"run": [""]}}),
        doc(scripts={"post-create": {"run": ["x", 1]}}),
        doc(scripts={"post-create": {"run": ["x"], "timeout": 0}}),
        doc(scripts={"post-create": {"run": ["x"], "timeout": 86401}}),
        doc(scripts={"pre-create": {"run": ["x"], "timeout": 121}}),
        doc(scripts={"pre-create": {"run": ["x"], "timeout": True}}),
        doc(scripts={"on-create": {"run": ["x"]}}),
        doc(scripts={"post-create": {"run": ["x"], "env": {}}}),
    ],
    ids=lambda t: t[:60],
)
def test_invalid_shapes_are_refused(text: str) -> None:
    rejected(text)
    # the schema agrees on everything but the rules it states only in prose
    assert not _schema_valid(json.loads(text)) or json.loads(text) in PROSE_ONLY


def _schema_valid(instance: Any) -> bool:
    registry = _registry()
    schema = registry.get_or_retrieve("wtctl/setup.json").value.contents
    return Draft202012Validator(schema, registry=registry).is_valid(instance)


# documents the JSON schema accepts but the prose rules refuse (the schema's own description)
PROSE_ONLY: list[Any] = [
    # JSON Schema reads 1.0 as the integer 1; a YAML 1.0 is a float and refused here
    json.loads(doc(version=1.0)),
    json.loads(doc(variables=[{"name": "A", "file": ".env", "integer": {"min": 1.0, "max": 2}}])),
    json.loads(doc(variables=[{"name": "A", "file": ".env", "integer": {"min": 5, "max": 4}}])),
    json.loads(
        doc(
            variables=[
                {"name": "A", "file": ".env", "identifier": {"min_length": 20, "max_length": 10}}
            ]
        )
    ),
    json.loads(doc(variables=[{"name": "A", "file": ".env", "identifier": {"max_length": 10}}])),
    json.loads(
        doc(
            variables=[
                {"name": "A", "file": ".env", "identifier": {}},
                {"name": "A", "file": ".env2", "identifier": {}},
            ]
        )
    ),
    json.loads(doc(scripts={"post-create": {"run": [""]}})),
]


@pytest.mark.parametrize(
    "name",
    ["PATH", "HOME", "WTCTL_X", "GIT_DIR", "LD_PRELOAD", "1A", "A-B", "A B", "", "É", "A" * 65],
)
def test_variable_names(name: str) -> None:
    rejected(doc(variables=[{"name": name, "file": ".env", "identifier": {}}]))


@pytest.mark.parametrize("name", ["PORT", "_X", "path", "HOMEDIR", "GITX", "LD", "A" * 64])
def test_ordinary_variable_names_are_accepted(name: str) -> None:
    parse(doc(variables=[{"name": name, "file": ".env", "identifier": {}}]))


@pytest.mark.parametrize(
    "file",
    [
        "/abs/.env",
        "../.env",
        "a/../.env",
        "./.env",
        "a/./.env",
        ".",
        "..",
        "a//b",
        "a/",
        "",
        ".git/config",
        "a/.GIT/x",
        ".Claude/settings",
        "a/.claude",
        ".mcp.json",
        "sub/.MCP.JSON",
        "back\\slash",
        "new\nline",
        "tab\tx",
        "nul\x00x",
        "x" * 1025,
        ".git.",  # a trailing dot is the same name on some file systems
        ".git ",
        ".g\u200bit/x",  # a zero-width character inside
        ".\u202egit/x",  # a bidi override
        "a\u2028b",
        "\ud800x",
    ],
    ids=repr,
)
def test_env_file_paths_that_escape_or_alias_are_refused(file: str) -> None:
    rejected(
        json.dumps({"version": 1, "variables": [{"name": "A", "file": file, "identifier": {}}]})
    )


@pytest.mark.parametrize(
    "file",
    [".env", "a/b/.env.local", "config/.env", "é/ünïcode.env", ".gitignore2", ".claudex", "a.git"],
)
def test_ordinary_env_file_paths_are_accepted(file: str) -> None:
    parse(json.dumps({"version": 1, "variables": [{"name": "A", "file": file, "identifier": {}}]}))


@pytest.mark.parametrize("run0", ["../x", "a/../x", "./../x", "a//x", "./", "x/"])
def test_relative_script_paths_with_a_slash_may_not_escape(run0: str) -> None:
    rejected(doc(scripts={"post-create": {"run": [run0]}}))


def test_script_path() -> None:
    assert script_path("./scripts/x.sh") == "scripts/x.sh"
    assert script_path("scripts/x.sh") == "scripts/x.sh"
    assert script_path("make") is None
    assert script_path("/usr/bin/make") is None
    assert script_path("a/../b") == ""
    assert script_path("../../../bin/sh") == ""


def test_pre_create_timeout_is_at_most_half_of_lease_wait() -> None:
    decl = parse(doc(scripts={"pre-create": {"run": ["x"], "timeout": 100}}))
    check_lease_wait(decl, 200)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="half of lease_wait"):
        check_lease_wait(decl, 199)  # type: ignore[arg-type]


def test_schema_and_models_agree_on_a_corpus_of_valid_documents() -> None:
    docs = [
        json.loads(GOOD.replace("\n", "\n") and json.dumps(__import__("yaml").safe_load(GOOD))),
        {"version": 1, "scripts": {"pre-create": {"run": ["x"], "timeout": 120}}},
        {"version": 1, "scripts": {"post-remove": {"run": ["x"], "timeout": 86400}}},
        {
            "version": 1,
            "variables": [
                {
                    "name": "P",
                    "file": "a/b",
                    "integer": {"min": 1024, "max": 65535, "skip_used_ports": True},
                }
            ],
        },
        {"version": 1, "variables": [{"name": "I", "file": "x", "identifier": {"max_length": 63}}]},
    ]
    for d in docs:
        assert _schema_valid(d), d
        parse(json.dumps(d))


# -- config: opt-in and the user's declaration ------------------------------------------------


def write_config(tmp_path: Path, repo: dict[str, Any], **top: Any) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(json.dumps({"root": str(tmp_path / "wt"), **top, "repos": {REPO: repo}}))
    return str(path)


def test_a_repo_without_setup_is_not_opted_in(tmp_path: Path) -> None:
    s = load_config(write_config(tmp_path, {})).repo(REPO)
    assert (s.setup_enabled, s.setup_declaration, s.setup_opted_in) == (False, None, False)
    other = load_config(write_config(tmp_path, {"setup": {"enabled": False}})).repo(REPO)
    assert other.setup_opted_in is False


def test_enabled_and_a_user_declaration_opt_in(tmp_path: Path) -> None:
    assert (
        load_config(write_config(tmp_path, {"setup": {"enabled": True}})).repo(REPO).setup_opted_in
    )
    decl = {"version": 1, "scripts": {"post-create": {"run": ["x"]}}}
    s = load_config(write_config(tmp_path, {"setup": {"declaration": decl}})).repo(REPO)
    assert s.setup_opted_in and s.setup_enabled is False
    assert s.setup_declaration is not None


@pytest.mark.parametrize(
    "setup",
    [
        {"enabled": "yes"},
        {"enabled": 1},
        {"extra": 1},
        {"declaration": {"version": 1}},
        {"declaration": {"version": 2, "scripts": {"post-create": {"run": ["x"]}}}},
        {"declaration": "version: 1"},
        {"declaration": {"version": 1, "scripts": {"post-create": {"run": ["../x/y"]}}}},
        {
            "declaration": {
                "version": 1,
                "variables": [
                    {"name": "A", "file": ".env", "integer": {"min": 9, "max": 1}},
                ],
            }
        },
        {
            "declaration": {
                "version": 1,
                "variables": [{"name": "TOKEN_VAR", "file": ".env", "identifier": {}}],
            }
        },
    ],
    ids=lambda s: json.dumps(s)[:60],
)
def test_an_invalid_user_declaration_is_config_invalid(
    tmp_path: Path, setup: dict[str, Any]
) -> None:
    cfg = write_config(
        tmp_path,
        {"setup": setup},
        hosts={"example.test": {"token_env": "TOKEN_VAR"}},
    )
    with pytest.raises(WtctlError) as exc:
        load_config(cfg)
    assert exc.value.code == "config_invalid"
    assert "setup" in exc.value.message or "declaration" in exc.value.message


def test_user_declaration_is_not_merged_across_files(tmp_path: Path) -> None:
    main = tmp_path / "config.yaml"
    main.write_text(
        json.dumps(
            {
                "root": str(tmp_path / "wt"),
                "repos": {
                    REPO: {
                        "setup": {
                            "declaration": {
                                "version": 1,
                                "scripts": {
                                    "post-create": {"run": ["a"]},
                                    "pre-remove": {"run": ["b"]},
                                },
                            }
                        }
                    }
                },
            }
        )
    )
    (tmp_path / "config.d").mkdir()
    (tmp_path / "config.d" / "10.yaml").write_text(
        json.dumps(
            {
                "repos": {
                    REPO: {
                        "setup": {
                            "declaration": {
                                "version": 1,
                                "scripts": {"post-remove": {"run": ["c"]}},
                            }
                        }
                    }
                }
            }
        )
    )
    decl = load_config(str(main)).repo(REPO).setup_declaration
    assert decl is not None
    assert set(decl.scripts_by_event()) == {"post-remove"}  # replaced whole, not merged


def test_a_user_declaration_fails_config_load_for_every_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.helpers import run_cli

    cfg = write_config(tmp_path, {"setup": {"declaration": {"version": 1, "bogus": True}}})
    r = run_cli(capsys, "--json", "--config", cfg, "validate")
    assert r.code == 2
    assert "config_invalid" in r.out + r.err
