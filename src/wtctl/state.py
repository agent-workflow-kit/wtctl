"""``state.db``: schema, migrations, leases, ids, compare-and-set transitions and labels.

The database is private to wtctl (design guide section 6). Everything that changes it runs in one
``BEGIN IMMEDIATE`` transaction, so concurrent processes serialise on SQLite's write lock.
Process liveness (for lease takeover) and the clock come from the gateway.

Plugs in as ``open_state(ctx)`` (see ``context.py``); the handle is a ``State``.
"""

from __future__ import annotations

import base64
import datetime as dt
import json
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import labels as labelmod
from .errors import UsageError, WtctlError
from .gateway import Gateway, ProcessUnreadable

if TYPE_CHECKING:
    from .context import Context
    from .setupvalues import ReservedValue

Record = dict[str, Any]

LIVE_STATES = ("creating", "active", "unlinked", "missing", "clone_missing", "partial")
TOMBSTONE_STATES = ("gone", "removed", "forgotten")
STATES = LIVE_STATES + TOMBSTONE_STATES
OBJECT_TYPES = ("worktree", "throwaway")
BOOTSTRAP_STATES = ("none", "ok", "failed", "interrupted")
# untracked: exempt by exact path while its content hash is unchanged; ignored_dir: exempt by
# prefix (everything below it); ignored_file: exempt by exact path.
BOOTSTRAP_PATH_KINDS = ("untracked", "ignored_file", "ignored_dir")

_RUN_MARKER = -1  # the ``step`` of the row that numbers a bootstrap run (no argv)

GLOBAL_LEASE = "global"
LEASE_TTL = 600.0  # 10 minutes, renewed while held (docs/design.md, Concurrency)
_POLL = 0.1
_BUSY_TIMEOUT = 30.0  # seconds SQLite waits on a locked database (tests shorten it)

_ID_ALPHABET = "abcdefghijklmnopqrstuvwxyz234567"
_ID_BODY = "[a-z2-7]"

# --- schema ---------------------------------------------------------------------------------

_TOMB = "('gone','removed','forgotten')"

# Additive only: a later version adds tables, columns (ALTER TABLE ... ADD COLUMN) and indexes and
# never drops, renames or rewrites anything, so an older binary's reads keep working and it
# refuses (rather than damages) a database whose version it does not know.
MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    (
        1,
        (
            "CREATE TABLE schema_version (version INTEGER NOT NULL)",
            # Every id ever allocated, so an id is never reused even after its tombstone is
            # deleted or when a vetoed create never wrote a record.
            "CREATE TABLE ids (id TEXT PRIMARY KEY, allocated TEXT NOT NULL)",
            f"""CREATE TABLE records (
                id TEXT PRIMARY KEY CHECK (length(id) = 11 AND id GLOB 'wt-{_ID_BODY * 8}'),
                object_type TEXT NOT NULL CHECK (object_type IN ('worktree','throwaway')),
                owned INTEGER CHECK (owned IN (0,1)),
                state TEXT NOT NULL CHECK (state IN
                    ('creating','active','unlinked','missing','clone_missing','partial',
                     'gone','removed','forgotten')),
                repo TEXT NOT NULL,
                clone_path TEXT, common_dir TEXT, common_id TEXT, admin_dir TEXT,
                base_dir TEXT, root_id TEXT,
                path TEXT NOT NULL,
                dir_id TEXT, name TEXT, branch TEXT,
                created_branch INTEGER CHECK (created_branch IN (0,1)),
                base TEXT, base_sha TEXT, head_at_create TEXT, ref TEXT, source TEXT,
                depth INTEGER, fetch_url TEXT, remote TEXT,
                reflog_start_ts TEXT, reflog_start_sha TEXT, baseline_digest TEXT,
                bootstrap_state TEXT NOT NULL DEFAULT 'none'
                    CHECK (bootstrap_state IN ('none','ok','failed','interrupted')),
                missing_since TEXT, missing_seen TEXT,
                created TEXT NOT NULL, updated TEXT NOT NULL, removed_at TEXT, last_error TEXT
            )""",
            f"""CREATE UNIQUE INDEX records_live_name ON records(repo, name)
                WHERE object_type = 'worktree' AND name IS NOT NULL AND state NOT IN {_TOMB}""",
            f"CREATE UNIQUE INDEX records_live_path ON records(path) WHERE state NOT IN {_TOMB}",
            "CREATE INDEX records_state ON records(state)",
            """CREATE TABLE holders (
                record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                holder TEXT NOT NULL, PRIMARY KEY (record_id, holder))""",
            """CREATE TABLE labels (
                record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                "key" TEXT NOT NULL, value TEXT NOT NULL,
                PRIMARY KEY (record_id, "key", value))""",
            """CREATE TABLE stash_ids (
                record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                oid TEXT NOT NULL, PRIMARY KEY (record_id, oid))""",
            """CREATE TABLE baseline_items (
                record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                path TEXT NOT NULL, "key" TEXT, kind TEXT NOT NULL, class TEXT NOT NULL,
                digest TEXT NOT NULL, anchor_id TEXT)""",
            "CREATE INDEX baseline_items_record ON baseline_items(record_id)",
            """CREATE TABLE bootstrap_paths (
                record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                path TEXT NOT NULL, kind TEXT NOT NULL, digest TEXT,
                PRIMARY KEY (record_id, path))""",
            """CREATE TABLE bootstrap_nested (
                record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                path TEXT NOT NULL, PRIMARY KEY (record_id, path))""",
            """CREATE TABLE bootstrap_runs (
                record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                run INTEGER NOT NULL, step INTEGER NOT NULL, argv_json TEXT NOT NULL,
                "exit" INTEGER, duration_ms INTEGER, output_tail TEXT, started TEXT,
                PRIMARY KEY (record_id, run, step))""",
            """CREATE TABLE clones (
                repo TEXT PRIMARY KEY, path TEXT NOT NULL, common_dir TEXT, common_id TEXT,
                source TEXT, fetch_url TEXT, mirror_path TEXT, verified_at TEXT,
                default_branch TEXT)""",
            """CREATE TABLE anchors (
                path TEXT PRIMARY KEY, dev_ino TEXT NOT NULL, recorded_at TEXT NOT NULL)""",
            """CREATE TABLE leases (
                name TEXT PRIMARY KEY, pid INTEGER NOT NULL, start_time TEXT NOT NULL,
                expires REAL NOT NULL)""",
        ),
    ),
    (
        2,
        (
            # the baseline format of a record (docs/interface.md, Baseline, Format); no row: 1
            """CREATE TABLE baseline_meta (
                record_id TEXT PRIMARY KEY REFERENCES records(id) ON DELETE CASCADE,
                format INTEGER NOT NULL)""",
        ),
    ),
    (
        3,
        (
            # the cone directories of a sparse worktree (docs/interface.md, Sparse checkouts);
            # no row: the worktree is not sparse
            """CREATE TABLE sparse_dirs (
                record_id TEXT NOT NULL REFERENCES records(id) ON DELETE CASCADE,
                dir TEXT NOT NULL, PRIMARY KEY (record_id, dir))""",
        ),
    ),
    (
        4,
        (
            # Worktree setup (docs/interface.md, Values). A reservation is its own row, not part of
            # the record: it names the record by id without a foreign key, so it outlives the
            # record and the expiry of its tombstone. `started` is set immediately before the first
            # script runs or env file is written; `scripts` is 0 after --no-bootstrap.
            """CREATE TABLE setup_reservations (
                record_id TEXT PRIMARY KEY, repo TEXT NOT NULL, path TEXT NOT NULL,
                commands TEXT NOT NULL, main_names TEXT NOT NULL,
                scripts INTEGER NOT NULL CHECK (scripts IN (0,1)),
                started INTEGER NOT NULL DEFAULT 0 CHECK (started IN (0,1)),
                created TEXT NOT NULL)""",
            # One uniqueness rule across every reservation, integer or identifier, of every repo.
            """CREATE TABLE setup_values (
                record_id TEXT NOT NULL REFERENCES setup_reservations(record_id)
                    ON DELETE CASCADE,
                name TEXT NOT NULL, file TEXT NOT NULL, value TEXT NOT NULL UNIQUE,
                PRIMARY KEY (record_id, name))""",
        ),
    ),
    (
        5,
        (
            # The setup state of a record and the result of its teardown (#131), kept in the
            # reservation row so that they outlive a deleted record, like the values. `setup_state`
            # is pending, ok, failed or interrupted; `teardown` none, done, failed or skipped;
            # `env_ready` is set once every env file was written; `results` is the JSON list of
            # the last run of each event; `last_refusal` the reason of the last refusal.
            "ALTER TABLE setup_reservations ADD COLUMN setup_state TEXT NOT NULL DEFAULT 'pending'"
            " CHECK (setup_state IN ('pending','ok','failed','interrupted'))",
            "ALTER TABLE setup_reservations ADD COLUMN teardown TEXT NOT NULL DEFAULT 'none'"
            " CHECK (teardown IN ('none','done','failed','skipped'))",
            "ALTER TABLE setup_reservations ADD COLUMN env_ready INTEGER NOT NULL DEFAULT 0"
            " CHECK (env_ready IN (0,1))",
            "ALTER TABLE setup_reservations ADD COLUMN results TEXT NOT NULL DEFAULT '[]'",
            "ALTER TABLE setup_reservations ADD COLUMN last_refusal TEXT",
            # A reservation made before this version has the default (`pending`) only because the
            # column is new: a create that finished (`active`, setup started) was a success, one
            # that did not (`creating`, `partial`) was cut off. Only rows still at the default are
            # touched; the migration runs once, in the transaction that adds the columns.
            "UPDATE setup_reservations SET setup_state = 'ok', env_ready = 1"
            " WHERE setup_state = 'pending' AND started = 1"
            " AND record_id IN (SELECT id FROM records WHERE state = 'active')",
            "UPDATE setup_reservations SET setup_state = 'interrupted'"
            " WHERE setup_state = 'pending'"
            " AND record_id IN (SELECT id FROM records WHERE state IN ('creating','partial'))",
        ),
    ),
)

