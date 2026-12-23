"""A ``remove`` run again: after a result that stopped part-way, and after one that finished.

Scenarios (d) of "Unattended use > Concurrent and repeated calls" in docs/interface.md.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.removelib import RR
from tests.test_remove_delete import disposable, stuck


@pytest.fixture
def w(tmp_path: Path, private_home: Path, inproc) -> RR:  # noqa: ANN001
    return RR(tmp_path, private_home)


def test_a_rerun_after_a_partial_result_follows_the_partial_rules_then_a_third_is_not_found(
    w: RR,
    capsys,  # noqa: ANN001
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w.start(capsys)
    disposable(w, "stuck.txt")
    flag = stuck(monkeypatch, "stuck.txt")
    assert w.refused(code=1)["code"] == "partial"  # the call that stopped part-way
    assert w.state_of() == "partial"
    # the same call again, by the same kind of caller, changes nothing and says who must finish it
    snap = (w.refs(), w.admin_entries(), sorted(p.name for p in w.clone.parent.iterdir()))
    for _ in range(2):
        assert w.refused(code=13)["code"] == "confirmation_required"
        assert w.state_of() == "partial"
        assert (
            w.refs(),
            w.admin_entries(),
            sorted(p.name for p in w.clone.parent.iterdir()),
        ) == snap
    flag["on"] = False
    d = w.removed("--force", human=True)  # a person finishes it
    assert d["record"]["state"] == "removed"
    # run again after it succeeded: a tombstone, exit 10 with its state, for any actor
    for human in (False, True):
        err = w.refused(code=10, human=human)
        assert err["code"] == "not_found"
        assert err["details"]["state"] == "removed" and "removed_at" in err["details"]
    assert w.state_of() == "removed"
