"""Create, status, baseline check and remove on generated trees of 5,000 and 30,000 tracked files
(varied depth and size), with an ignored build-output tree in the new worktree and nested
repositories, plus three large-file cases aimed at the baseline byte bounds (issues #28, #137).

    BENCH_DIR=<big disk> uv run pytest -m bench tests/bench/test_scale_trees.py -s

Knobs: ``BENCH_SCALE_REPEATS`` (3), ``BENCH_SCALE_SIZES`` (``5000,30000``). Local and offline: the
remote is a local bare clone. A tripped bound is reported, never asserted; one process at a time.
"""

from __future__ import annotations

import os
import statistics
from pathlib import Path

import pytest

from tests.bench.test_small_setup import Small

pytestmark = pytest.mark.bench

DEPTHS = (1, 3, 6, 10)  # directory depth of the generated files, cycled per directory
MIB = 1024 * 1024


def populate_tree(root: Path, files: int) -> None:
    """``files`` tracked files in dirs of varied depth; sizes from 0 B to about 40 KiB."""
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


def _case(w: Small, label: str, repeats: int, build: tuple[int, int, int] | None) -> list[str]:
    out: list[str] = []
    series: dict[str, list[float]] = {"create": [], "status": [], "baseline": [], "remove": []}
    notes: list[str] = []
    for _ in range(repeats):
        wall, code, so, se = w.run_raw("create", "--repo", w.repo_id, "--holder", "b")
        series["create"].append(wall)
        if code != 0:
            notes.append(f"create exit {code}: {(so or se)[:600]}")
            break
        import json

        rec = json.loads(so)["record"]
        rid = rec["id"]
        if build:
            populate_build(Path(rec["path"]), *build)
        for op, argv in (
            ("status", ("status", rid)),
            ("baseline", ("baseline", "check", rid)),
            ("remove", ("remove", rid, "--holder", "b", "--yes")),
        ):
            wall, code, so, se = w.run_raw(*argv)
            series[op].append(wall)
            if code != 0:
                notes.append(f"{op} exit {code}: {(so or se)[:200]}")
            if code != 0 and op == "remove":
                notes.append("remove refused; tree left in place")
                break
        else:
            continue
        break
    for op, vals in series.items():
        if vals:
            out.append(
                f"| {label} | {op} | {statistics.median(vals):.2f} "
                f"| {max(vals):.2f} | {len(vals)} |"
            )
    out.extend(f"NOTE {label}: {n}" for n in notes)
    return out


def test_scale_trees(tmp_path: Path) -> None:
    repeats = int(os.environ.get("BENCH_SCALE_REPEATS", "3"))
    sizes = [int(s) for s in os.environ.get("BENCH_SCALE_SIZES", "5000,30000").split(",")]
    load = os.getloadavg()
    rows: list[str] = []
    for n in sizes:
        for name, local, setup in (
            ("remote", False, False),
            ("remote+setup", False, True),
            ("local", True, False),
            ("local+setup", True, True),
        ):
            w = Small(
                tmp_path / f"t{n}-{name}",
                local=local,
                setup=setup,
                files=n,
                populate=lambda r, n=n: populate_tree(r, n),
            )
            rows += _case(w, f"{n} files, {name}, 20k ignored build files", repeats, (400, 50, 0))
        # Nested repositories make `remove` refuse by design: time the refusal, not a removal.
        w = Small(
            tmp_path / f"t{n}-nested",
            local=True,
            setup=False,
            files=n,
            populate=lambda r, n=n: populate_tree(r, n),
        )
        rows += _case(w, f"{n} files, local, 20k ignored + 200 nested repos", 1, (400, 50, 200))
    print(f"\nload before: {load}; after: {os.getloadavg()}; cpus {os.cpu_count()}; runs {repeats}")
    print("| Case | Op | Median (s) | Max (s) | Runs |")
    print("| --- | --- | --- | --- | --- |")
    print("\n".join(rows))


@pytest.mark.parametrize(
    ("label", "sizes"),
    [
        ("3 x 40 MiB covered files (120 MiB)", [40, 40, 40]),
        ("one 70 MiB covered file (over the 64 MiB per-file bound)", [70]),
        ("5 x 60 MiB covered files (300 MiB, over the 256 MiB total)", [60] * 5),
    ],
)
def test_large_files(tmp_path: Path, label: str, sizes: list[int]) -> None:
    rows: list[str] = []
    for name, local in (("remote", False), ("local", True)):
        w = Small(
            tmp_path / name,
            local=local,
            setup=False,
            files=1,
            populate=lambda r: populate_big(r, sizes),
        )
        rows += _case(w, f"{label}, {name}", 1, None)
    print("\n" + "\n".join(rows))
