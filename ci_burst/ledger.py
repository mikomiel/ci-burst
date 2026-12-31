"""Durable local state for one deployment.

One SQLite file records frozen launch intent, operation identity, tracked cost,
the budget commitment built from it, the bounded fleet snapshots the controller
observes and the outcome of the last finished apply pass. One OS-backed writer
lock excludes a second mutating process; the supported topology is a single
controller host with a single ledger, and resource tags are ownership metadata
rather than a distributed lock.
"""

import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import StateRefusal
from .money import hourly_cost_micros

SCHEMA_VERSION = 5
#: Read-only commands accept every earlier schema so a running deployment keeps
#: observing while the next writable run migrates the file.
READABLE_SCHEMA_VERSIONS = (1, 2, 3, 4, 5)
NONTERMINAL = ("intent", "starting", "running", "terminating", "uncertain")
TERMINAL = ("terminal", "failed")

#: Fleet snapshots are evidence, not decision state: keep one week so a trend
#: survives a weekend without turning the ledger into a log store.
FLEET_RETENTION_SECONDS = 7 * 24 * 60 * 60

#: Longest time from an admission decision to its ledger row: the unit timeout
#: that bounds one ``apply`` pass. Only a row that predates schema 5 needs it.
ADMISSION_LAG_SECONDS = 300

#: One definition used by both the initial schema and the schema-4 upgrade.
_FLEET_TABLE_SQL = """
    CREATE TABLE fleet_observations (
        observed_at REAL PRIMARY KEY,
        contract TEXT NOT NULL,
        running_attempts INTEGER NOT NULL,
        active_registrations INTEGER NOT NULL,
        offline_registrations INTEGER NOT NULL
    )
"""

#: One definition used by every upgrade that reaches schema 5.
_LIFETIME_COLUMN_SQL = "ALTER TABLE operations ADD COLUMN admitted_lifetime_seconds INTEGER"

#: At most one row, the last finished ``apply`` pass. Its first write creates it without a new schema version,
#: because the record is auxiliary evidence and a rollback must stay a plain image switch.
_APPLY_PASS_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS apply_pass (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        finished_at REAL NOT NULL,
        decision TEXT NOT NULL,
        reason TEXT,
        unmet_demand INTEGER
    )
