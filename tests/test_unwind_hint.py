"""The baseline hint helpers in ``unwind`` (issue #172): notes, remedy, surrogates."""

from __future__ import annotations

from wtctl import repobaseline, unwind
from wtctl.repobaseline import Detail, Item


def _item(
    path: str, typ: str, bound: str | None, limit: int | None, file: str | None = None
) -> Item:
    detail = Detail("incomplete", bound, file) if bound else "incomplete"
    return Item("claude", path, None, typ, "", detail, bound_limit=limit)


def test_a_nested_file_in_a_directory_item_is_named() -> None:
    notes = unwind.bound_notes([_item(".claude", "directory", "file", 20, "a/big.bin")])
    assert notes == ["the per-file byte bound (20 bytes) was exceeded at .claude/a/big.bin"]


def test_a_root_directory_item_names_only_the_file() -> None:
    notes = unwind.bound_notes([_item(".", "directory", "bytes", 9, "x/y")])
    assert notes == ["the total byte bound (9 bytes) was exceeded at x/y"]


def test_no_bound_information_gives_no_notes_and_a_hedged_generic_hint() -> None:
    items = [_item("f", "file", None, None)]
    assert unwind.bound_notes(items) == []
    hint = unwind.remedy(unwind.positions(items), [])
    assert "could not be read in full" in hint
    assert "bound or deadline was reached" not in hint
    assert "remove.nested_scan_limit" in hint


def test_a_missing_limit_does_not_raise() -> None:
    first = _item("a", "file", "entries", None)
    notes = unwind.bound_notes([first])
    assert len(notes) == 1 and "entry bound" in notes[0] and "at a" in notes[0]


def test_mount_remedy_keeps_the_bound_notes() -> None:
    items = [
        Item("git", "hooks", None, "symlink", "", "mount_point"),
        _item("f", "file", "file", 5),
    ]
    out = unwind.remedy(unwind.positions(items), unwind.bound_notes(items))
    assert "file system" in out
    assert "per-file byte bound (5 bytes) was exceeded at f" in out


def test_bound_notes_do_not_cross_contaminate() -> None:
    per = unwind.remedy([], unwind.bound_notes([_item("f", "file", "file", 5)]))
    assert "total byte bound" not in per and "entry bound" not in per
    ent = unwind.remedy([], unwind.bound_notes([_item("d", "directory", "entries", 7)]))
    assert "byte bound" not in ent and "no setting" not in ent


def test_an_undecodable_bound_file_name_stays_encodable() -> None:
    bad = b"bad\xff".decode("utf-8", "surrogateescape")
    item = _item(".claude", "directory", "file", 5, f"d/{bad}")
    notes = unwind.bound_notes([item])
    assert "\udcff" not in notes[0]
    notes[0].encode("utf-8")
    assert repobaseline._printable(bad).encode("utf-8")
    assert "\udcff" not in (item.bound_file or "")