# The format of every baseline wtctl records now; a record without a baseline_meta row is 1.
# 2: symlink targets are followed (#64, #68); 3: verified linked worktrees beneath the walked tree
# are skipped and recorded as ``linked-worktree`` items (#71).
# 4: the admin entry's ``info/sparse-checkout`` is an item when it exists (#31).
BASELINE_FORMAT = 4
SETUP_STATES = ("pending", "ok", "failed", "interrupted")
TEARDOWN_STATES = ("none", "done", "failed", "skipped")
LINKED_BASELINE_FORMAT = 3
LINKS_BASELINE_FORMAT = 2
LEGACY_BASELINE_FORMAT = 1

COLUMNS = (
    "id object_type owned state repo clone_path common_dir common_id admin_dir base_dir root_id "
    "path dir_id name branch created_branch base base_sha head_at_create ref source depth "
    "fetch_url remote reflog_start_ts reflog_start_sha baseline_digest bootstrap_state "
    "missing_since missing_seen created updated removed_at last_error"
).split()
_BOOL_COLUMNS = ("owned", "created_branch")
# What `transition` may set besides the state: everything except identity and bookkeeping.
_UPDATABLE = frozenset(COLUMNS) - {"id", "object_type", "state", "created", "updated", "removed_at"}

_HOLDER_GRAMMAR = labelmod._VALUE  # same characters; 1 to 64 checked below


# --- paths and ids --------------------------------------------------------------------------


def state_path() -> Path:
    """``${XDG_STATE_HOME:-~/.local/state}/wtctl/state.db`` (a relative XDG value is ignored)."""
    base = os.environ.get("XDG_STATE_HOME", "")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / ".local" / "state"
    return root / "wtctl" / "state.db"


def _random_id() -> str:
    """``wt-`` + 8 base32 characters (40 random bits)."""
    return "wt-" + base64.b32encode(secrets.token_bytes(5)).decode("ascii").lower()


def record_lease(record_id: str) -> str:
    return f"record:{record_id}"


def repo_lease(repo: str) -> str:
    return f"repo:{repo}"


def clone_lease(clone_path: str) -> str:
    return f"clone:{clone_path}"


class Conflict(Exception):
    """An insert violated a uniqueness rule; ``column`` is ``id``, ``path`` or ``name``."""

    def __init__(self, column: str, message: str) -> None:
        super().__init__(message)
        self.column = column


def _internal(message: str) -> WtctlError:
    return WtctlError("internal", message)


def _integrity_error(exc: sqlite3.IntegrityError) -> Exception:
    """Conflict for a uniqueness violation on path/name/id, else ValueError."""
    msg = str(exc)
    for column in ("path", "name", "id"):
        if f"records.{column}" in msg:
            return Conflict(column, f"record {column} already in use: {msg}")
    return ValueError(f"invalid record: {msg}")


def _not_found(record_id: str, row: sqlite3.Row | tuple[Any, ...] | None) -> WtctlError:
    """exit 10; for a tombstone the error carries ``details: {state, removed_at}``."""
    if row is not None and row[0] in TOMBSTONE_STATES:
        return WtctlError(
            "not_found",
            f"record {record_id} was already {row[0]}",
            details={"state": row[0], "removed_at": row[1]},
        )
    return WtctlError("not_found", f"no record {record_id}")


# --- opening --------------------------------------------------------------------------------