"""

#: Without it ``window_totals`` scans every row for its ``created_at`` bound. An earlier release ignores the index and
#: SQLite maintains it, so it needs no new schema version and a rollback stays a plain image switch.
_CREATED_INDEX_SQL = "CREATE INDEX IF NOT EXISTS operations_created ON operations (created_at)"


@dataclass(frozen=True)
class Operation:
    id: str
    client_token: str
    state: str
    created_at: float
    updated_at: float
    expires_at: float
    reservation_micros: int
    reservation_window: float
    region: str
    account: str
    request_json: str
    request_sha256: str
    instance_id: str | None
    detail: str
    #: Spot price of the request in flight, in micros; zero when the row predates
    #: cost tracking, in which case the configured maximum is the conservative
    #: substitute.
    price_micros: int = 0
    #: Provider launch time, recorded on the first reconcile that observes it.
    launch_time: float | None = None
    #: Final tracked cost, written once when the operation reaches a terminal
    #: state.
    settled_micros: int | None = None
    settled_at: float | None = None
    #: Incidental hourly rate recorded at admission, in micros. ``None`` on a
    #: row that predates schema 3, where the configured rate applies.
    admitted_incidental_per_hour_micros: int | None = None
    #: Non-compute buffer recorded at admission, in micros. ``None`` on a row
    #: that predates schema 3, where the configured buffer applies.
    admitted_buffer_micros: int | None = None
    #: Persisted migration marker: 1 when the schema-3 upgrade backfilled this
    #: row's admitted cost inputs, so its stored reservation remains the floor.
    #: A normally admitted row records 0.
    admitted_inputs_backfilled: int = 0
    #: The ``aws.max_lifetime_seconds`` the intent was admitted under, which fixed
    #: its expiry tag and reservation. ``None`` on a row that predates schema 5,
    #: whose lifetime cannot be established.
    admitted_lifetime_seconds: int | None = None

    def request(self):
        return json.loads(self.request_json)

    def request_intact(self):
        """Whether the stored request text still has its stored hash.

        Every release wrote the text in the serialization that the hash covers, so
        a mismatch means that one of the two changed after the write. An edit of
        both is not visible here.
        """
        return (
            isinstance(self.request_json, str)
            and hashlib.sha256(self.request_json.encode("utf-8")).hexdigest() == self.request_sha256
        )

    def as_dict(self):
        return {
            "operation": self.id,
            "state": self.state,
            "region": self.region,
            "account": self.account,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "reservation_micros": self.reservation_micros,
            "instance_id": self.instance_id,
            "detail": self.detail,
        }


def current_window(now, window_seconds):
    """Anchor a reservation window at a multiple of its own length."""
    return float(int(now) // int(window_seconds) * int(window_seconds))


def _started_in(operation, window_start, window_seconds):
    """Whether an operation was admitted in one anchored window.

    The recorded window start is a multiple of the length configured at
    admission, so it cannot be compared after an edit of that length. The
    admission time can. It is the expiry less the admitted lifetime, not
    ``created_at``: a pass decides first and writes the row later, so a row can
    be created after the end of the window that admitted it. A row without a
    recorded lifetime uses the earliest time its creation allows. Admission is
    never before the recorded start, so with an unedited length the result is
    the same as an exact match of that start.
    """
    if operation.admitted_lifetime_seconds is None:
        admitted = operation.created_at - ADMISSION_LAG_SECONDS
    else:
        admitted = min(operation.created_at, operation.expires_at - operation.admitted_lifetime_seconds)
    return current_window(max(admitted, operation.reservation_window), window_seconds) == window_start


class Ledger:
    """One durable ledger. Construct, then ``connect`` before use."""

    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self._clock = clock
        self._connection = None
        self._lock_fd = None
        self._in_transaction = False
        self._version = None

    # -- lifecycle -----------------------------------------------------
    def connect(self, create=True, read_only=False, backfill=None):
        """Open the ledger, upgrading an earlier file when writing is allowed.

        ``backfill`` is ``(price_micros, incidental_per_hour_micros,
        buffer_micros)`` and is required only to upgrade a file written by an
        earlier schema. A version-1 file settles its terminal operations from
        their recorded timestamps at that price and rate; the version-3 upgrade
        records the incidental rate and buffer on every nonterminal operation and
        marks it ``admitted_inputs_backfilled``. That backfill is best-effort: the
        values are the ones configured now, because the inputs admission actually
        used are not recoverable from the file, and the mark keeps the stored
        reservation as that row's floor. The caller must hold the deployment writer lock before a writable
        connect, because the upgrade copies the file and rewrites its schema.
        """
        if self._connection is not None:
            return self
        if not self.path.exists():
            if not create:
                return self
            self.path.parent.mkdir(parents=True, exist_ok=True)
        if read_only:
            return self._connect_read_only()
        connection = None
        try:
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            connection.row_factory = sqlite3.Row
            # Rollback-journal mode keeps read-only observation free of
            # -wal/-shm side effects; the supported topology has one writer, so
            # WAL's concurrent-reader benefit does not pay for that.
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA foreign_keys=ON")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                self._create_schema(connection)
                version = SCHEMA_VERSION
            elif version in (1, 2):
                if backfill is None:
                    raise StateRefusal(
                        "STATE_MIGRATION_PARAMETERS_REQUIRED",
                        "schema %d needs the configured price, incidental rate and buffer" % version,
                    )
                self._migrate(connection, version, backfill)
                version = SCHEMA_VERSION
            elif version == 3:
                self._migrate_v4(connection)
                version = SCHEMA_VERSION
            elif version == 4:
                self._migrate_v5(connection)
                version = SCHEMA_VERSION
            elif version != SCHEMA_VERSION:
                raise StateRefusal("STATE_VERSION_UNSUPPORTED", f"schema {version}")
            connection.execute(_CREATED_INDEX_SQL)
            self._version = version
        except sqlite3.DatabaseError as error:
            if connection is not None:
                connection.close()
            raise StateRefusal("STATE_UNREADABLE", type(error).__name__) from None
        except BaseException:
            if connection is not None:
                connection.close()
            raise
        self._connection = connection
        return self

    @property
    def version(self):
        """Schema version of the open file, or ``None`` when not connected."""
        return self._version

    def _connect_read_only(self):
        """Open an existing ledger without creating, migrating or writing it.

        The earlier schemas stay readable so a running deployment can keep
        observing between promotion and the first writable run; the rows they
        report then carry cost defaults and are estimated conservatively.
        """
        connection = None
        try:
            uri = Path(self.path).resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True, timeout=5)
            connection.row_factory = sqlite3.Row
            version = connection.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.DatabaseError as error:
            if connection is not None:
                connection.close()
            raise StateRefusal("STATE_UNREADABLE", type(error).__name__) from None
        if version == 0:
            connection.close()
            raise StateRefusal("STATE_UNINITIALIZED", str(self.path))
        if version not in READABLE_SCHEMA_VERSIONS:
            connection.close()
            raise StateRefusal("STATE_VERSION_UNSUPPORTED", f"schema {version}")
        self._version = version
        self._connection = connection
        return self

    def _create_schema(self, connection):
        connection.executescript(
            f"""
            BEGIN IMMEDIATE;
            CREATE TABLE operations (
                id TEXT PRIMARY KEY,
                client_token TEXT NOT NULL UNIQUE,
                state TEXT NOT NULL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                reservation_micros INTEGER NOT NULL,
                reservation_window REAL NOT NULL,
                region TEXT NOT NULL,
                account TEXT NOT NULL,
                request_json TEXT NOT NULL,
                request_sha256 TEXT NOT NULL,
                instance_id TEXT,
                detail TEXT NOT NULL DEFAULT '',
                price_micros INTEGER NOT NULL DEFAULT 0,
                launch_time REAL,
                settled_micros INTEGER,
                settled_at REAL,
                admitted_incidental_per_hour_micros INTEGER,
                admitted_buffer_micros INTEGER,
                admitted_inputs_backfilled INTEGER NOT NULL DEFAULT 0,
                admitted_lifetime_seconds INTEGER
            );
            CREATE INDEX operations_state ON operations (state);
            CREATE INDEX operations_window ON operations (reservation_window);
            {_FLEET_TABLE_SQL};
            PRAGMA user_version = {SCHEMA_VERSION};
            COMMIT;
            """
        )

    def _migrate(self, connection, version, backfill):
        """Upgrade a schema-1 or schema-2 file to schema 5, after one verified copy.

        A version-1 file passes through the version-2 shape in the same
        transaction: its terminal operations are settled from their recorded
        timestamps, and every nonterminal operation of either earlier version
        records the incidental rate and buffer supplied by the caller. Terminal
        operations keep ``NULL`` admitted inputs, a zero backfill flag and their
        stored ``settled_micros``, so settled history is never rewritten; a
        nonterminal row also records ``admitted_inputs_backfilled = 1``, which
        makes its reservation floor a persisted decision rather than an
        inference from an estimate that includes the current configuration. The
        same transaction creates the fleet-observation table and adds the
        nullable ``admitted_lifetime_seconds`` column, which every existing row
        keeps as ``NULL``. The caller holds
        the deployment writer lock; this method takes no lock of its own. A
        failed copy refuses before the first schema write, and an interrupted
        upgrade rolls the whole transaction back, so the file stays readable by
        the version that wrote it.
        """
        price_micros, incidental_per_hour, buffer_micros = backfill
        self._backup("pre-v4")
        now = self._clock()
        try:
            connection.execute("BEGIN IMMEDIATE")
            if version == 1:
                connection.execute("ALTER TABLE operations ADD COLUMN price_micros INTEGER NOT NULL DEFAULT 0")
                connection.execute("ALTER TABLE operations ADD COLUMN launch_time REAL")
                connection.execute("ALTER TABLE operations ADD COLUMN settled_micros INTEGER")
                connection.execute("ALTER TABLE operations ADD COLUMN settled_at REAL")
                connection.execute("CREATE INDEX operations_window ON operations (reservation_window)")
                placeholders = ",".join("?" * len(TERMINAL))
                rows = connection.execute(
                    "SELECT id, state, created_at, updated_at, expires_at, instance_id"
                    " FROM operations WHERE state IN (%s)" % placeholders,
                    TERMINAL,
                ).fetchall()
                for row in rows:
                    settled = _backfilled_cost(row, price_micros, incidental_per_hour)
                    connection.execute(
                        "UPDATE operations SET settled_micros = ?, settled_at = ? WHERE id = ?",
                        (settled, now, row["id"]),
                    )
            connection.execute("ALTER TABLE operations ADD COLUMN admitted_incidental_per_hour_micros INTEGER")
            connection.execute("ALTER TABLE operations ADD COLUMN admitted_buffer_micros INTEGER")
            # ``NOT NULL DEFAULT 0`` fills every existing row, terminal ones
            # included, without a separate pass; only the backfilled nonterminal
            # rows are then marked.
            connection.execute(
                "ALTER TABLE operations ADD COLUMN admitted_inputs_backfilled INTEGER NOT NULL DEFAULT 0"
            )
            connection.execute(
                "UPDATE operations SET admitted_incidental_per_hour_micros = ?,"
                " admitted_buffer_micros = ?, admitted_inputs_backfilled = 1"
                " WHERE state IN (%s)" % ",".join("?" * len(NONTERMINAL)),
                (incidental_per_hour, buffer_micros, *NONTERMINAL),
            )
            connection.execute(_FLEET_TABLE_SQL)
            connection.execute(_LIFETIME_COLUMN_SQL)
            connection.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
            connection.execute("COMMIT")
        except sqlite3.DatabaseError as error:
            _rollback(connection)
            raise StateRefusal("STATE_MIGRATION_FAILED", type(error).__name__) from None
        except BaseException:
            _rollback(connection)
            raise

    def _migrate_v4(self, connection):
        """Upgrade a schema-3 file to schema 5, after one verified copy.

        One transaction creates the fleet-observation table and adds the
        nullable ``admitted_lifetime_seconds`` column; it writes no row, so it
        needs no backfill parameters, and every existing row keeps ``NULL``.
        The previous release refuses the new schema, so the copy is the
        rollback path.
        """
        self._backup("pre-v4")
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(_FLEET_TABLE_SQL)
            connection.execute(_LIFETIME_COLUMN_SQL)
            connection.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
            connection.execute("COMMIT")
        except sqlite3.DatabaseError as error:
            _rollback(connection)
            raise StateRefusal("STATE_MIGRATION_FAILED", type(error).__name__) from None
        except BaseException:
            _rollback(connection)
            raise

    def _migrate_v5(self, connection):
        """Add the admitted-lifetime column to a schema-4 file, after a verified copy.

        Every existing row keeps ``NULL``: the lifetime an earlier intent was
        admitted under is not recoverable from the file, and a resume refuses a
        row that records none. The previous release refuses schema 5, so the
        copy is the rollback path. An older file reaches schema 5 in one
        transaction of its own migration, never through this one.
        """
        self._backup("pre-v5")
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(_LIFETIME_COLUMN_SQL)
            connection.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
            connection.execute("COMMIT")
        except sqlite3.DatabaseError as error:
            _rollback(connection)
            raise StateRefusal("STATE_MIGRATION_FAILED", type(error).__name__) from None
        except BaseException:
            _rollback(connection)
            raise

    def _backup(self, label):
        """Copy the file beside itself and verify the copy's size, or refuse.

        Runs before the first schema write, so a failed copy leaves the file
        readable by the release that wrote it.
        """
        backup = Path(str(self.path) + ".%s.%d" % (label, int(self._clock())))
        try:
            shutil.copy2(self.path, backup)
            copied = backup.stat().st_size
        except OSError as error:
            raise StateRefusal("STATE_BACKUP_FAILED", type(error).__name__) from None
        if copied != self.path.stat().st_size:
            raise StateRefusal("STATE_BACKUP_FAILED", "copy size differs")

    def close(self):
        if self._connection is not None:
            self._connection.close()
            self._connection = None
        self.release_writer()

    @property
    def available(self):
        return self._connection is not None

    # -- writer exclusion ----------------------------------------------
    def acquire_writer(self):
        """Take the ledger's single writer lock or refuse without mutating."""
        if self._lock_fd is not None:
            return self
        lock_path = Path(str(self.path) + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise StateRefusal("WRITER_LOCKED", str(lock_path)) from None
        self._lock_fd = fd
        return self

    def release_writer(self):
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    # -- transactions ---------------------------------------------------
    @contextmanager
    def transaction(self):
        if self._connection is None:
            raise StateRefusal("STATE_UNAVAILABLE")
        if self._in_transaction:
            yield self._connection
            return
        self._in_transaction = True
        try:
            self._connection.execute("BEGIN IMMEDIATE")
            yield self._connection
            self._connection.execute("COMMIT")
        except BaseException:
            try:
                self._connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            self._in_transaction = False

    # -- operations -----------------------------------------------------
    def new_operation(
        self,
        *,
        operation_id,
        client_token,
        request,
        request_sha256,
        expires_at,
        reservation_micros,
        window_start,
        region,
        account,
        detail="",
        price_micros=0,
        admitted_incidental_per_hour_micros=None,
        admitted_buffer_micros=None,
        admitted_lifetime_seconds,
    ):
        """Insert frozen intent; the caller owns the enclosing transaction.

        ``admitted_lifetime_seconds`` is the lifetime the intent's expiry and
        reservation were computed from; a resume sends the frozen request only
        while it still equals the configured one.

        A new admission passes the configured incidental rate and buffer, so the
        operation keeps the cost assumptions it was admitted under; ``None``
        leaves a row on the model-wide configuration, which is what an operation
        that predates schema 3 keeps. Its admitted inputs are the ones admission
        used, so it records ``admitted_inputs_backfilled = 0`` explicitly: only
        the upgrade marks a backfilled row.
        """
        connection = self._require()
        now = self._clock()
        connection.execute(
            "INSERT INTO operations (id, client_token, state, created_at, updated_at, expires_at,"
            " reservation_micros, reservation_window, region, account, request_json, request_sha256,"
            " instance_id, detail, price_micros, admitted_incidental_per_hour_micros,"
            " admitted_buffer_micros, admitted_inputs_backfilled, admitted_lifetime_seconds)"
            " VALUES (?, ?, 'intent', ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 0, ?)",
            (
                operation_id,
                client_token,
                now,
                now,
                expires_at,
                reservation_micros,
                window_start,
                region,
                account,
                json.dumps(request, sort_keys=True, separators=(",", ":")),
                request_sha256,
                detail,
                price_micros,
                admitted_incidental_per_hour_micros,
                admitted_buffer_micros,
                admitted_lifetime_seconds,
            ),
        )
        return self.operation(operation_id)

    def operation(self, operation_id):
        connection = self._require()
        row = connection.execute("SELECT * FROM operations WHERE id = ?", (operation_id,)).fetchone()
        return _operation(row) if row is not None else None

    def operation_by_token(self, client_token):
        connection = self._require()
        row = connection.execute("SELECT * FROM operations WHERE client_token = ?", (client_token,)).fetchone()
        return _operation(row) if row is not None else None

    def operations(self):
        """Every row, settled history included. A timed pass must not call it: the table only grows."""
        connection = self._require()
        rows = connection.execute("SELECT * FROM operations ORDER BY created_at, id").fetchall()
        return [_operation(row) for row in rows]

    def recent_operations(self, since, limit):
        """At most ``limit`` operations that were admitted at ``since`` or later."""
        rows = self._require().execute(
            "SELECT * FROM operations WHERE created_at >= ? ORDER BY created_at, id LIMIT ?", (since, limit)
        ).fetchall()
        return [_operation(row) for row in rows]

    def nonterminal_operations(self):
        connection = self._require()
        rows = connection.execute(
            "SELECT * FROM operations WHERE state IN (%s) ORDER BY +created_at, id" % ",".join("?" * len(NONTERMINAL)),
            NONTERMINAL,
        ).fetchall()
        return [_operation(row) for row in rows]

    def unfinished_operations(self):
        """Every operation outside ``TERMINAL``, a row with an unknown state included.

        The ranges mean ``state NOT IN TERMINAL``, which SQLite cannot answer from the state index. The ``+`` keeps
        SQLite from walking all of ``operations_created`` to save the sort.
        """
        first, last = sorted(TERMINAL)
        rows = self._require().execute(
            "SELECT * FROM operations WHERE state < ? OR (state > ? AND state < ?) OR state > ?"
            " ORDER BY +created_at, id",
            (first, first, last, last),
        ).fetchall()
        return [_operation(row) for row in rows]

    def state_counts(self):
        """The number of rows in each recorded state, counted in the state index alone."""
        return dict(map(tuple, self._require().execute("SELECT state, COUNT(*) FROM operations GROUP BY state")))

    def set_state(self, operation_id, state, *, instance_id=None, detail=None, updated_at=None):
        connection = self._require()
        now = self._clock() if updated_at is None else updated_at
        assignments = ["state = ?", "updated_at = ?"]
        values = [state, now]
        if instance_id is not None:
            assignments.append("instance_id = ?")
            values.append(instance_id)
        if detail is not None:
            assignments.append("detail = ?")
            values.append(detail)
        values.append(operation_id)
        connection.execute("UPDATE operations SET %s WHERE id = ?" % ", ".join(assignments), values)

    def set_instance(self, operation_id, instance_id):
        """Attach the provider identity when the first observation confirms it."""
        connection = self._require()
        connection.execute(
            "UPDATE operations SET instance_id = ? WHERE id = ?",
            (instance_id, operation_id),
        )

    def set_launch_time(self, operation_id, launch_time):
        """Record the provider's launch time once, for every later cost read."""
        connection = self._require()
        connection.execute(
            "UPDATE operations SET launch_time = ? WHERE id = ? AND launch_time IS NULL",
            (launch_time, operation_id),
        )

    def settle(self, operation_id, micros, settled_at):
        """Write the final tracked cost once; a second call never rewrites it."""
        connection = self._require()
        connection.execute(
            "UPDATE operations SET settled_micros = ?, settled_at = ?"
            " WHERE id = ? AND settled_micros IS NULL",
            (int(micros), settled_at, operation_id),
        )

    def fail_without_reservation(self, operation_id, *, detail, updated_at=None):
        """Record a definite failure and release the allowance in one write.

        Only a call site that proved nothing was created may use this: the
        reservation is zeroed and the allowance is available again, while the
        row keeps its state and its reason as the audit record of the attempt.
        One statement, because a failure recorded without its release would
        charge the window for an attempt that created nothing and nothing later
        would complete it.
        """
        connection = self._require()
        now = self._clock() if updated_at is None else updated_at
        connection.execute(
            "UPDATE operations SET state = 'failed', detail = ?, reservation_micros = 0,"
            " updated_at = ? WHERE id = ?",
            (detail, now, operation_id),
        )

    def advance_operation(self, operation_id, *, request, request_sha256, client_token, detail="", price_micros=0):
        """Replace frozen launch parameters with the next ordered candidate.

        The caller only uses this after a definite provider rejection proved
        that the previous request created no instance. Operation identity,
        reservation, admission window and creation time stay unchanged; the
        request, its hash, its own idempotency token and the price that request
        will be charged advance together, so a later resume retries the
        candidate actually being attempted.
        """
        connection = self._require()
        connection.execute(
            "UPDATE operations SET request_json = ?, request_sha256 = ?, client_token = ?,"
            " price_micros = ?, detail = ?, updated_at = ? WHERE id = ?",
            (
                json.dumps(request, sort_keys=True, separators=(",", ":")),
                request_sha256,
                client_token,
                price_micros,
                detail,
                self._clock(),
                operation_id,
            ),
        )

    def window_totals(self, window_start, cost, now, window_seconds):
        """Spend and forward commitment for one anchored window.

        ``spend`` is the tracked cost of operations admitted in this window,
        settled where known and accrued otherwise. ``committed`` adds the
        worst-case remaining life of every non-terminal operation, in this window
        or carried over from an earlier one, plus that operation's own buffer. A
        launch is affordable only while ``committed`` plus one worst-case worker
        stays inside the allowance, so the promise that spend cannot exceed the
        allowance survives the move from reservations to tracked cost.

        Pass the configured ``window_seconds`` for every budget decision or
        report: an edit of it then never drops the spend of the current window.
        """
        connection = self._require()
        placeholders = ",".join("?" * len(NONTERMINAL))
        rows = connection.execute(
            "SELECT * FROM operations WHERE reservation_window >= ? OR created_at >= ?"
            " OR state IN (%s)" % placeholders,
            (window_start, window_start, *NONTERMINAL),
        ).fetchall()
        spend = 0
        forward = 0
        for row in rows:
            operation = _operation(row)
            inside = _started_in(operation, window_start, window_seconds)
            if not inside and operation.state not in NONTERMINAL:
                continue
            if operation.state in TERMINAL:
                spend += cost.committed_micros(operation, now)
                continue
            if inside:
                spend += cost.accrued_micros(operation, now)
            forward += cost.remaining_micros(operation, now) + cost.buffer_for(operation)
        return {"spend": spend, "committed": spend + forward}

    def window_launches(self, window_start, window_seconds):
        """Count the operations admitted in one window, as ``window_totals`` selects them."""
        connection = self._require()
        rows = connection.execute(
            "SELECT * FROM operations WHERE reservation_window >= ? OR created_at >= ?",
            (window_start, window_start),
        ).fetchall()
        return sum(_started_in(_operation(row), window_start, window_seconds) for row in rows)

    def record_fleet_observation(
        self, *, observed_at, contract, running_attempts, active_registrations, offline_registrations
    ):
        """Persist one controller fleet snapshot and prune the old ones.

        The row is evidence, not decision state: it never feeds admission and a
        reader must not treat its counts as an assignment or a job verdict. A
        write failure is a state failure like any other; the caller decides
        whether auxiliary evidence may be skipped.
        """
        connection = self._require()
        try:
            connection.execute(
                "INSERT OR REPLACE INTO fleet_observations"
                " (observed_at, contract, running_attempts, active_registrations, offline_registrations)"
                " VALUES (?, ?, ?, ?, ?)",
                (observed_at, contract, running_attempts, active_registrations, offline_registrations),
            )
            connection.execute(
                "DELETE FROM fleet_observations WHERE observed_at < ?",
                (observed_at - FLEET_RETENTION_SECONDS,),
            )
        except sqlite3.DatabaseError as error:
            raise StateRefusal("STATE_WRITE_FAILED", type(error).__name__) from None

    def latest_fleet_observation(self):
        """The newest fleet snapshot, or ``None`` on an older readable schema.

        A schema-3 file opened read-only has no fleet table; that is an absent
        observation, not an unreadable ledger.
        """
        connection = self._require()
        try:
            row = connection.execute(
                "SELECT observed_at, contract, running_attempts, active_registrations,"
                " offline_registrations FROM fleet_observations ORDER BY observed_at DESC LIMIT 1"
            ).fetchone()
        except sqlite3.OperationalError as error:
            # A schema-3 file has no fleet table. Any other operational failure
            # is an unreadable ledger, not an absent observation.
            if "no such table" in str(error):
                return None
            raise StateRefusal("STATE_UNREADABLE", type(error).__name__) from None
        except sqlite3.DatabaseError as error:
            raise StateRefusal("STATE_UNREADABLE", type(error).__name__) from None
        if row is None:
            return None
        return {
            "observed_at": row["observed_at"],
            "contract": row["contract"],
            "running_attempts": row["running_attempts"],
            "active_registrations": row["active_registrations"],
            "offline_registrations": row["offline_registrations"],
        }

    def record_apply_pass(self, *, finished_at, decision, reason, unmet_demand):
        """Replace the record of the last finished ``apply`` pass."""
        try:
            with self.transaction() as connection:
                connection.execute(_APPLY_PASS_TABLE_SQL)
                connection.execute(
                    "INSERT OR REPLACE INTO apply_pass (id, finished_at, decision, reason, unmet_demand)"
                    " VALUES (1, ?, ?, ?, ?)",
                    (finished_at, decision, reason, unmet_demand),
                )
        except sqlite3.DatabaseError as error:
            raise StateRefusal("STATE_WRITE_FAILED", type(error).__name__) from None

    def latest_apply_pass(self):
        """The last finished ``apply`` pass, or ``None`` when none was recorded."""
        connection = self._require()
        try:
            row = connection.execute(
                "SELECT finished_at, decision, reason, unmet_demand FROM apply_pass"
            ).fetchone()
        except sqlite3.OperationalError as error:
            if "no such table" in str(error):
                return None
            raise StateRefusal("STATE_UNREADABLE", type(error).__name__) from None
        except sqlite3.DatabaseError as error:
            raise StateRefusal("STATE_UNREADABLE", type(error).__name__) from None
        return None if row is None else dict(row)

    def _require(self):
        if self._connection is None:
            raise StateRefusal("STATE_UNAVAILABLE")
        return self._connection


def _operation(row):
    keys = row.keys()

    def optional(name, default=None):
        return row[name] if name in keys else default

    return Operation(
        id=row["id"],
        client_token=row["client_token"],
        state=row["state"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        expires_at=row["expires_at"],
        reservation_micros=row["reservation_micros"],
        reservation_window=row["reservation_window"],
        region=row["region"],
        account=row["account"],
        request_json=row["request_json"],
        request_sha256=row["request_sha256"],
        instance_id=row["instance_id"],
        detail=row["detail"],
        price_micros=optional("price_micros", 0) or 0,
        launch_time=optional("launch_time"),
        settled_micros=optional("settled_micros"),
        settled_at=optional("settled_at"),
        admitted_incidental_per_hour_micros=optional("admitted_incidental_per_hour_micros"),
        admitted_buffer_micros=optional("admitted_buffer_micros"),
        admitted_inputs_backfilled=optional("admitted_inputs_backfilled", 0) or 0,
        admitted_lifetime_seconds=optional("admitted_lifetime_seconds"),
    )


def _backfilled_cost(row, price_micros, incidental_per_hour):
    """Estimate one version-1 operation's cost from its recorded timestamps.

    A version-1 file has no launch time and no accepted price, so creation time
    is the conservative start and the configured maximum is the conservative
    price. A failed operation created no instance and costs nothing.
    """
    if row["state"] != "terminal" or row["instance_id"] is None:
        return 0
    seconds = int(min(row["updated_at"], row["expires_at"]) - row["created_at"])
    seconds = max(60, seconds)
    return hourly_cost_micros(price_micros, seconds) + hourly_cost_micros(incidental_per_hour, seconds)


def _rollback(connection):
    try:
        connection.execute("ROLLBACK")
    except sqlite3.Error:
        pass
