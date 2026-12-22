"""Generating the per-worktree values of a setup declaration (docs/interface.md, Worktree setup,
Values).

Pure choice, no storage: :func:`draw` picks one value per variable such that none is a value the
main checkout's env files give any listed name, none is reserved (asked through ``is_reserved``,
which the caller answers under the ``state.db`` write lock, so the answer cannot go stale before
the reservation is inserted), none repeats within the draw, and a port with ``skip_used_ports`` can
be bound right now on all four addresses. Each variable examines at most 1000 candidates; finding
none is :class:`ValuesExhausted`.

Seams: TODO(#134) output of the values; the reservation rows and their release are in ``state``.
"""

from __future__ import annotations

import errno
import secrets
import socket
import string
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Protocol

from .errors import WtctlError
from .setupdecl import IdentifierGen, IntegerGen, SetupDeclaration, Variable

MAX_CANDIDATES = 1000
PORT_ADDRESSES = (
    (socket.AF_INET, "0.0.0.0"),
    (socket.AF_INET6, "::"),
    (socket.AF_INET, "127.0.0.1"),
    (socket.AF_INET6, "::1"),
)
_FIRST = string.ascii_lowercase
_REST = string.ascii_lowercase + string.digits


class Rng(Protocol):
    def randbelow(self, n: int) -> int: ...


class _SystemRng:
    def randbelow(self, n: int) -> int:
        return secrets.randbelow(n)


@dataclass(frozen=True)
class ReservedValue:
    name: str
    file: str
    value: str


class ValuesExhausted(Exception):
    def __init__(self, variable: str) -> None:
        super().__init__(f"no free value for {variable}")
        self.variable = variable


def exhausted_error(variable: str) -> WtctlError:
    """``create_failed`` (exit 12), ``details.cause: values_exhausted``, naming the variable."""
    return WtctlError(
        "create_failed",
        f"no free value was found for {variable} within {MAX_CANDIDATES} candidates "
        "(widen its range, release reservations that are no longer needed, or free a port)",
        details={"cause": "values_exhausted", "variable": variable},
    )


def port_free(port: int) -> bool:
    """Whether a TCP socket can bind ``port`` right now on each of ``0.0.0.0``, ``::``,
    ``127.0.0.1`` and ``::1``. An address family or address the host lacks is ignored; any other
    failure (in use, refused) counts as not free."""
    for family, address in PORT_ADDRESSES:
        try:
            s = socket.socket(family, socket.SOCK_STREAM)
        except OSError:
            continue  # no such address family here
        try:
            if family == socket.AF_INET6:
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s.bind((address, port))
        except OSError as exc:
            if exc.errno in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL, errno.EPROTONOSUPPORT):
                continue
            return False
        finally:
            s.close()
    return True


def main_keys(values: Iterable[str]) -> frozenset[str]:
    """The forms a candidate is compared with: the main checkout's values casefolded, and a
    decimal one also as the integer it denotes (``03000`` and ``3000`` are the same port)."""
    keys: set[str] = set()
    for v in values:
        keys.add(v.casefold())
        if v.isascii() and v.isdigit():
            keys.add(str(int(v)))
    return frozenset(keys)


def _integer(
    var: Variable,
    gen: IntegerGen,
    ok: Callable[[str], bool],
    probe: Callable[[int], bool],
    rng: Rng,
) -> str:
    span = gen.max - gen.min + 1
    start = rng.randbelow(span)
    for i in range(min(span, MAX_CANDIDATES)):
        n = gen.min + (start + i) % span
        text = str(n)
        if ok(text) and (not gen.skip_used_ports or probe(n)):
            return text
    raise ValuesExhausted(var.name)


def _identifier(var: Variable, gen: IdentifierGen, ok: Callable[[str], bool], rng: Rng) -> str:
    lo, hi = gen.min_length, gen.effective_max
    for _ in range(MAX_CANDIDATES):
        length = lo + rng.randbelow(hi - lo + 1)
        text = _FIRST[rng.randbelow(len(_FIRST))] + "".join(
            _REST[rng.randbelow(len(_REST))] for _ in range(length - 1)
        )
        if ok(text):
            return text
    raise ValuesExhausted(var.name)


def draw(
    decl: SetupDeclaration,
    main_values: Iterable[str],
    is_reserved: Callable[[str], bool],
    *,
    port_probe: Callable[[int], bool] = port_free,
    rng: Rng | None = None,
) -> list[ReservedValue]:
    """One value per variable of ``decl``, in declaration order. Raises :class:`ValuesExhausted`."""
    rng = rng or _SystemRng()
    forbidden = main_keys(main_values)
    chosen: set[str] = set()

    def ok(text: str) -> bool:
        return text.casefold() not in forbidden and text not in chosen and not is_reserved(text)

    out: list[ReservedValue] = []
    for var in decl.variables or []:
        if var.integer is not None:
            value = _integer(var, var.integer, ok, port_probe, rng)
        else:
            assert var.identifier is not None
            value = _identifier(var, var.identifier, ok, rng)
        chosen.add(value)
        out.append(ReservedValue(var.name, var.file, value))
    return out
