"""The setup declaration: its shape and the rules beyond the schema.

``schemas/setup.json`` is the shape (docs/interface.md, Worktree setup, Declaration). The models
here are strict (unknown keys, wrong types, booleans for integers and floats for integers are all
refused) and carry the rules the schema cannot: variable names unique and not a token variable,
``min <= max``, a relative script path without ``..``. A few rules are deliberately stricter than
the schema, each documented in docs/interface.md (Worktree setup) as a clarification of the
rules in prose: in an env file path, control, line and paragraph separator, private-use and
surrogate characters; a component starting with ``:`` (git pathspec magic); a component that is
only dots and blanks; a component that folds to ``.git``, ``.claude`` (or, as the last one,
``.mcp.json``) once invisible (format) characters, combining marks, trailing dots and blanks are
dropped and case and compatibility forms are folded; two env files equal after that folding. In
``run[0]``: an empty component or a trailing ``/``. A float is never a version or a timeout.
Refusing more is the conservative reading of a path that a script, an env writer and a removal
check all trust.

This module imports nothing from ``config`` (``config`` imports it for ``repos.<id>.setup``).
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    StringConstraints,
    model_validator,
)

MAX_DECLARATION_BYTES = 256 * 1024
MAX_VARIABLES = 64
EVENTS = ("pre-create", "post-create", "pre-remove", "post-remove")
MAX_INT = 2_147_483_647

_RESERVED_NAME = re.compile(r"(PATH|HOME)\Z|(WTCTL_|GIT_|LD_)")
# The env file path of schemas/setup.json, in Python syntax (``$`` is ``\Z``: a trailing newline
# is excluded by the character class anyway).
_FILE_PATH = re.compile(
    r"(?!/)(?!(.*/)?:)"
    r"(?!(.*/)?(\.|\.\.|\.[Gg][Ii][Tt]|\.[Cc][Ll][Aa][Uu][Dd][Ee])(/|\Z))"
    r"(?!(.*/)?\.[Mm][Cc][Pp]\.[Jj][Ss][Oo][Nn]\Z)"
    r"(?!.*//)(?!.*/\Z)[^\\\x00-\x1f]+\Z"
)
_FORBIDDEN_COMPONENTS = frozenset({".", "..", ".git", ".claude"})
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")


def _plain_int(value: Any) -> Any:
    """Only a real integer: not a bool, not a float that happens to be whole."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("must be an integer")
    return value


def _name_ok(value: str) -> str:
    if _RESERVED_NAME.match(value):
        raise ValueError(
            f"{value!r} is reserved (PATH, HOME, or a name beginning with WTCTL_, GIT_ or LD_)"
        )
    return value


def _skeleton(component: str) -> str:
    """A component with invisible characters, trailing dots and blanks removed and case and
    compatibility forms folded: what a file system or a tool may treat as the same name."""
    kept = "".join(ch for ch in component if unicodedata.category(ch) not in ("Cf", "Mn", "Me"))
    return unicodedata.normalize("NFKC", kept).casefold().rstrip(" .")


def fold_name_nfc(name: str) -> str:
    return unicodedata.normalize("NFC", name)


def fold_name(name: str) -> str:
    """Names a case-insensitive or normalizing file system could treat as one."""
    return unicodedata.normalize("NFC", name).casefold()


def file_key(path: str) -> str:
    """The env file path as a file system that folds names would see it (two files with the
    same key are one file there)."""
    return "/".join(fold_name(_skeleton(fold_name_nfc(part))) for part in path.split("/"))


def _file_ok(value: str) -> str:
    if len(value) > 1024 or not _FILE_PATH.fullmatch(value):
        raise ValueError("is not a relative env file path (see Worktree setup, Env files)")
    for ch in value:
        if unicodedata.category(ch) in ("Cc", "Zl", "Zp", "Cs", "Co"):
            raise ValueError("contains a control, separator, surrogate or private-use character")
    parts = value.split("/")
    for part in parts:
        if part.casefold() in _FORBIDDEN_COMPONENTS or _skeleton(part) in _FORBIDDEN_COMPONENTS:
            raise ValueError("has a . .. .git or .claude component")
        if not _skeleton(part):
            raise ValueError("has an empty component")
    if _skeleton(parts[-1]) == ".mcp.json":
        raise ValueError("names .mcp.json")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", regex_engine="python-re", validate_default=True)


class IntegerGen(_Model):
    min: Annotated[StrictInt, BeforeValidator(_plain_int), Field(ge=0, le=MAX_INT)]
    max: Annotated[StrictInt, BeforeValidator(_plain_int), Field(ge=0, le=MAX_INT)]
    skip_used_ports: StrictBool = False

    @model_validator(mode="after")
    def _range(self) -> IntegerGen:
        if self.min > self.max:
            raise ValueError("min is greater than max")
        if self.skip_used_ports and (self.min < 1024 or self.max > 65535):
            raise ValueError("skip_used_ports needs 1024 <= min and max <= 65535")
        return self


