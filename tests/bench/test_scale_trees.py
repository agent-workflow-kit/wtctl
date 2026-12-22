"""Create, status, baseline check and remove on generated trees of 5,000 and 30,000 tracked files
(varied depth and size), with an ignored build-output tree in the new worktree and nested
repositories, plus three large-file cases aimed at the baseline byte bounds (issues #28, #137).

    BENCH_DIR=<big disk> uv run pytest -m bench tests/bench/test_scale_trees.py -s

Knobs: ``BENCH_SCALE_REPEATS`` (3), ``BENCH_SCALE_SIZES`` (``5000,30000``). Local and offline: the
remote is a local bare clone. Trees are built under ``BENCH_DIR`` (default ``.bench`` at the
repository root; the free-space and path checks are those of ``tests/bench/world.py``), one
directory per case, deleted when the case ends. A tripped bound is reported, never asserted; one
process at a time.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.bench.test_small_setup import Small
from tests.bench.world import MARKER, bench_dir, cleanup_bench_dir, prepare_bench_dir

pytestmark = pytest.mark.bench

DEPTHS = (1, 3, 6, 10)  # directory depth of the generated files, cycled per directory
MIB = 1024 * 1024


def populate_tree(root: Path, files: int) -> None:
    """``files`` tracked files in dirs of varied depth. File ``i`` is ``"file <i>\\n"`` repeated
    ``1 + (i * 37) % 4000`` times, cut to ``(i * 613) % 40000`` characters, so its size is the
    shorter of the two (from empty up to a few tens of KiB)."""
    per_dir = 50
    for i in range(files):
        d = i // per_dir
        depth = DEPTHS[d % len(DEPTHS)]
        parts = [f"pkg{d % 40:02d}"] + [f"s{(d // 40 + k) % 7}" for k in range(depth - 1)]
        parts.append(f"d{d}")
        path = root.joinpath(*parts, f"f{i}.txt")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text((f"file {i}\n" * (1 + (i * 37) % 4000))[: (i * 613) % 40_000])


def populate_big(root: Path, sizes_mib: list[int]) -> None:
    """Covered config files (``.claude/``) of the given sizes: what baseline byte bounds read."""
    (root / ".claude").mkdir(parents=True)
    (root / "README.md").write_text("x\n")
    for k, size in enumerate(sizes_mib):
        data = bytes((k + j) % 251 for j in range(MIB))
        with (root / ".claude" / f"big{k}.json").open("wb") as fh:
            for _ in range(size):
                fh.write(data)


def populate_build(wt: Path, dirs: int, per_dir: int, nested: int) -> int:
    """An ignored build-output tree and ``nested`` ignored nested repositories; returns files."""
    n = 0
    for k in range(dirs):
        leaf = wt / "dist" / f"c{k % 50}" / f"m{k}" / "lib"
        leaf.mkdir(parents=True, exist_ok=True)
        for f in range(per_dir):
            (leaf / f"o{f}.js").write_text(f"//{k}.{f}\n")
            n += 1
    for k in range(nested):
        r = wt / "nested" / f"r{k}"
        (r / ".git").mkdir(parents=True)
        (r / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    return n


def _first_line(text: str, limit: int) -> str:
    return text.strip().replace("\n", " ")[:limit]


def _note_ok(op: str, so: str) -> str | None:
    """What a successful create, status or baseline check says about the baseline (R3): a bound
    that tripped must show here, not only as a nonzero exit."""
    try:
        j = json.loads(so)
    except ValueError:
        return f"{op} ok, output not JSON"
    if op == "create":
        rec = j.get("record", {})
        recorded = bool(rec.get("baseline_digest"))
        return f"create ok; state={rec.get('state')}; baseline recorded={recorded}"
    if op == "status":
        base = j.get("checks", {}).get("baseline", {})
        found = len(base.get("details", []))
        return f"status ok; baseline check={base.get('status')}; details={found}"
    if op == "baseline":
        return (
            f"baseline check ok; changed={j.get('changed')}; "
            f"uncovered={len(j.get('uncovered', []))}; "
            f"new_coverage={len(j.get('new_coverage', []))}"
        )
    return None


def _case(
    w: Small,
    label: str,
    repeats: int,
    build: tuple[int, int, int] | None,
    *,
    expect_refusal: bool = False,
) -> list[str]:
    """Rows and NOTE lines for one case. Only successful runs enter the timing series (a refused
    ``remove`` too when ``expect_refusal``); a timeout or failure is a NOTE."""
    out: list[str] = []
    series: dict[str, list[float]] = {"create": [], "status": [], "baseline": [], "remove": []}
    notes: list[str] = []

    def run(*argv: str) -> tuple[float, int, str, str] | None:
        try:
            return w.run_raw(*argv)
        except subprocess.TimeoutExpired:
            notes.append(f"{argv[0]} timed out")
            return None

    for i in range(repeats):
        got = run("create", "--repo", w.repo_id, "--holder", "b")
        if got is None:
            break
        wall, code, so, se = got
        if code != 0:
            notes.append(f"create exit {code}: {_first_line(so or se, 600)}")
            break
        series["create"].append(wall)
        if i == 0 and (n := _note_ok("create", so)):
            notes.append(n)
        try:
            rec = json.loads(so)["record"]
            rid = rec["id"]
        except (ValueError, KeyError, TypeError) as exc:
            notes.append(f"create output unparsable: {exc!r}: {_first_line(so, 200)}")
            break
        if build:
            populate_build(Path(rec["path"]), *build)
        stop = False
        for op, argv in (
            ("status", ("status", rid)),
            ("baseline", ("baseline", "check", rid)),
            ("remove", ("remove", rid, "--holder", "b", "--yes")),
        ):
            got = run(*argv)
            if got is None:
                stop = True
                break
            wall, code, so, se = got
            refused = op == "remove" and code != 0 and expect_refusal
            if code == 0 or refused:
                series[op].append(wall)
            if code == 0 and i == 0 and (n := _note_ok(op, so)):
                notes.append(n)
            if code != 0:
                notes.append(f"{op} exit {code}: {_first_line(so or se, 200)}")
                if op == "remove":
                    notes.append("remove refused; tree left in place")
                    stop = True
        if stop:
            break
    for op, vals in series.items():
        if vals:
            out.append(
                f"| {label} | {op} | {statistics.median(vals):.2f} "
                f"| {max(vals):.2f} | {len(vals)} |"
            )
    out.extend(f"NOTE {label}: {n}" for n in notes)
    return out


@pytest.fixture(scope="module")
def bench_base() -> Iterator[Path]:
    """The module's own ``scale`` subdirectory of the benchmark directory. Only that subdirectory
    is ever emptied, so another module's data (``results.json``, ``BENCH_KEEP`` trees) survives a
    run of the whole ``tests/bench`` directory. The base is prepared (and cleaned afterwards) only
    when this module finds it without the marker."""
    base = bench_dir()
    created = not (base / MARKER).exists()
    if created:
        prepare_bench_dir(base)
    scale = base / "scale"
    shutil.rmtree(scale, ignore_errors=True)
    scale.mkdir()
    try:
        yield scale
    finally:
        shutil.rmtree(scale, ignore_errors=True)
        if created:
            cleanup_bench_dir(base)


def _run_case(
    base: Path,
    name: str,
    label: str,
    repeats: int,
    build: tuple[int, int, int] | None,
    *,
    expect_refusal: bool = False,
    **small: Any,
) -> None:
    """Build one case under ``base/name``, run it, print its rows at once, delete its directory."""
    case_dir = base / name
    rows: list[str] = []
    try:
        w = Small(case_dir, **small)
        rows = _case(w, label, repeats, build, expect_refusal=expect_refusal)
    except (subprocess.TimeoutExpired, subprocess.CalledProcessError) as e:
        rows = [f"NOTE {label}: building the case failed: {type(e).__name__}: {e}"[:600]]
    finally:
        print("\n" + "\n".join(rows), flush=True)
        shutil.rmtree(case_dir, ignore_errors=True)


def test_scale_trees(bench_base: Path) -> None:
    repeats = int(os.environ.get("BENCH_SCALE_REPEATS", "3"))
    sizes = [int(s) for s in os.environ.get("BENCH_SCALE_SIZES", "5000,30000").split(",")]
    print(f"\nload before: {os.getloadavg()}; cpus {os.cpu_count()}; runs {repeats}")
    print("| Case | Op | Median (s) | Max (s) | Runs |")
    print("| --- | --- | --- | --- | --- |", flush=True)
    for n in sizes:
        for name, local, setup in (
            ("remote", False, False),
            ("remote+setup", False, True),
            ("local", True, False),
            ("local+setup", True, True),
        ):
            _run_case(
                bench_base,
                f"t{n}-{name}",
                f"{n} files, {name}, 20k ignored build files",
                repeats,
                (400, 50, 0),
                local=local,
                setup=setup,
                files=n,
                populate=lambda r, n=n: populate_tree(r, n),
            )
        # Nested repositories make `remove` refuse (`dirty`, from the `nested_repos` check, which
        # finds the planted repositories; the scan limit is not involved): time the refusal.
        _run_case(
            bench_base,
            f"t{n}-nested",
            f"{n} files, local, 20k ignored + 200 nested repos",
            1,
            (400, 50, 200),
            expect_refusal=True,
            local=True,
            setup=False,
            files=n,
            populate=lambda r, n=n: populate_tree(r, n),
        )
    print(f"\nload after: {os.getloadavg()}")


@pytest.mark.parametrize(
    ("label", "sizes"),
    [
        ("3 x 40 MiB covered files (120 MiB)", [40, 40, 40]),
        ("one 70 MiB covered file (over the 64 MiB per-file bound)", [70]),
        ("5 x 60 MiB covered files (300 MiB, over the 256 MiB total)", [60] * 5),
    ],
)
def test_large_files(bench_base: Path, label: str, sizes: list[int]) -> None:
    for name, local in (("remote", False), ("local", True)):
        _run_case(
            bench_base,
            f"big{sum(sizes)}-{len(sizes)}-{name}",
            f"{label}, {name}",
            1,
            None,
            local=local,
            setup=False,
            files=1,
            populate=lambda r: populate_big(r, sizes),
        )