def _prepare_dir(d: Path) -> None:
    try:
        st = os.lstat(d)
    except FileNotFoundError:
        d.parent.mkdir(parents=True, exist_ok=True)
        try:
            d.mkdir(mode=0o700)
        except FileExistsError:
            pass  # a concurrent first open created it: fall through to the checks below
        else:
            os.chmod(d, 0o700)  # not subject to the umask
            return
        st = os.lstat(d)
    if stat.S_ISLNK(st.st_mode):
        raise _internal(f"refusing to use {d}: it is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        raise _internal(f"{d} is not a directory")
    if st.st_uid != os.geteuid():
        raise _internal(f"{d} is not owned by the current user")
    if stat.S_IMODE(st.st_mode) != 0o700:
        os.chmod(d, 0o700)


def _prepare_file(f: Path) -> None:
    try:
        fd = os.open(f, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise _internal(f"cannot open {f} (a symlink is refused): {exc.strerror}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
            raise _internal(f"{f} is not a regular file owned by the current user")
        if stat.S_IMODE(st.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _current_version(conn: sqlite3.Connection) -> int:
    try:
        row = conn.execute("SELECT max(version) FROM schema_version").fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return 0
        raise
    return int(row[0] or 0)


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, timeout=_BUSY_TIMEOUT)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@dataclass(frozen=True)
class ReservationRequest:
    """The setup values of a create, reserved in the transaction that inserts its record
    (docs/interface.md, Worktree setup, Values). ``draw`` is called inside that transaction with a
    function that says whether a value is reserved by any record of any repo, so what it picks
    cannot be taken by a concurrent create; what it raises aborts the insert (no record, no
    reservation). ``commands`` is stored as JSON; ``main_names`` are the names the main checkout's
    listed env files assign at create, the listed ones included (a script's environment drops
    them)."""

    repo: str
    path: str
    commands: Mapping[str, Any]
    main_names: Sequence[str]
    scripts: bool
    draw: Callable[[Callable[[str], bool]], Sequence[ReservedValue]]


class State:
    """An open ``state.db``. One instance per process and thread; leases heartbeat on their own."""

    def __init__(
        self,
        path: Path,
        gateway: Gateway,
        *,
        pid: int | None = None,
        sleep: Callable[[float], None] = time.sleep,
        heartbeat: bool = False,
    ) -> None:
        self.path = Path(path)
        self.gateway = gateway
        self.pid = os.getpid() if pid is None else pid
        self._sleep = sleep
        self._heartbeat = heartbeat
        self._start: str | None = None
        _prepare_dir(self.path.parent)
        _prepare_file(self.path)
        self._conn = _connect(self.path)
        try:
            self.schema_version = self._migrate()
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    # -- migrations -----------------------------------------------------------------------

    def _migrate(self) -> int:
        """Open sequence, retried on lock contention.

        SQLite skips the busy handler for some lock states (e.g. switching a fresh database
        to WAL while peers do the same), returning BUSY at once; so retry here until the
        ``_BUSY_TIMEOUT`` deadline, then report busy.
        """
        deadline = time.monotonic() + _BUSY_TIMEOUT
        while True:
            try:
                return self._migrate_once()
            except WtctlError as exc:
                if exc.code != "busy":
                    raise
                failure: Exception = exc
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) and "busy" not in str(exc):
                    raise
                failure = exc
            if time.monotonic() >= deadline:
                if isinstance(failure, WtctlError):
                    raise failure
                raise WtctlError("busy", "state.db is locked by another process") from failure
            time.sleep(0.01 + secrets.randbelow(40) / 1000)

    def _migrate_once(self) -> int:
        migrations = MIGRATIONS  # looked up late so tests can substitute
        latest = migrations[-1][0]
        conn = self._conn
        try:
            current = _current_version(conn)
            if current > latest:
                raise self._newer(current, latest)
            conn.execute("PRAGMA journal_mode = WAL")
            if current == latest:
                return current
            with self._txn():
                current = _current_version(conn)  # re-read under the write lock
                if current > latest:
                    raise self._newer(current, latest)
                for version, statements in migrations:
                    if version <= current:
                        continue
                    for sql in statements:
                        conn.execute(sql)
                    conn.execute("INSERT INTO schema_version(version) VALUES (?)", (version,))
                    current = version
            return current
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                raise WtctlError("busy", "state.db is locked by another process") from exc
            raise _internal(f"cannot use state database {self.path}: {exc}") from exc
        except sqlite3.DatabaseError as exc:
            raise _internal(f"cannot use state database {self.path}: {exc}") from exc

    def _newer(self, found: int, supported: int) -> WtctlError:
        return _internal(
            f"state database {self.path} has schema version {found}, newer than the "
            f"{supported} this wtctl supports; upgrade wtctl (the database was not changed)"
        )

    @contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        """One ``BEGIN IMMEDIATE`` transaction: commit on success, roll back on any exception."""
        try:
            self._conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc) or "busy" in str(exc):
                raise WtctlError("busy", "state.db is locked by another process") from exc
            raise
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    # -- time -----------------------------------------------------------------------------

    def _now(self) -> str:
        """UTC, fixed width (``YYYY-MM-DDTHH:MM:SS.mmmZ``) so the text sorts like the time."""
        return self.gateway.clock.now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    def timestamp_before(self, seconds: float) -> str:
        """The timestamp ``seconds`` ago, in the same fixed-width form (so a ``created``
        comparison is a text comparison). An age too large for a date is "the beginning of time":
        nothing is older than it."""
        try:
            then = self.gateway.clock.now() - dt.timedelta(seconds=seconds)
        except OverflowError:
            return "0000-01-01T00:00:00.000Z"
        if then.year < 1000:  # %Y is not zero padded there; nothing is older than year 1000
            return "0000-01-01T00:00:00.000Z"
        return then.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"

    # -- ids ------------------------------------------------------------------------------

    def allocate_id(self) -> str:
        """A fresh record id, burned for good (a vetoed create keeps its id)."""
        for _ in range(100):
            candidate = _random_id()
            try:
                self.reserve_id(candidate)
            except Conflict:
                continue
            return candidate
        raise _internal("could not allocate a unique record id")

    def reserve_id(self, record_id: str) -> None:
        """Burn a specific id (``allocate_id`` is the normal entry); Conflict if already used."""
        _check_id(record_id)
        with self._txn() as c:
            try:
                c.execute("INSERT INTO ids(id, allocated) VALUES (?, ?)", (record_id, self._now()))
            except sqlite3.IntegrityError as exc:
                raise Conflict("id", f"id {record_id} was already allocated") from exc

    def id_allocated(self, record_id: str) -> bool:
        return (
            self._conn.execute("SELECT 1 FROM ids WHERE id = ?", (record_id,)).fetchone()
            is not None
        )

    # -- records --------------------------------------------------------------------------

    def _build(self, row: sqlite3.Row) -> Record:
        rec: Record = {k: row[k] for k in row.keys()}  # noqa: SIM118 - sqlite3.Row
        for col in _BOOL_COLUMNS:
            if rec[col] is not None:
                rec[col] = bool(rec[col])
        rid = rec["id"]
        rec["labels"] = labelmod.render(self.label_rows(rid))
        rec["holders"] = sorted(
            r[0]
            for r in self._conn.execute("SELECT holder FROM holders WHERE record_id = ?", (rid,))
        )
        rec["sparse"] = self.sparse_dirs(rid)
        return rec

    def sparse_dirs(self, record_id: str) -> list[str] | None:
        """The cone directories of a sparse worktree, sorted; None when it is not sparse."""
        dirs = sorted(
            r[0]
            for r in self._conn.execute(
                "SELECT dir FROM sparse_dirs WHERE record_id = ?", (record_id,)
            )
        )
        return dirs or None

    def set_sparse(self, record_id: str, dirs: list[str]) -> None:
        with self._txn() as c:
            c.execute("DELETE FROM sparse_dirs WHERE record_id = ?", (record_id,))
            c.executemany(
                "INSERT INTO sparse_dirs(record_id, dir) VALUES (?, ?)",
                [(record_id, d) for d in dirs],
            )

    def label_rows(self, record_id: str) -> list[labelmod.Pair]:
        return [
            (r[0], r[1])
            for r in self._conn.execute(
                'SELECT "key", value FROM labels WHERE record_id = ?', (record_id,)
            )
        ]

    def get_record(self, record_id: str) -> Record | None:
        row = self._conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
        return None if row is None else self._build(row)

    def records(
        self,
        *,
        states: Collection[str] | None = None,
        include_tombstones: bool = False,
        repo: str | None = None,
        labels: Iterable[str] = (),
        object_type: str | None = None,
        created_before: str | None = None,
        newest_first: bool = False,
    ) -> list[Record]:
        """Records ordered by creation time then id (reversed with ``newest_first``).

        Live ones unless ``states`` or ``include_tombstones`` says otherwise. The filters AND
        together: ``repo`` is an exact repo id, each of ``labels`` (``key=value``, parsed by the
        label grammar, a usage error otherwise) must be one of the record's pairs, ``object_type``
        is ``worktree`` or ``throwaway`` and ``created_before`` is a ``created`` timestamp the
        record must be strictly older than (same fixed-width text form).
        """
        if states is not None:
            wanted = list(states)
            for s in wanted:
                _check_state(s)
        elif include_tombstones:
            wanted = list(STATES)
        else:
            wanted = list(LIVE_STATES)
        where = [f"state IN ({','.join('?' * len(wanted))})"]
        params: list[Any] = list(wanted)
        if repo is not None:
            where.append("repo = ?")
            params.append(repo)
        if object_type is not None:
            if object_type not in OBJECT_TYPES:
                raise ValueError(f"unknown object_type {object_type!r}")
            where.append("object_type = ?")
            params.append(object_type)
        if created_before is not None:
            where.append("created < ?")
            params.append(created_before)
        for key, value in sorted({labelmod.parse_label(x) for x in labels}):
            where.append(
                "EXISTS (SELECT 1 FROM labels l WHERE l.record_id = records.id "
                'AND l."key" = ? AND l.value = ?)'
            )
            params += [key, value]
        order = "created DESC, id DESC" if newest_first else "created, id"
        rows = self._conn.execute(
            f"SELECT * FROM records WHERE {' AND '.join(where)} ORDER BY {order}", params
        ).fetchall()
        return [self._build(r) for r in rows]

    def bootstrap_info(self, record_id: str) -> dict[str, Any]:
        """The record object's ``bootstrap`` member: state, the last run's steps in order, and
        the size of the bootstrap-created set."""
        row = self._conn.execute(
            "SELECT bootstrap_state FROM records WHERE id = ?", (record_id,)
        ).fetchone()
        if row is None:
            raise KeyError(record_id)
        runs = self._conn.execute(
            "SELECT MAX(run) FROM bootstrap_runs WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
        steps = []
        if runs is not None:
            for r in self._conn.execute(
                'SELECT argv_json, "exit", duration_ms, output_tail FROM bootstrap_runs '
                "WHERE record_id = ? AND run = ? AND step >= 0 ORDER BY step",
                (record_id, runs),
            ):
                steps.append(
                    {
                        "argv": json.loads(r[0]),
                        "exit": r[1],
                        "duration_ms": r[2] if r[2] is not None else 0,
                        "output_tail": r[3] if r[3] is not None else "",
                    }
                )
        count = self._conn.execute(
            "SELECT COUNT(*) FROM bootstrap_paths WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
        return {"state": row[0], "steps": steps, "created_paths_count": count}

    def insert_record(
        self,
        fields: dict[str, Any],
        *,
        labels: Iterable[str] = (),
        holders: Iterable[str] = (),
        baseline_items: Sequence[Mapping[str, Any]] | None = None,
        stash_ids: Iterable[str] = (),
        guard: Callable[[list[Record]], None] | None = None,
    ) -> Record:
        """Insert a record. ``baseline_items`` (as :meth:`transition` takes them) and ``stash_ids``
        are written in the same transaction, so a record never exists without the rows its
        ``baseline_digest`` and stash check rely on (``adopt``). ``guard`` is called with the live
        records read inside that transaction; what it raises aborts the insert, so a check on the
        live set is atomic with the insert."""
        with self._txn() as c:
            if guard is not None:
                guard(self.records())
            self._insert(c, fields, labels, holders)
            if baseline_items is not None:
                self._write_baseline(c, fields["id"], baseline_items)
            c.executemany(
                "INSERT INTO stash_ids(record_id, oid) VALUES (?, ?)",
                [(fields["id"], o) for o in sorted(set(stash_ids))],
            )
        got = self.get_record(fields["id"])
        assert got is not None
        return got

    def insert_record_leased(
        self,
        fields: dict[str, Any],
        *,
        labels: Iterable[str] = (),
        holders: Iterable[str] = (),
        ttl: float = LEASE_TTL,
        guard: Callable[[list[Record]], None] | None = None,
        reserve: ReservationRequest | None = None,
    ) -> tuple[Record, Lease]:
        """Insert a record and take its per-record lease in the same transaction (create).
        ``guard`` is called with the live records read inside that transaction, as in
        :meth:`insert_record`; what it raises aborts the insert and takes no lease. ``reserve``
        draws and stores the setup values in the same transaction (after the guard, so a refused
        create reserves nothing); a failure of the draw rolls everything back."""
        name = record_lease(fields["id"])
        with self._txn() as c:
            if guard is not None:
                guard(self.records())
            self._insert(c, fields, labels, holders)
            if reserve is not None:
                self._reserve(c, fields["id"], reserve)
            lease = self._insert_lease(c, name, ttl)
        lease._start_heartbeat()
        got = self.get_record(fields["id"])
        assert got is not None
        return got, lease

    def _reserve(self, c: sqlite3.Connection, record_id: str, req: ReservationRequest) -> None:
        def taken(value: str) -> bool:
            return (
                c.execute("SELECT 1 FROM setup_values WHERE value = ?", (value,)).fetchone()
                is not None
            )

        values = req.draw(taken)
        try:
            c.execute(
                "INSERT INTO setup_reservations(record_id, repo, path, commands, main_names,"
                " scripts, created) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    record_id,
                    req.repo,
                    req.path,
                    json.dumps(req.commands, sort_keys=True),
                    json.dumps(list(req.main_names)),
                    int(req.scripts),
                    self._now(),
                ),
            )
            c.executemany(
                "INSERT INTO setup_values(record_id, name, file, value) VALUES (?, ?, ?, ?)",
                [(record_id, v.name, v.file, v.value) for v in values],
            )
        except sqlite3.IntegrityError as exc:  # the draw checked under this lock: a bug if it hits
            raise _internal(f"setup reservation of {record_id} was refused: {exc}") from exc

    def reservation(self, record_id: str) -> dict[str, Any] | None:
        """The reservation of a record: ``repo``, ``path``, ``commands``, ``main_names``,
        ``scripts``, ``started`` and ``values`` (``[{name, file, value}]`` in name order); None
        when it has none (not opted in, or released)."""
        row = self._conn.execute(
            "SELECT * FROM setup_reservations WHERE record_id = ?", (record_id,)
        ).fetchone()
        if row is None:
            return None
        values = self._conn.execute(
            "SELECT name, file, value FROM setup_values WHERE record_id = ? ORDER BY name",
            (record_id,),
        ).fetchall()
        return {
            "repo": row["repo"],
            "path": row["path"],
            "commands": json.loads(row["commands"]),
            "main_names": json.loads(row["main_names"]),
            "scripts": bool(row["scripts"]),
            "started": bool(row["started"]),
            "setup_state": row["setup_state"],
            "teardown": row["teardown"],
            "env_ready": bool(row["env_ready"]),
            "results": json.loads(row["results"]),
            "last_refusal": row["last_refusal"],
            "values": [dict(v) for v in values],
        }

    def reserved_value(self, value: str) -> bool:
        """Whether any reservation holds ``value``."""
        return (
            self._conn.execute("SELECT 1 FROM setup_values WHERE value = ?", (value,)).fetchone()
            is not None
        )

    def mark_setup_started(self, record_id: str) -> bool:
        """Mark setup started: call immediately before the first script runs or the first env
        file is written, whichever comes first. Idempotent; False when there is no reservation."""
        # called before the first env file is written (#129) and before a script runs (#130)
        with self._txn() as c:
            cur = c.execute(
                "UPDATE setup_reservations SET started = 1 WHERE record_id = ?", (record_id,)
            )
            return cur.rowcount == 1

    def set_setup_state(self, record_id: str, state: str, *, only_from: Sequence[str] = ()) -> bool:
        """Set the setup state (``pending``, ``ok``, ``failed`` or ``interrupted``) of a record's
        reservation. With ``only_from`` the change is a compare-and-set on the current state, so a
        ``failed`` is never turned back into ``ok``. False when nothing changed."""
        if state not in SETUP_STATES:
            raise ValueError(f"unknown setup state {state!r}")
        sql = "UPDATE setup_reservations SET setup_state = ? WHERE record_id = ?"
        args: list[Any] = [state, record_id]
        if only_from:
            sql += f" AND setup_state IN ({','.join('?' * len(only_from))})"
            args += list(only_from)
        with self._txn() as c:
            return c.execute(sql, args).rowcount == 1

    def mark_env_ready(self, record_id: str) -> bool:
        """Every env file of the record was written (setup is *env-ready*)."""
        with self._txn() as c:
            cur = c.execute(
                "UPDATE setup_reservations SET env_ready = 1 WHERE record_id = ?", (record_id,)
            )
            return cur.rowcount == 1

    def set_teardown(
        self, record_id: str, state: str, results: Sequence[Mapping[str, Any]] = ()
    ) -> bool:
        """Store what the teardown did (``done``, ``failed``, ``skipped``) and the results of the
        events it ran. False when the record has no reservation."""
        if state not in TEARDOWN_STATES:
            raise ValueError(f"unknown teardown state {state!r}")
        with self._txn() as c:
            cur = c.execute(
                "UPDATE setup_reservations SET teardown = ?, results = ? WHERE record_id = ?",
                (state, json.dumps(list(results), sort_keys=True), record_id),
            )
            return cur.rowcount == 1

    def add_result(self, record_id: str, result: Mapping[str, Any]) -> bool:
        """Keep ``result`` (a ``setup_result`` object) as the last run of its event, beside the
        others, in one transaction. False when the record has no reservation."""
        with self._txn() as c:
            row = c.execute(
                "SELECT results FROM setup_reservations WHERE record_id = ?", (record_id,)
            ).fetchone()
            if row is None:
                return False
            by_event = {r["event"]: r for r in json.loads(row["results"])}
            by_event[result["event"]] = dict(result)
            ordered = [by_event[k] for k in sorted(by_event)]
            c.execute(
                "UPDATE setup_reservations SET results = ? WHERE record_id = ?",
                (json.dumps(ordered, sort_keys=True), record_id),
            )
            return True

    def set_commands(self, record_id: str, commands: Mapping[str, Any]) -> bool:
        """Replace the stored teardown commands of a reservation (``remove`` does this, from the
        current declaration of a usable worktree, right before ``pre-remove``). False when the
        record has no reservation."""
        with self._txn() as c:
            cur = c.execute(
                "UPDATE setup_reservations SET commands = ? WHERE record_id = ?",
                (json.dumps(dict(commands), sort_keys=True), record_id),
            )
            return cur.rowcount == 1

    def set_last_refusal(self, record_id: str, reason: str | None) -> bool:
        """Store the refusal that stopped a removal after ``pre-remove`` ran (None clears it).
        False when the record has no reservation."""
        with self._txn() as c:
            cur = c.execute(
                "UPDATE setup_reservations SET last_refusal = ? WHERE record_id = ?",
                (reason, record_id),
            )
            return cur.rowcount == 1

    def release_reservation(self, record_id: str) -> bool:
        """Drop a reservation whatever its state (the values become free). Only after a teardown
        that succeeded, for a record whose scripts are disabled, or by a human
        (:meth:`release_unlive`). True when a row was deleted."""
        with self._txn() as c:
            cur = c.execute("DELETE FROM setup_reservations WHERE record_id = ?", (record_id,))
            return cur.rowcount == 1

    def release_unlive(self, record_id: str) -> tuple[str, dict[str, Any] | None]:
        """What ``release`` does, in one transaction: drop the reservation unless a live record
        holds it, so a creator or a remover racing the release cannot be missed. Returns
        ``("released", reservation)`` (the row as it was), ``("live", None)`` when a live record
        of that id exists, or ``("none", None)`` when there is no reservation."""
        with self._txn() as c:
            row = c.execute("SELECT state FROM records WHERE id = ?", (record_id,)).fetchone()
            if row is not None and row["state"] in LIVE_STATES:
                return "live", None
            held = self.reservation(record_id)
            if held is None:
                return "none", None
            c.execute("DELETE FROM setup_reservations WHERE record_id = ?", (record_id,))
            return "released", held

    def reservations_not_live(self) -> list[tuple[str, dict[str, Any]]]:
        """Every reservation whose record is not live (a tombstone, or no row any more), by id."""
        marks = ",".join("?" for _ in LIVE_STATES)
        rows = self._conn.execute(
            "SELECT r.record_id FROM setup_reservations r "
            "LEFT JOIN records o ON o.id = r.record_id "
            f"WHERE o.id IS NULL OR o.state NOT IN ({marks}) ORDER BY r.record_id",
            LIVE_STATES,
        ).fetchall()
        out: list[tuple[str, dict[str, Any]]] = []
        for r in rows:
            held = self.reservation(r["record_id"])
            if held is not None:
                out.append((r["record_id"], held))
        return out

    def release_unstarted(self, record_id: str) -> bool:
        """Drop the reservation of a record whose setup never started (nothing can be using the
        values); a started one is kept. True when a row was deleted."""
        with self._txn() as c:
            cur = c.execute(
                "DELETE FROM setup_reservations WHERE record_id = ? AND started = 0", (record_id,)
            )
            return cur.rowcount == 1

    def _insert(
        self,
        c: sqlite3.Connection,
        fields: dict[str, Any],
        labels: Iterable[str],
        holders: Iterable[str],
    ) -> None:
        unknown = set(fields) - set(COLUMNS)
        if unknown:
            raise ValueError(f"unknown record fields: {sorted(unknown)}")
        for required in ("id", "object_type", "state", "repo", "path"):
            if fields.get(required) is None:
                raise ValueError(f"record field {required!r} is required")
        _check_id(fields["id"])
        _check_state(fields["state"])
        if fields["object_type"] not in OBJECT_TYPES:
            raise ValueError(f"unknown object_type {fields['object_type']!r}")
        if not self.id_allocated(fields["id"]):
            raise ValueError(f"id {fields['id']} was not allocated (use allocate_id first)")
        pairs = labelmod.merge_labels((), labels)
        hs = set(holders)
        if hs and fields["object_type"] == "throwaway":
            raise ValueError("a throwaway has no holders")
        for h in hs:
            _check_holder(h)
        now = self._now()
        row = {"bootstrap_state": "none", **fields}
        row.setdefault("created", now)
        row.setdefault("updated", row["created"])
        if row["state"] in TOMBSTONE_STATES:
            row.setdefault("removed_at", now)
        for col in _BOOL_COLUMNS:
            if row.get(col) is not None:
                row[col] = int(bool(row[col]))
        cols = list(row)
        try:
            c.execute(
                f"INSERT INTO records({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                [row[k] for k in cols],
            )
        except sqlite3.IntegrityError as exc:
            raise _integrity_error(exc) from exc
        c.executemany(
            'INSERT INTO labels(record_id, "key", value) VALUES (?, ?, ?)',
            [(row["id"], k, v) for k, v in pairs],
        )
        c.executemany(
            "INSERT INTO holders(record_id, holder) VALUES (?, ?)", [(row["id"], h) for h in hs]
        )

    def transition(
        self,
        record_id: str,
        expected: str | Collection[str],
        new: str,
        **updates: Any,
    ) -> Record:
        """Compare-and-set: move a live record from one of ``expected`` states to ``new``.

        ``updates`` sets further columns in the same statement. ``baseline_items`` among them
        (dicts with ``cls path key type sha256 anchor_id``) is not a column: it replaces the
        record's baseline rows in the same transaction, so the rows and ``baseline_digest`` never
        disagree. Two more non-columns share that transaction (``baseline accept`` writes the
        record, its anchor and its clone's identity together or not at all): ``rerecord_anchor``
        (``(path, dev_ino)``, as :meth:`rerecord_anchor`) and ``rebind_clone`` (``(repo,
        common_dir, common_id)``: that repo's ``clones`` row gets the new ``common_id`` only when
        its ``common_dir`` is the given one, so another clone's row is never touched). A lost
        race raises ``busy`` (exit 12), or ``not_found`` (exit 10, with ``details``) when the
        record became a tombstone or does not exist; nothing is changed.
        """
        baseline_items: Sequence[Mapping[str, Any]] | None = updates.pop("baseline_items", None)
        baseline_format: int = updates.pop("baseline_format", BASELINE_FORMAT)
        anchor: tuple[str, str] | None = updates.pop("rerecord_anchor", None)
        clone: tuple[str, str, str] | None = updates.pop("rebind_clone", None)
        moved: tuple[str, str, str, str, str] | None = updates.pop("move_clone", None)
        stash: Iterable[str] | None = updates.pop("stash_ids", None)
        clear_sets: bool = bool(updates.pop("clear_bootstrap_sets", False))
        setup_state: str | None = updates.pop("setup_state_if_pending", None)
        if setup_state is not None and setup_state not in SETUP_STATES:
            raise ValueError(f"unknown setup state {setup_state!r}")
        exp = [expected] if isinstance(expected, str) else list(expected)
        for s in exp:
            _check_state(s)
            if s in TOMBSTONE_STATES:
                raise ValueError("tombstones are final: they cannot be an expected state")
        _check_state(new)
        bad = set(updates) - _UPDATABLE
        if bad:
            raise ValueError(f"cannot update record fields: {sorted(bad)}")
        now = self._now()
        sets = {"state": new, "updated": now, **updates}
        if new in TOMBSTONE_STATES:
            sets["removed_at"] = now
        for col in _BOOL_COLUMNS:
            if sets.get(col) is not None:
                sets[col] = int(bool(sets[col]))
        assign = ", ".join(f"{k} = ?" for k in sets)
        marks = ",".join("?" * len(exp))
        with self._txn() as c:
            try:
                cur = c.execute(
                    f"UPDATE records SET {assign} WHERE id = ? AND state IN ({marks})",
                    [*sets.values(), record_id, *exp],
                )
            except sqlite3.IntegrityError as exc:
                raise _integrity_error(exc) from exc
            if cur.rowcount == 0:
                row = c.execute(
                    "SELECT state, removed_at FROM records WHERE id = ?", (record_id,)
                ).fetchone()
                if row is None or row[0] in TOMBSTONE_STATES:
                    raise _not_found(record_id, row)
                raise WtctlError(
                    "busy",
                    f"record {record_id} is {row[0]}, not {'/'.join(exp)}: "
                    "another command changed it first",
                )
            if baseline_items is not None:
                self._write_baseline(c, record_id, baseline_items, baseline_format)
            if anchor is not None:
                self._write_anchor(c, *anchor)
            if clone is not None:
                self._rebind_clone(c, *clone)
            if moved is not None:
                self._move_clone(c, *moved)
            if stash is not None:
                self._write_stash_ids(c, record_id, stash)
            if clear_sets:
                self._clear_bootstrap_sets(c, record_id)
            if setup_state is not None:
                c.execute(
                    "UPDATE setup_reservations SET setup_state = ? "
                    "WHERE record_id = ? AND setup_state = 'pending'",
                    (setup_state, record_id),
                )
        got = self.get_record(record_id)
        assert got is not None
        return got

    # -- baseline (docs/interface.md, Baseline) --------------------------------------------

    @staticmethod
    def _write_baseline(
        c: sqlite3.Connection,
        record_id: str,
        items: Sequence[Mapping[str, Any]],
        fmt: int = BASELINE_FORMAT,
    ) -> None:
        c.execute("DELETE FROM baseline_items WHERE record_id = ?", (record_id,))
        c.execute(
            "INSERT OR REPLACE INTO baseline_meta(record_id, format) VALUES (?, ?)",
            (record_id, fmt),
        )
        c.executemany(
            'INSERT INTO baseline_items(record_id, path, "key", kind, class, digest, anchor_id) '
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (record_id, i["path"], i["key"], i["type"], i["cls"], i["sha256"], i["anchor_id"])
                for i in items
            ],
        )

    def baseline_format(self, record_id: str) -> int:
        """The format the record's baseline was recorded in (1 when nothing says otherwise)."""
        row = self._conn.execute(
            "SELECT format FROM baseline_meta WHERE record_id = ?", (record_id,)
        ).fetchone()
        return LEGACY_BASELINE_FORMAT if row is None else int(row[0])

    def baseline_items(self, record_id: str) -> list[dict[str, Any]]:
        """The recorded baseline rows as ``cls path key type sha256 anchor_id`` dicts."""
        return [
            {
                "cls": r[0],
                "path": r[1],
                "key": r[2],
                "type": r[3],
                "sha256": r[4],
                "anchor_id": r[5],
            }
            for r in self._conn.execute(
                'SELECT class, path, "key", kind, digest, anchor_id FROM baseline_items '
                'WHERE record_id = ? ORDER BY class, path, "key"',
                (record_id,),
            )
        ]

    # -- bootstrap (docs/interface.md, Bootstrap) ------------------------------------------

    def record_bootstrap(
        self,
        record_id: str,
        *,
        expected: str | Collection[str],
        state: str,
        steps: Sequence[dict[str, Any]],
        paths: Iterable[tuple[str, str, str | None]],
        nested: Iterable[str],
    ) -> Record:
        """Store one bootstrap run in a single transaction: its steps (a new run number), the
        paths it created (``(path, kind, digest)``: ``untracked`` with the SHA-256 of its content,
        ``ignored_file`` or ``ignored_dir`` with none; an existing path gets the newest values),
        the ``.git`` entries inside its directories, and the record's ``bootstrap_state``.

        A compare-and-set on the record's state like ``transition`` (a lost race raises ``busy``
        and stores nothing). The sets only grow; the steps shown are those of the last run.
        """
        if state not in BOOTSTRAP_STATES:
            raise ValueError(f"unknown bootstrap state {state!r}")
        rows = list(paths)
        for path, kind, _digest in rows:
            if kind not in BOOTSTRAP_PATH_KINDS:
                raise ValueError(f"unknown bootstrap path kind {kind!r}")
            _check_text(path)
        nested_rows = list(nested)
        for path in nested_rows:
            _check_text(path)
        exp = [expected] if isinstance(expected, str) else list(expected)
        for s in exp:
            _check_state(s)
        marks = ",".join("?" * len(exp))
        now = self._now()
        with self._txn() as c:
            cur = c.execute(
                f"UPDATE records SET bootstrap_state = ?, updated = ? "
                f"WHERE id = ? AND state IN ({marks})",
                [state, now, record_id, *exp],
            )
            if cur.rowcount == 0:
                row = c.execute(
                    "SELECT state, removed_at FROM records WHERE id = ?", (record_id,)
                ).fetchone()
                if row is None or row[0] in TOMBSTONE_STATES:
                    raise _not_found(record_id, row)
                raise WtctlError(
                    "busy",
                    f"record {record_id} is {row[0]}, not {'/'.join(exp)}: "
                    "another command changed it first",
                )
            run = (
                c.execute(
                    "SELECT COALESCE(MAX(run), 0) FROM bootstrap_runs WHERE record_id = ?",
                    (record_id,),
                ).fetchone()[0]
                + 1
            )
            c.executemany(
                'INSERT INTO bootstrap_runs(record_id, run, step, argv_json, "exit", '
                "duration_ms, output_tail, started) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        record_id,
                        run,
                        i,
                        json.dumps(st["argv"]),
                        st["exit"],
                        st["duration_ms"],
                        st["output_tail"],
                        now,
                    )
                    for i, st in enumerate(steps)
                ],
            )
            # A marker row (step -1) carries the run number, so a run without steps still
            # supersedes the steps of the previous run.
            c.execute(
                'INSERT INTO bootstrap_runs(record_id, run, step, argv_json, "exit", '
                "duration_ms, output_tail, started) VALUES (?, ?, ?, '[]', NULL, NULL, NULL, ?)",
                (record_id, run, _RUN_MARKER, now),
            )
            c.executemany(
                "INSERT OR REPLACE INTO bootstrap_paths(record_id, path, kind, digest) "
                "VALUES (?, ?, ?, ?)",
                [(record_id, p, k, d) for p, k, d in rows],
            )
            c.executemany(
                "INSERT OR IGNORE INTO bootstrap_nested(record_id, path) VALUES (?, ?)",
                [(record_id, p) for p in nested_rows],
            )
        got = self.get_record(record_id)
        assert got is not None
        return got

    def set_bootstrap_state(self, record_id: str, state: str, *, expected: str) -> Record:
        """Set ``bootstrap_state`` alone (an interrupted run), a compare-and-set on the state."""
        if state not in BOOTSTRAP_STATES:
            raise ValueError(f"unknown bootstrap state {state!r}")
        return self.transition(record_id, expected, expected, bootstrap_state=state)

    def bootstrap_paths(self, record_id: str) -> list[tuple[str, str, str | None]]:
        """The bootstrap-created set: ``(path, kind, digest)``, sorted by path."""
        return [
            (r[0], r[1], r[2])
            for r in self._conn.execute(
                "SELECT path, kind, digest FROM bootstrap_paths WHERE record_id = ? ORDER BY path",
                (record_id,),
            )
        ]

    def bootstrap_nested(self, record_id: str) -> list[str]:
        return [
            r[0]
            for r in self._conn.execute(
                "SELECT path FROM bootstrap_nested WHERE record_id = ? ORDER BY path", (record_id,)
            )
        ]

    def bootstrap_summary(self, record_id: str) -> dict[str, Any]:
        """The record's ``bootstrap`` object: state, the steps of the last run, set size."""
        row = self._conn.execute(
            "SELECT bootstrap_state FROM records WHERE id = ?", (record_id,)
        ).fetchone()
        if row is None:
            raise _not_found(record_id, None)
        last = self._conn.execute(
            "SELECT MAX(run) FROM bootstrap_runs WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
        steps: list[dict[str, Any]] = []
        if last is not None:
            for r in self._conn.execute(
                'SELECT argv_json, "exit", duration_ms, output_tail FROM bootstrap_runs '
                "WHERE record_id = ? AND run = ? AND step >= 0 ORDER BY step",
                (record_id, last),
            ):
                steps.append(
                    {
                        "argv": json.loads(r[0]),
                        "exit": r[1],
                        "duration_ms": r[2],
                        "output_tail": r[3] or "",
                    }
                )
        count = self._conn.execute(
            "SELECT COUNT(*) FROM bootstrap_paths WHERE record_id = ?", (record_id,)
        ).fetchone()[0]
        return {"state": row[0], "steps": steps, "created_paths_count": count}

    def delete_record(
        self, record_id: str, *, expected: str, release_unstarted: bool = False
    ) -> bool:
        """Delete a record still in state ``expected`` (a compare-and-set); False if it is not.

        With ``release_unstarted`` the record's reservation is dropped in the same transaction when
        the delete happened and setup never started (a started one is kept for teardown).

        Only a ``creating`` record that never became real is deleted (a failed create); its
        children go with it and its id stays burned.
        """
        _check_state(expected)
        with self._txn() as c:
            cur = c.execute("DELETE FROM records WHERE id = ? AND state = ?", (record_id, expected))
            deleted = cur.rowcount == 1
            if deleted and release_unstarted:
                c.execute(
                    "DELETE FROM setup_reservations WHERE record_id = ? AND started = 0",
                    (record_id,),
                )
            return deleted

    def clear_bootstrap_sets(self, record_id: str, *, expected: str) -> None:
        """Empty the bootstrap-created sets of a record still in state ``expected`` (a
        reclaimed create: nothing a half-finished bootstrap made is exempt from the checks)."""
        _check_state(expected)
        with self._txn() as c:
            row = c.execute("SELECT state FROM records WHERE id = ?", (record_id,)).fetchone()
            if row is None or row[0] != expected:
                raise WtctlError("busy", f"record {record_id} is not {expected}")
            self._clear_bootstrap_sets(c, record_id)

    @staticmethod
    def _clear_bootstrap_sets(c: sqlite3.Connection, record_id: str) -> None:
        for table in ("bootstrap_paths", "bootstrap_nested"):
            c.execute(f"DELETE FROM {table} WHERE record_id = ?", (record_id,))

    def unclaim_creating(self, record_id: str, *, admin_dir: str, dir_id: str | None) -> bool:
        """Undo a reclaim's claim on a ``creating`` record, only if the record still holds the
        ``admin_dir`` and ``dir_id`` that call wrote (compare-and-set), so a concurrent adopter's
        values are never wiped. Returns whether it reset anything."""
        with self._txn() as c:
            cur = c.execute(
                "UPDATE records SET admin_dir = NULL, dir_id = NULL, head_at_create = NULL, "
                "updated = ? WHERE id = ? AND state = 'creating' AND admin_dir = ? "
                "AND dir_id IS ?",
                (self._now(), record_id, admin_dir, dir_id),
            )
            return cur.rowcount > 0

    def expired_tombstones(self, cutoff: str) -> list[Record]:
        """Tombstones whose ``removed_at`` is strictly before ``cutoff`` (a state timestamp)."""
        rows = self._conn.execute(
            f"SELECT * FROM records WHERE state IN {_TOMB} AND removed_at IS NOT NULL "
            "AND removed_at < ? ORDER BY removed_at, id",
            (cutoff,),
        ).fetchall()
        return [self._build(r) for r in rows]

    def delete_tombstone(self, record_id: str, *, cutoff: str) -> bool:
        """Delete a tombstone older than ``cutoff`` with its children; its id stays burned."""
        with self._txn() as c:
            cur = c.execute(
                f"DELETE FROM records WHERE id = ? AND state IN {_TOMB} "
                "AND removed_at IS NOT NULL AND removed_at < ?",
                (record_id, cutoff),
            )
            return cur.rowcount == 1

    def clone_paths(self) -> list[str]:
        """The path of every ``clones`` row."""
        return [r[0] for r in self._conn.execute("SELECT path FROM clones WHERE path IS NOT NULL")]

    def mirror_paths(self) -> set[str]:
        """Every ``mirror_path`` some clone row names."""
        rows = self._conn.execute("SELECT mirror_path FROM clones WHERE mirror_path IS NOT NULL")
        return {r[0] for r in rows}

    def live_records_for_repo(self, repo: str) -> list[Record]:
        """Live records of one repo id, oldest first."""
        return [r for r in self.records() if r["repo"] == repo]

    def preview_id(self) -> str:
        """An id that looks like a real one but is not allocated (dry runs)."""
        return _random_id()

    def timestamp(self) -> str:
        """Now, in the fixed-width format of every state timestamp."""
        return self._now()

    def set_stash_ids(self, record_id: str, oids: Iterable[str]) -> None:
        """Replace the stash entry ids recorded for a record."""
        with self._txn() as c:
            self._write_stash_ids(c, record_id, oids)

    @staticmethod
    def _write_stash_ids(c: sqlite3.Connection, record_id: str, oids: Iterable[str]) -> None:
        c.execute("DELETE FROM stash_ids WHERE record_id = ?", (record_id,))
        c.executemany(
            "INSERT INTO stash_ids(record_id, oid) VALUES (?, ?)",
            [(record_id, o) for o in sorted(set(oids))],
        )

    def stash_ids(self, record_id: str) -> list[str]:
        rows = self._conn.execute(
            "SELECT oid FROM stash_ids WHERE record_id = ? ORDER BY oid", (record_id,)
        )
        return [r[0] for r in rows]

    # -- anchors --------------------------------------------------------------------------

    def anchor_identity(self, path: str) -> str | None:
        """The recorded ``<st_dev>:<st_ino>`` of an anchor directory (a worktree root), if any."""
        row = self._conn.execute("SELECT dev_ino FROM anchors WHERE path = ?", (path,)).fetchone()
        return None if row is None else str(row[0])

    def record_anchor(self, path: str, dev_ino: str) -> str:
        """Record an anchor's identity on first use and return the stored one.

        A recorded identity is never replaced here (trust on first use; docs/interface.md, Mount
        points): the caller compares the result with what it opened.
        """
        if not re.fullmatch(r"[0-9]+:[0-9]+", dev_ino):
            raise ValueError(f"invalid anchor identity {dev_ino!r}")
        with self._txn() as c:
            c.execute(
                "INSERT OR IGNORE INTO anchors(path, dev_ino, recorded_at) VALUES (?, ?, ?)",
                (path, dev_ino, self._now()),
            )
            row = c.execute("SELECT dev_ino FROM anchors WHERE path = ?", (path,)).fetchone()
        return str(row[0])

    def rerecord_anchor(self, path: str, dev_ino: str) -> None:
        """Replace an anchor's recorded identity: only a human ``baseline accept`` calls this."""
        with self._txn() as c:
            self._write_anchor(c, path, dev_ino)

    def _write_anchor(self, c: sqlite3.Connection, path: str, dev_ino: str) -> None:
        if not re.fullmatch(r"[0-9]+:[0-9]+", dev_ino):
            raise ValueError(f"invalid anchor identity {dev_ino!r}")
        c.execute(
            "INSERT INTO anchors(path, dev_ino, recorded_at) VALUES (?, ?, ?) "
            "ON CONFLICT(path) DO UPDATE SET dev_ino = excluded.dev_ino, "
            "recorded_at = excluded.recorded_at",
            (path, dev_ino, self._now()),
        )

    def _move_clone(
        self,
        c: sqlite3.Connection,
        repo: str,
        old_common_dir: str,
        path: str,
        common_dir: str,
        common_id: str,
    ) -> None:
        """Point the repo's ``clones`` row at a moved clone, only while it still names the old
        one; the mirror path is derived anew by the next refresh (the old mirror is orphaned)."""
        c.execute(
            "UPDATE clones SET path = ?, common_dir = ?, common_id = ?, mirror_path = NULL, "
            "verified_at = ? WHERE repo = ? AND common_dir = ?",
            (path, common_dir, common_id, self._now(), repo, old_common_dir),
        )

    def _rebind_clone(
        self, c: sqlite3.Connection, repo: str, common_dir: str, common_id: str
    ) -> None:
        c.execute(
            "UPDATE clones SET common_id = ?, verified_at = ? WHERE repo = ? AND common_dir = ?",
            (common_id, self._now(), repo, common_dir),
        )

    # -- addressing -----------------------------------------------------------------------

    def resolve(self, selector: str, *, allow_tombstone: bool = False) -> Record:
        """The record named by an id, an id prefix (4 to 8 characters after ``wt-``) or an
        absolute path (docs/interface.md, Addressing a record).

        Usage error (2) for a short prefix, a relative path or anything else malformed; not found
        (10) for no match; ambiguous (21) with ``candidates`` for several. Prefixes and paths
        never match tombstones; a full id does, but only returns it with ``allow_tombstone``
        (otherwise exit 10 with ``details: {state, removed_at}``).

        A relative selector made only of letters and digits is read as an id or prefix, so one
        that cannot be an id (outside ``a-z2-7``) is not found (10), not a usage error. A relative
        path that happens to look like an id prefix is taken as the prefix.
        """
        if selector.startswith("/"):
            return self._resolve_path(selector)
        body = selector[3:] if selector.startswith("wt-") else selector
        if not (1 <= len(body) <= 8 and body.isascii() and body.isalnum()):
            raise UsageError(f"{selector!r} is neither a record id (prefix) nor an absolute path")
        if len(body) < 4:
            raise UsageError(f"an id prefix needs at least 4 characters after wt-: {selector!r}")
        if not all(ch in _ID_ALPHABET for ch in body):
            raise WtctlError(
                "not_found", f"no record matches {selector!r} (expected an id or an absolute path)"
            )
        if len(body) == 8:
            full = "wt-" + body
            row = self._conn.execute("SELECT * FROM records WHERE id = ?", (full,)).fetchone()
            if row is None:
                raise WtctlError("not_found", f"no record {full}")
            if row["state"] in TOMBSTONE_STATES and not allow_tombstone:
                raise _not_found(full, (row["state"], row["removed_at"]))
            return self._build(row)
        rows = self._conn.execute(
            "SELECT * FROM records WHERE substr(id, 4, ?) = ? AND state IN "
            f"({','.join('?' * len(LIVE_STATES))}) ORDER BY id",
            (len(body), body, *LIVE_STATES),
        ).fetchall()
        if not rows:
            raise WtctlError("not_found", f"no record matches {selector!r}")
        if len(rows) > 1:
            raise WtctlError(
                "ambiguous",
                f"{selector!r} matches {len(rows)} records",
                candidates=[{"id": r["id"], "path": r["path"]} for r in rows],
            )
        return self._build(rows[0])

    def _resolve_path(self, path: str) -> Record:
        try:
            real = os.path.realpath(path)
        except ValueError as exc:
            raise UsageError(f"invalid path: {exc}") from exc
        try:
            row = self._conn.execute(
                "SELECT * FROM records WHERE path = ? AND state IN "
                f"({','.join('?' * len(LIVE_STATES))})",
                (real, *LIVE_STATES),
            ).fetchone()
        except UnicodeEncodeError:  # not representable as text, so no record can hold it
            row = None
        if row is None:
            raise WtctlError("not_found", f"no record for path {path}")
        return self._build(row)

    # -- holders --------------------------------------------------------------------------

    def _live_row(self, c: sqlite3.Connection, record_id: str) -> sqlite3.Row:
        """The record's row; ``not_found`` (exit 10, with ``details`` for a tombstone) if it is
        missing or final."""
        row = c.execute(
            "SELECT state, removed_at, owned, object_type FROM records WHERE id = ?", (record_id,)
        ).fetchone()
        if row is None or row["state"] in TOMBSTONE_STATES:
            raise _not_found(record_id, row)
        return row

    def add_holder(self, record_id: str, holder: str, *, expected: str) -> Record:
        """Add ``holder`` (a set: adding it twice is one holder) to a worktree record that is in
        state ``expected``, in one transaction (a compare-and-set on the state: a lost race is
        ``busy``, a tombstone ``not_found``)."""
        _check_holder(holder)
        _check_state(expected)
        with self._txn() as c:
            row = self._live_row(c, record_id)
            if row["state"] != expected:
                raise WtctlError(
                    "busy",
                    f"record {record_id} is {row['state']}, not {expected}: "
                    "another command changed it first",
                )
            if row["object_type"] != "worktree":
                raise ValueError("a throwaway has no holders")
            cur = c.execute(
                "INSERT OR IGNORE INTO holders(record_id, holder) VALUES (?, ?)",
                (record_id, holder),
            )
            if cur.rowcount:
                c.execute("UPDATE records SET updated = ? WHERE id = ?", (self._now(), record_id))
        got = self.get_record(record_id)
        assert got is not None
        return got

    def remove_holder(self, record_id: str, holder: str) -> tuple[Record, bool, bool]:
        """Remove ``holder`` from a live worktree record: ``(record, removed, forgotten)``.

        ``removed`` is whether it was a holder. When this call removed the last holder of an
        adopted record (``owned`` false) the record becomes ``forgotten`` in the same transaction;
        an owned record is never forgotten this way, and a call that removed nothing never
        forgets anything (a holderless adopted record stays). A tombstone is ``not_found``.
        """
        _check_holder(holder)
        with self._txn() as c:
            row = self._live_row(c, record_id)
            if row["object_type"] != "worktree":
                raise ValueError("a throwaway has no holders")
            cur = c.execute(
                "DELETE FROM holders WHERE record_id = ? AND holder = ?", (record_id, holder)
            )
            removed = cur.rowcount == 1
            forgotten = False
            if removed:
                now = self._now()
                left = c.execute(
                    "SELECT count(*) FROM holders WHERE record_id = ?", (record_id,)
                ).fetchone()[0]
                if left == 0 and not row["owned"]:
                    c.execute(
                        "UPDATE records SET state = 'forgotten', updated = ?, removed_at = ? "
                        "WHERE id = ?",
                        (now, now, record_id),
                    )
                    forgotten = True
                else:
                    c.execute("UPDATE records SET updated = ? WHERE id = ?", (now, record_id))
        got = self.get_record(record_id)
        assert got is not None
        return got, removed, forgotten

    # -- labels ---------------------------------------------------------------------------

    def _require_live(self, c: sqlite3.Connection, record_id: str) -> None:
        row = c.execute(
            "SELECT state, removed_at FROM records WHERE id = ?", (record_id,)
        ).fetchone()
        if row is None or row[0] in TOMBSTONE_STATES:
            raise _not_found(record_id, row)

    def add_labels(self, record_id: str, additions: Iterable[str]) -> list[str]:
        """Add ``key=value`` pairs (identical pairs are a no-op; at most 32 in all). Returns the
        record's labels, sorted. All or nothing."""
        with self._txn() as c:
            self._require_live(c, record_id)
            current = self.label_rows(record_id)
            merged = labelmod.merge_labels(current, additions)
            added = merged - set(current)
            c.executemany(
                'INSERT INTO labels(record_id, "key", value) VALUES (?, ?, ?)',
                [(record_id, k, v) for k, v in added],
            )
            if added:
                c.execute("UPDATE records SET updated = ? WHERE id = ?", (self._now(), record_id))
            return labelmod.render(merged)

    def remove_labels(self, record_id: str, removals: Iterable[str]) -> list[str]:
        with self._txn() as c:
            self._require_live(c, record_id)
            current = set(self.label_rows(record_id))
            kept = labelmod.remove_labels(current, removals)
            gone = current - kept
            c.executemany(
                'DELETE FROM labels WHERE record_id = ? AND "key" = ? AND value = ?',
                [(record_id, k, v) for k, v in gone],
            )
            if gone:
                c.execute("UPDATE records SET updated = ? WHERE id = ?", (self._now(), record_id))
            return labelmod.render(kept)

    # -- leases ---------------------------------------------------------------------------

    def _own_start(self) -> str:
        if self._start is None:
            try:
                start = self.gateway.procs.start_time(self.pid)
            except ProcessUnreadable as exc:
                raise _internal(f"cannot determine this process's start time: {exc}") from exc
            if start is None:
                raise _internal(f"cannot determine this process's start time (pid {self.pid})")
            self._start = start
        return self._start

    def _holder_dead(self, pid: int, start: str, expires: float, now: float) -> bool:
        """The recorded holder is gone: no such PID, or the PID now belongs to another process.

        If liveness cannot be read the holder is assumed alive until its lease expires.
        """
        try:
            current = self.gateway.procs.start_time(pid)
        except ProcessUnreadable:
            return expires < now
        return current is None or current != start

    def _insert_lease(self, c: sqlite3.Connection, name: str, ttl: float) -> Lease:
        expires = self.gateway.clock.now().timestamp() + ttl
        c.execute(
            "INSERT INTO leases(name, pid, start_time, expires) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(name) DO UPDATE SET pid = excluded.pid,"
            " start_time = excluded.start_time, expires = excluded.expires",
            (name, self.pid, self._own_start(), expires),
        )
        return Lease(self, name, self._own_start(), ttl)

    def _try_take(self, name: str, ttl: float) -> tuple[Lease | None, str]:
        """(lease, "") if taken, else (None, description of the live holder)."""
        with self._txn() as c:
            row = c.execute("SELECT * FROM leases WHERE name = ?", (name,)).fetchone()
            if row is not None:
                now = self.gateway.clock.now().timestamp()
                if row["pid"] == self.pid and row["start_time"] == self._own_start():
                    raise WtctlError(
                        "busy", f"lease {name} is already held by this process (pid {self.pid})"
                    )
                if not self._holder_dead(row["pid"], row["start_time"], row["expires"], now):
                    return None, f"pid {row['pid']}"
            lease = self._insert_lease(c, name, ttl)
        lease._start_heartbeat()
        return lease, ""

    def try_lease(self, name: str, *, ttl: float = LEASE_TTL) -> Lease | None:
        """Take the lease if it is free (or its holder is dead), else None; never waits."""
        lease, _ = self._try_take(name, ttl)
        return lease

    def lease(self, name: str, *, wait: float, ttl: float = LEASE_TTL) -> Lease:
        """Take lease ``name``, waiting up to ``wait`` seconds for a live holder, then ``busy``."""
        clock = self.gateway.clock
        deadline = clock.monotonic() + wait
        while True:
            lease, holder = self._try_take(name, ttl)
            if lease is not None:
                return lease
            remaining = deadline - clock.monotonic()
            if remaining <= 0:
                raise WtctlError("busy", f"lease {name} is held by {holder}; try again later")
            self._sleep(min(_POLL, remaining))

    def lease_expires(self, name: str) -> float:
        row = self._conn.execute("SELECT expires FROM leases WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise KeyError(name)
        return float(row[0])

    # -- clones ---------------------------------------------------------------------------

    def get_clone(self, repo: str) -> dict[str, Any] | None:
        """The ``clones`` row of a repo id (one row per repo), or None."""
        row = self._conn.execute("SELECT * FROM clones WHERE repo = ?", (repo,)).fetchone()
        return None if row is None else dict(row)

    def clones_with_common_dir(self) -> list[dict[str, Any]]:
        """The ``clones`` rows (repo, path, common_dir) that have a recorded common git dir."""
        rows = self._conn.execute(
            "SELECT repo, path, common_dir FROM clones WHERE common_dir IS NOT NULL ORDER BY repo"
        ).fetchall()
        return [dict(r) for r in rows]

    def put_clone(self, repo: str, **fields: str | None) -> None:
        """Insert or update the repo's row; only the columns given are written.

        ``verified_at`` is always set to now. Callers decide whether ``common_id`` may change:
        wtctl never re-records it by itself (docs/interface.md, Clone resolution > Anchor
        identity), so a caller passes it only for the first recording or a human re-accept.
        """
        allowed = {"path", "common_dir", "common_id", "source", "fetch_url"}
        unknown = set(fields) - allowed
        if unknown:
            raise ValueError(f"unknown clones columns: {sorted(unknown)}")
        cols = {**fields, "verified_at": self._now()}
        names = list(cols)
        with self._txn() as c:
            exists = c.execute("SELECT 1 FROM clones WHERE repo = ?", (repo,)).fetchone()
            if exists:
                sets = ", ".join(f"{n} = ?" for n in names)
                c.execute(f"UPDATE clones SET {sets} WHERE repo = ?", [*cols.values(), repo])
            else:
                if "path" not in cols:
                    raise ValueError("a new clones row needs a path")
                marks = ", ".join("?" for _ in range(len(names) + 1))
                c.execute(
                    f"INSERT INTO clones (repo, {', '.join(names)}) VALUES ({marks})",
                    [repo, *cols.values()],
                )

    def set_mirror(self, repo: str, **fields: str | None) -> None:
        """Store the mirror's path and/or the default branch the mirror learned for ``repo``.

        Only those two columns are written (``verified_at`` is the clone's own verification time
        and is left alone). The row must exist. No two repos may store the same mirror path
        (docs/interface.md, Mirror): a clash raises :class:`Conflict` and writes nothing.
        """
        unknown = set(fields) - {"mirror_path", "default_branch"}
        if unknown or not fields:
            raise ValueError(
                f"set_mirror takes mirror_path and default_branch, got {sorted(fields)}"
            )
        with self._txn() as c:
            if "mirror_path" in fields and fields["mirror_path"] is not None:
                other = c.execute(
                    "SELECT repo FROM clones WHERE mirror_path = ? AND repo <> ?",
                    (fields["mirror_path"], repo),
                ).fetchone()
                if other is not None:
                    raise Conflict("mirror_path", "another repo already stores this mirror path")
            sets = ", ".join(f"{n} = ?" for n in fields)
            cur = c.execute(f"UPDATE clones SET {sets} WHERE repo = ?", [*fields.values(), repo])
            if cur.rowcount != 1:
                raise _internal(f"no clone is recorded for {repo}")

    def record_first_clone(self, repo: str, **fields: str | None) -> dict[str, Any]:
        """Record the repo's clone with its ``common_id`` unless one is already recorded.

        One transaction: the row is inserted, or updated only while its ``common_id`` is still
        NULL or empty, so two processes racing for the first recording cannot both write: the
        loser changes nothing. Returns the row as stored afterwards (compare its ``common_id``
        with the identity you hold to learn whether you won). ``fields`` are those of
        :meth:`put_clone` and must include ``path`` and ``common_id``.
        """
        if not fields.get("common_id") or "path" not in fields:
            raise ValueError("record_first_clone needs a path and a common_id")
        unknown = set(fields) - {
            "path", "common_dir", "common_id", "source", "fetch_url", "default_branch",
        }  # fmt: skip
        if unknown:
            raise ValueError(f"unknown clones columns: {sorted(unknown)}")
        cols = {**fields, "verified_at": self._now()}
        names = list(cols)
        with self._txn() as c:
            marks = ", ".join("?" for _ in range(len(names) + 1))
            c.execute(
                f"INSERT OR IGNORE INTO clones (repo, {', '.join(names)}) VALUES ({marks})",
                [repo, *cols.values()],
            )
            sets = ", ".join(f"{n} = ?" for n in names)
            c.execute(
                f"UPDATE clones SET {sets} "
                "WHERE repo = ? AND (common_id IS NULL OR common_id = '')",
                [*cols.values(), repo],
            )
            row = c.execute("SELECT * FROM clones WHERE repo = ?", (repo,)).fetchone()
        return dict(row)


class Lease:
    """A held lease; use as a context manager. Renewed in the background when the state was
    opened with ``heartbeat=True``, else by ``renew()``."""

    def __init__(self, state: State, name: str, start: str, ttl: float) -> None:
        self.state = state
        self.name = name
        self._start = start
        self.ttl = ttl
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.lost = False
        self.last_error: Exception | None = None  # newest failed heartbeat, else None
        # Monotonic time of the last successful renewal (by the heartbeat or by renew()).
        self._last_renewed = state.gateway.clock.monotonic()

    def _renew(self, conn: sqlite3.Connection) -> bool:
        expires = self.state.gateway.clock.now().timestamp() + self.ttl
        cur = conn.execute(
            "UPDATE leases SET expires = ? WHERE name = ? AND pid = ? AND start_time = ?",
            (expires, self.name, self.state.pid, self._start),
        )
        return cur.rowcount == 1

    def renew(self) -> None:
        """Extend the expiry; ``busy`` if the lease was taken over meanwhile."""
        with self.state._txn() as c:
            ok = self._renew(c)
        if not ok:
            self.lost = True
            raise WtctlError("busy", f"lease {self.name} was lost to another process")
        self._last_renewed = self.state.gateway.clock.monotonic()

    def _start_heartbeat(self) -> None:
        if not self.state._heartbeat:
            return
        t = threading.Thread(target=self._beat, name=f"lease-{self.name}", daemon=True)
        self._thread = t
        t.start()

    def _beat_once(self, conn: sqlite3.Connection) -> bool:
        """One renewal in its own transaction; True when the row was renewed, False when it is
        no longer ours. An exception (SQLite locked, I/O, disk full, a clock error) propagates,
        but never with the transaction left open: a failed ``COMMIT`` keeps it open in SQLite,
        and the next ``BEGIN`` would then fail for ever."""
        try:
            conn.execute("BEGIN IMMEDIATE")
            ok = self._renew(conn)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return ok

    def _retry_delay(self, failures: int) -> float:
        """Wait before the next beat: ``ttl / 3`` normally; after failed beats it starts at
        ``ttl / 12`` and doubles, never above ``ttl / 3``."""
        normal = self.ttl / 3
        if failures == 0:
            return normal
        return min(normal, self.ttl / 12 * 2 ** (failures - 1))

    def _beat(self) -> None:
        """Renew until released. Any exception from a beat (SQLite, OS or clock errors) is a
        failed beat: it is kept in ``last_error`` and retried with a short backoff. The wait
        never runs past the ``ttl`` deadline since the last renewal (by this thread or by
        ``renew()``), so the lease is marked ``lost`` (the holder then stops with ``busy``) by
        the first failed beat at or after ``ttl`` since the last renewal (a beat can block up
        to the busy timeout), and the thread ends. Any other exit of the thread without a
        stop request also marks the lease ``lost``."""
        clock = self.state.gateway.clock
        conn: sqlite3.Connection | None = None
        failures = 0
        try:
            while True:
                deadline = self._last_renewed + self.ttl - clock.monotonic()
                if self._stop.wait(max(0.0, min(self._retry_delay(failures), deadline))):
                    break
                try:
                    if conn is None:
                        conn = _connect(self.state.path)
                    ok = self._beat_once(conn)
                except Exception as exc:
                    self.last_error = exc
                    failures += 1
                    if conn is not None and conn.in_transaction:
                        conn.close()  # the rollback itself failed: reconnect on the next beat
                        conn = None
                    if clock.monotonic() - self._last_renewed >= self.ttl:
                        self.lost = True
                        return
                    continue
                failures = 0
                self.last_error = None
                self._last_renewed = clock.monotonic()
                if not ok:
                    self.lost = True
                    return
        finally:
            if not self._stop.is_set():
                self.lost = True  # the thread is gone without a stop request: never renewed again
            if conn is not None:
                conn.close()

    def release(self) -> None:
        """Drop the lease if it is still ours (a stale release never touches a successor's)."""
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        with self.state._txn() as c:
            c.execute(
                "DELETE FROM leases WHERE name = ? AND pid = ? AND start_time = ?",
                (self.name, self.state.pid, self._start),
            )

    def __enter__(self) -> Lease:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


# --- validation helpers ---------------------------------------------------------------------


def _check_id(record_id: str) -> None:
    ok = (
        isinstance(record_id, str)
        and len(record_id) == 11
        and record_id.startswith("wt-")
        and all(ch in _ID_ALPHABET for ch in record_id[3:])
    )
    if not ok:
        raise ValueError(f"invalid record id {record_id!r}")


def _check_text(path: str) -> None:
    """A path stored as text must be valid UTF-8 (no lone surrogates, no NUL)."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError(f"path is not representable as UTF-8 text: {path!r}") from None
    if "\0" in path:
        raise ValueError("path contains a NUL")


def _check_state(state: str) -> None:
    if state not in STATES:
        raise ValueError(f"unknown record state {state!r}")


def _check_holder(holder: str) -> None:
    if not (1 <= len(holder) <= 64 and _HOLDER_GRAMMAR.fullmatch(holder)):
        raise UsageError(f"invalid holder {holder!r}: 1 to 64 of [A-Za-z0-9._:/#@+=,-]")


def open_state(ctx: Context) -> State:
    """The seam ``Context.state`` calls (lazily, once): ``state.db`` under the XDG state dir."""
    return State(state_path(), ctx.gateway, heartbeat=True)


def check_holder(holder: str) -> None:
    """Usage error (exit 2) unless ``holder`` matches the holder grammar (1 to 64 characters)."""
    _check_holder(holder)