class IdentifierGen(_Model):
    min_length: Annotated[StrictInt, BeforeValidator(_plain_int), Field(ge=8, le=63)] = 12
    max_length: Annotated[StrictInt, BeforeValidator(_plain_int), Field(ge=8, le=63)] | None = None

    @model_validator(mode="after")
    def _range(self) -> IdentifierGen:
        if self.max_length is not None and self.min_length > self.max_length:
            raise ValueError("min_length is greater than max_length")
        return self

    @property
    def effective_max(self) -> int:
        return self.min_length if self.max_length is None else self.max_length


class Variable(_Model):
    name: Annotated[
        StrictStr, StringConstraints(pattern="^" + _NAME.pattern), AfterValidator(_name_ok)
    ]
    file: Annotated[StrictStr, AfterValidator(_file_ok)]
    integer: IntegerGen | None = None
    identifier: IdentifierGen | None = None

    @model_validator(mode="after")
    def _one_generator(self) -> Variable:
        if (self.integer is None) == (self.identifier is None):
            raise ValueError("exactly one of integer and identifier is required")
        return self


RunItem = Annotated[StrictStr, StringConstraints(pattern=r"^[^\x00]*\Z")]


class Script(_Model):
    run: Annotated[list[RunItem], Field(min_length=1)]
    timeout: Annotated[StrictInt, BeforeValidator(_plain_int), Field(ge=1, le=86400)] = 600

    @model_validator(mode="after")
    def _run_ok(self) -> Script:
        if not self.run[0]:
            raise ValueError("run[0] must not be empty")
        if script_path(self.run[0]) == "":
            raise ValueError("run[0]: a relative path with a / must not contain a .. component")
        return self


class PreCreateScript(Script):
    timeout: Annotated[StrictInt, BeforeValidator(_plain_int), Field(ge=1, le=120)] = 60


class Scripts(_Model):
    model_config = ConfigDict(
        extra="forbid", regex_engine="python-re", validate_default=True, populate_by_name=False
    )
    pre_create: PreCreateScript | None = Field(default=None, alias="pre-create")
    post_create: Script | None = Field(default=None, alias="post-create")
    pre_remove: Script | None = Field(default=None, alias="pre-remove")
    post_remove: Script | None = Field(default=None, alias="post-remove")

    @model_validator(mode="after")
    def _any(self) -> Scripts:
        if not self.by_event():
            raise ValueError("at least one script is required")
        return self

    def by_event(self) -> dict[str, Script]:
        found = {
            "pre-create": self.pre_create,
            "post-create": self.post_create,
            "pre-remove": self.pre_remove,
            "post-remove": self.post_remove,
        }
        return {event: s for event, s in found.items() if s is not None}


class SetupDeclaration(_Model):
    version: Annotated[Literal[1], BeforeValidator(_plain_int)]
    variables: Annotated[list[Variable], Field(max_length=MAX_VARIABLES)] | None = None
    scripts: Scripts | None = None

    @model_validator(mode="after")
    def _rules(self) -> SetupDeclaration:
        if not self.variables and self.scripts is None:
            raise ValueError("at least one of variables and scripts is required")
        seen: set[str] = set()
        for var in self.variables or []:
            if var.name in seen:
                raise ValueError(f"variable {var.name!r} is declared twice")
            seen.add(var.name)
        files: dict[str, str] = {}
        for var in self.variables or []:
            if files.setdefault(file_key(var.file), var.file) != var.file:
                raise ValueError("two env files differ only in case or normalization")
        return self

    def env_files(self) -> list[str]:
        """The distinct env file paths, in declaration order."""
        out: dict[str, str] = {}
        for var in self.variables or []:
            out.setdefault(file_key(var.file), var.file)
        return list(out.values())

    def scripts_by_event(self) -> dict[str, Script]:
        return {} if self.scripts is None else self.scripts.by_event()


def script_path(run0: str) -> str | None:
    """The path of ``run[0]`` inside a tree when it is a relative path with a ``/``, normalized
    (``./a/b`` is ``a/b``); None for a bare name (looked up on ``PATH``) or an absolute path;
    ``""`` for one that is not acceptable (a ``..`` or an empty component)."""
    if "/" not in run0 or run0.startswith("/"):
        return None
    parts = run0.split("/")
    if ".." in parts or "" in parts:
        return ""
    kept = [p for p in parts if p != "."]
    return "/".join(kept) if kept else ""


def check_token_names(decl: SetupDeclaration, token_envs: Iterable[str]) -> None:
    """No variable may be named like a ``hosts.*.token_env`` variable (a script's environment
    strips those, and a value of that name would shadow a credential)."""
    tokens = set(token_envs)
    for var in decl.variables or []:
        if var.name in tokens:
            raise ValueError(f"variable {var.name!r} is also a hosts.*.token_env name")


def check_lease_wait(decl: SetupDeclaration, lease_wait_s: int) -> None:
    """``pre-create`` holds the per-clone lease: its timeout is at most half of ``lease_wait``."""
    script = decl.scripts_by_event().get("pre-create")
    if script is not None and script.timeout * 2 > lease_wait_s:
        raise ValueError(
            f"scripts.pre-create.timeout {script.timeout} is more than half of lease_wait "
            f"({lease_wait_s} seconds)"
        )
