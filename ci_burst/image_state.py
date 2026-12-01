"""Durable local state for automated warm-image builds.

One SQLite file, ``image-state.sqlite``, records the image builds, the observed
pin history, the promotion journal and the build-control counters. It has its
own writer lock and its own schema version, and it lives in a directory that
the scaling code never opens. This module neither imports nor opens the scaling
ledger, so a controller rollback or a defect here cannot make ``apply`` refuse
its ledger. This module holds no AWS or Forgejo code.
"""

import fcntl
import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass, fields as dataclass_fields
from pathlib import Path

from .config import _image_basis_paths
from .errors import ConfigRefusal, StateRefusal

#: Schema 2 added ``archive_bucket``, ``archive_owner``, ``archive_deleted_at``, ``archive_delete_tried_at``,
#: ``archive_delete_seq``, ``basis_file_hashes``, ``source_template`` and ``source_region`` to ``image_builds``. A file
#: at schema 1 is refused, not migrated: no deployment held one when schema 2 was made, so a pre-release file is
#: removed by hand.
SCHEMA_VERSION = 2
STATE_FILE = "image-state.sqlite"
#: A process that stopped inside a commit left a hot rollback journal, which only a writable connection rolls back.
STATE_RECOVERY_NEEDED = "IMAGE_STATE_RECOVERY_NEEDED"
_RECOVERY_DETAIL = (
    "a write that stopped left a rollback journal; `image status --refresh` (no pin or account change), "
    "`image run --apply` or `image promote --write` rolls it back under the writer lock"
)

BUILD_STATES = ("building", "imaging", "candidate", "failed", "promoted")
#: The states that count as one builder in flight. The ``one_active`` index and
#: ``active_build`` both read this tuple.
ACTIVE_STATES = ("building", "imaging")
JOURNAL_KINDS = ("promotion", "rollback")
JOURNAL_STATUSES = ("pending", "complete", "aborted")
#: A pin record is a ``promoted`` build row that owns a launch-template version
#: no build made (a pin an operator set by hand). It keeps the evidence that the
#: version and its image exist, so a rollback can verify its target. Its id is
#: ``pin-<version>``.
PIN_RECORD_PREFIX = "pin-"
PIN_RECORD_REASON = "IMAGE_PIN_RECORDED"

_ACTIVE_SQL = ", ".join(repr(state) for state in ACTIVE_STATES)

_SCHEMA_SQL = f"""
    CREATE TABLE image_builds (
        id TEXT PRIMARY KEY,
        deployment TEXT NOT NULL,
        client_token TEXT NOT NULL UNIQUE,
        basis_digest TEXT NOT NULL,
        source_sha TEXT NOT NULL,
        archive_bucket TEXT,
        archive_owner TEXT,
        archive_key TEXT,
        archive_sha256 TEXT,
        archive_deleted_at REAL,
        archive_delete_tried_at REAL,
        archive_delete_seq INTEGER,
        builder_id TEXT,
        image_id TEXT,
        template_version INTEGER,
        state TEXT NOT NULL CHECK (state IN ({", ".join(repr(s) for s in BUILD_STATES)})),
        reason_code TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        deadline_at REAL NOT NULL,
        script_sha256 TEXT,
        gate_configured INTEGER,
        gate_passed INTEGER,
        image_state TEXT,
        template_version_exists INTEGER,
        drift_result TEXT,
        verified_at REAL,
        source_template TEXT,
        source_region TEXT,
        source_pin INTEGER,
        basis_file_hashes TEXT
    );
    CREATE UNIQUE INDEX one_active ON image_builds (deployment)
        WHERE state IN ({_ACTIVE_SQL});
    CREATE TABLE pin_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        pin_version INTEGER NOT NULL,
        image_id TEXT NOT NULL,
        observed_at REAL NOT NULL
    );
    CREATE TABLE promotion_journal (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        kind TEXT NOT NULL CHECK (kind IN ({", ".join(repr(k) for k in JOURNAL_KINDS)})),
        status TEXT NOT NULL CHECK (status IN ({", ".join(repr(s) for s in JOURNAL_STATUSES)})),
        old_pin INTEGER NOT NULL,
        new_pin INTEGER NOT NULL,
        old_file_sha256 TEXT NOT NULL,
        new_file_sha256 TEXT NOT NULL,
        candidate_id TEXT,
        backup_name TEXT NOT NULL,
        backup_sha256 TEXT NOT NULL,
        contained_pin INTEGER NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    );
    CREATE TABLE control (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        consecutive_failures INTEGER NOT NULL DEFAULT 0,
        cooldown_until REAL,
        blocked INTEGER NOT NULL DEFAULT 0,
        last_check_at REAL
    );
    INSERT INTO control (id) VALUES (1);
    PRAGMA user_version = {SCHEMA_VERSION};
"""
#: ``executescript`` commits first, so creation runs these inside one open
#: transaction, one statement at a time. No statement holds a semicolon in a literal.
_SCHEMA_STATEMENTS = tuple(part.strip() for part in _SCHEMA_SQL.split(";") if part.strip())

#: Columns ``advance_build`` may change. The identity columns stay fixed.
_BUILD_UPDATABLE = (
    "archive_bucket",
    "archive_owner",
    "archive_key",
    "archive_sha256",
    "archive_deleted_at",
    "builder_id",
    "image_id",
    "template_version",
    "reason_code",
    "deadline_at",
    "script_sha256",
    "gate_configured",
    "gate_passed",
    "image_state",
    "template_version_exists",
    "drift_result",
    "verified_at",
    "source_template",
    "source_region",
    "source_pin",
)
_CONTROL_UPDATABLE = ("consecutive_failures", "cooldown_until", "blocked", "last_check_at")


@dataclass(frozen=True)
class Build:
    id: str
    deployment: str
    client_token: str
    basis_digest: str
    source_sha: str
    state: str
    reason_code: str
    created_at: float
    updated_at: float
    deadline_at: float
    #: Where the staged archive goes, written before the upload starts: a stage that is done again, and the
    #: deletion at the end of the build, use these two and never the configuration of the day.
    archive_bucket: str | None = None
    #: The account that owned the bucket when the archive was first staged: the account of the image identity then,
    #: written with the bucket and the key. Every S3 call about this archive names it as the bucket's expected owner,
    #: and a pass whose identity is in another account acts on no archive of the row. ``None`` (a row of an earlier
    #: state of this unreleased schema) is no owner: it is refused like another one.
    archive_owner: str | None = None
    archive_key: str | None = None
    archive_sha256: str | None = None
    #: When ``DeleteObject`` succeeded, not proof that the key stays empty (issue #224). A terminal row that names a key and has no such time still owes the deletion.
    archive_deleted_at: float | None = None
    #: When a deletion last failed. For diagnosis only: the turn of the owed rows is ``archive_delete_seq``.
    archive_delete_tried_at: float | None = None
    #: The place of the last failed deletion in the order of all of them (``mark_archive_delete_tried``): it only
    #: grows, whatever the clock does, and orders the owed rows (``ImageState.archives_owed``).
    archive_delete_seq: int | None = None
    builder_id: str | None = None
    image_id: str | None = None
    template_version: int | None = None
    script_sha256: str | None = None
    #: The verification record that ``promote`` reads.
    gate_configured: int | None = None
    gate_passed: int | None = None
    image_state: str | None = None
    template_version_exists: int | None = None
    drift_result: str | None = None
    verified_at: float | None = None
    #: The worker template, the Region and the pin that the candidate version is made from, written before the first
    #: request that creates it: a retry sends the same template and pin under the same token, whatever the
    #: configuration says by then. ``promote`` refuses a candidate that lacks one of the three.
    source_template: str | None = None
    source_region: str | None = None
    source_pin: int | None = None
    #: The JSON object ``path -> sha256 of the file's content`` of the basis files read when the row was inserted,
    #: keys sorted. ``build_file_hashes`` reads it. ``None`` when the column holds nothing that is text, or text that
    #: is no UTF-8 (``_BUILD_COLUMNS``): ``build_file_hashes`` refuses the row either way.
    basis_file_hashes: str | None = None


#: The columns that every reader of ``image_builds`` selects, in the order of ``Build``, and ``_build`` reads them.
#: ``basis_file_hashes`` is selected as the raw bytes of a text value, and as ``NULL`` for any other value, so that
#: SQLite does not decode it as the row is fetched: a file that something else damaged can hold text there that is no
#: UTF-8, and SQLite raises its own error for it, which would end the read before ``build_file_hashes`` can refuse
#: the row by its id. Every other column is read as before.
_BUILD_COLUMNS = ", ".join(
    "CASE WHEN typeof(basis_file_hashes) = 'text' THEN CAST(basis_file_hashes AS BLOB) END AS basis_file_hashes"
    if field.name == "basis_file_hashes"
    else field.name
    for field in dataclass_fields(Build)
)


@dataclass(frozen=True)
class Journal:
    id: int
    kind: str
    status: str
    old_pin: int
    new_pin: int
    old_file_sha256: str
    new_file_sha256: str
    candidate_id: str | None
    backup_name: str
    backup_sha256: str
    contained_pin: int
    created_at: float
    updated_at: float


@dataclass(frozen=True)
class Control:
    consecutive_failures: int
    cooldown_until: float | None
    blocked: bool
    last_check_at: float | None


@dataclass(frozen=True)
class PinObservation:
    pin_version: int
    image_id: str
    observed_at: float


class ImageState:
    """One durable image state file. Construct, then ``connect`` before use."""

    def __init__(self, directory, clock=time.time):
        self.directory = Path(directory)
        self.path = self.directory / STATE_FILE
        self._clock = clock
        self._connection = None
        #: How the open connection was made: ``connect_readonly`` says ``True``, ``connect`` says ``False``.
        self._read_only = False
        self._lock_fd = None
        self._in_transaction = False

    # -- lifecycle -----------------------------------------------------
    def connect(self):
        """Open the file, creating it when it is absent or empty.

        A lost file is simply recreated: builds are rebuilt from provider tags
        during reconcile, not from this file. A file at any other schema
        version is refused before it is written, so a newer image release's
        file is never altered by an older one.

        A writable open rolls back a hot journal that a process left when it stopped inside a commit, so a
        command takes the writer lock (``acquire_writer``) before it calls this.
        """
        if self._connection is not None:
            return self
        self.directory.mkdir(parents=True, exist_ok=True)
        connection = None
        try:
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            connection.row_factory = sqlite3.Row
            version = _user_version(connection)
            if version == 0:
                # Two first opens may both read 0. Take the write lock, read the
                # version again inside it, and create the schema only if it is
                # still 0, so the loser sees the winner's file as valid.
                connection.execute("BEGIN IMMEDIATE")
                try:
                    version = _user_version(connection)
                    if version == 0:
                        for statement in _SCHEMA_STATEMENTS:
                            connection.execute(statement)
                        version = SCHEMA_VERSION
                    connection.execute("COMMIT")
                except BaseException:
                    try:
                        connection.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            if version != SCHEMA_VERSION:
                raise StateRefusal("IMAGE_STATE_VERSION_UNSUPPORTED", f"schema {version}")
            connection.execute("PRAGMA journal_mode=DELETE")
        except sqlite3.DatabaseError as error:
            if connection is not None:
                connection.close()
            raise StateRefusal("IMAGE_STATE_UNREADABLE", type(error).__name__) from None
        except BaseException:
            if connection is not None:
                connection.close()
            raise
        self._connection = connection
        self._read_only = False
        return self

    def connect_readonly(self):
        """Open the file for reading only and say whether there was a file to read.

        This creates nothing: no directory, no file, no lock file and no schema,
        so a read-only command leaves the state directory as it found it. An
        absent or empty file gives ``False`` and no connection, and the readers
        then refuse as they do on an unopened state; a caller that wants the
        answers of a new file supplies the defaults itself. A file at another
        schema version is refused as ``connect`` refuses it. A write through
        this connection fails in SQLite.

        A state that is already open read-only keeps its connection and answers
        ``True``. A state that is open for writing is refused as
        ``IMAGE_STATE_OPEN_FOR_WRITE``: its connection would write, so it is not
        handed back as a read-only one, and closing it here would also drop the
        writer lock of its owner. Check ``available`` first to read through a
        connection that is open already.
        """
        if self._connection is not None:
            if not self._read_only:
                raise StateRefusal("IMAGE_STATE_OPEN_FOR_WRITE", "the state is open for writing")
            return True
        if not self.path.is_file():
            return False
        connection = None
        try:
            connection = sqlite3.connect(
                self.path.absolute().as_uri() + "?mode=ro", uri=True, timeout=5, isolation_level=None
            )
            connection.row_factory = sqlite3.Row
            version = _user_version(connection)
            if version == 0:
                connection.close()
                return False
            if version != SCHEMA_VERSION:
                raise StateRefusal("IMAGE_STATE_VERSION_UNSUPPORTED", f"schema {version}")
        except sqlite3.DatabaseError as error:
            if connection is not None:
                connection.close()
            if getattr(error, "sqlite_errorname", None) == "SQLITE_READONLY_ROLLBACK":
                # The journal is left as it is: only a writing command, under its lock, may roll it back.
                raise StateRefusal(STATE_RECOVERY_NEEDED, _RECOVERY_DETAIL) from None
            raise StateRefusal("IMAGE_STATE_UNREADABLE", type(error).__name__) from None
        except BaseException:
            if connection is not None:
                connection.close()
            raise
        self._connection = connection
        self._read_only = True
        return True

    def probe_for_write(self):
        """Say whether there is a state file to write, as ``connect_readonly`` does, and leave the state closed.

        A writing command calls this before it takes its locks, to refuse without creating anything when there is
        no state file. A file with a hot rollback journal (``IMAGE_STATE_RECOVERY_NEEDED`` on a read-only open) is
        a file to write: the command's own ``connect``, under the writer lock, rolls the journal back.
        """
        try:
            present = self.connect_readonly()
        except StateRefusal as refusal:
            if refusal.reason != STATE_RECOVERY_NEEDED:
                raise
            present = True
        self.close()
        return present

    def refuse_a_hot_journal(self):
        """Refuse ``IMAGE_STATE_RECOVERY_NEEDED`` when the file has a hot journal, through a separate read-only open.

        For a caller that holds the writer lock and must not roll a journal back (plain ``status``): it keeps its
        lock, and no connection is left open.
        """
        probe = ImageState(self.directory, clock=self._clock)
        try:
            probe.connect_readonly()
        finally:
            probe.close()

    def detached_copy(self):
        """A copy of the open database in memory, as an ``ImageState`` of its own: a view to plan against.

        The copy has no file and no writer lock, and a write to it changes nothing on disk, so a caller may
        resolve a journal row on it to see what the next write would see. It does not follow the file after
        this call, and the caller closes it; closing it leaves this state open. The data comes through this
        connection, so a read-only connection leaves the file, its directory and its lock as they were. A
        source that another process holds locked is refused as ``IMAGE_STATE_UNREADABLE``, as a read of it
        is: ``backup`` alone would retry it without end.
        """
        source = self._require()
        memory = sqlite3.connect(":memory:", isolation_level=None)
        memory.row_factory = sqlite3.Row
        try:
            source.backup(memory, progress=_give_up_on_a_locked_source)
        except sqlite3.DatabaseError as error:
            memory.close()
            raise StateRefusal("IMAGE_STATE_UNREADABLE", type(error).__name__) from None
        except BaseException:
            memory.close()
            raise
        copy = _DetachedState(self.directory, clock=self._clock)
        copy._connection = memory
        return copy

    def close(self):
        """Close the connection and release the writer lock. The lock is released even when the close raises."""
        connection, self._connection = self._connection, None
        try:
            if connection is not None:
                connection.close()
        finally:
            self.release_writer()

    @property
    def available(self):
        return self._connection is not None

    # -- writer exclusion ----------------------------------------------
    def acquire_writer(self):
        """Take this file's own writer lock or refuse without mutating."""
        if self._lock_fd is not None:
            return self
        lock_path = Path(str(self.path) + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            raise StateRefusal("IMAGE_STATE_LOCKED", str(lock_path)) from None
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
        connection = self._require()
        if self._in_transaction:
            yield connection
            return
        self._in_transaction = True
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            self._in_transaction = False

    # -- builds ---------------------------------------------------------
    def insert_build(
        self,
        *,
        build_id,
        deployment,
        client_token,
        basis_digest,
        source_sha,
        deadline_at,
        basis_file_hashes=None,
        **fields,
    ):
        """Insert a build in state ``building``; refuse a second active build.

        ``basis_file_hashes`` maps each basis path to the hex sha256 of the file's content, as ``image.file_hashes``
        gives it. It is stored once, as sorted JSON, and never changes: a stage that is done again recomputes the
        digest from it and reads no file. A row that no build made (an orphan, a pin record) has none. A map that
        ``build_file_hashes`` would refuse is refused here (``ValueError``) and nothing is written, so a map that is
        stored is a map that reads back.
        """
        _check_columns(fields, _BUILD_UPDATABLE)
        if basis_file_hashes is not None:
            _check_file_hashes(basis_file_hashes)
            fields["basis_file_hashes"] = json.dumps(basis_file_hashes, sort_keys=True)
        now = self._clock()
        values = {
            "id": build_id,
            "deployment": deployment,
            "client_token": client_token,
            "basis_digest": basis_digest,
            "source_sha": source_sha,
            "state": "building",
            "created_at": now,
            "updated_at": now,
            "deadline_at": deadline_at,
            **fields,
        }
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with self._write_active_guard():
            self._require().execute(f"INSERT INTO image_builds ({columns}) VALUES ({marks})", tuple(values.values()))
        return self.build(build_id)

    def advance_build(self, build_id, *, state=None, **fields):
        """Change the state and any of the updatable columns of one build."""
        _check_columns(fields, _BUILD_UPDATABLE)
        values = dict(fields)
        if state is not None:
            values["state"] = state
        values["updated_at"] = self._clock()
        assignments = ", ".join(f"{column} = ?" for column in values)
        with self._write_active_guard():
            cursor = self._require().execute(
                f"UPDATE image_builds SET {assignments} WHERE id = ?", (*values.values(), build_id)
            )
        if cursor.rowcount != 1:
            raise StateRefusal("IMAGE_BUILD_UNKNOWN", build_id)
        return self.build(build_id)

    def build(self, build_id):
        row = (
            self._require()
            .execute(f"SELECT {_BUILD_COLUMNS} FROM image_builds WHERE id = ?", (build_id,))
            .fetchone()
        )
        return _build(row) if row else None

    def active_build(self, deployment):
        """The one build of ``deployment`` in an active state, or ``None``."""
        row = (
            self._require()
            .execute(
                f"SELECT {_BUILD_COLUMNS} FROM image_builds WHERE deployment = ? AND state IN ({_ACTIVE_SQL})",
                (deployment,),
            )
            .fetchone()
        )
        return _build(row) if row else None

    def builds(self, deployment):
        """Every build of ``deployment``, oldest first."""
        rows = self._require().execute(
            f"SELECT {_BUILD_COLUMNS} FROM image_builds WHERE deployment = ? ORDER BY created_at, rowid", (deployment,)
        )
        return [_build(row) for row in rows]

    def archives_owed(self, deployment):
        """The builds of ``deployment`` that are over, name an archive and have not had it deleted.

        A terminal state, an ``archive_key`` and no ``archive_deleted_at``: the deletion stays owed until it
        succeeds, however many passes it takes and whatever the configuration says by then. A row that names a key
        without a bucket cannot be deleted from and is not listed: both are written together. The order is the turn:
        rows never tried first, then by ``archive_delete_seq``, which grows with every failed attempt whatever the
        clock does (the least recently tried first), then oldest first, so a deletion that stays refused goes behind
        the others.
        """
        rows = self._require().execute(
            f"SELECT {_BUILD_COLUMNS} FROM image_builds WHERE deployment = ? AND state NOT IN ({_ACTIVE_SQL})"
            " AND archive_key IS NOT NULL AND archive_key != '' AND archive_bucket IS NOT NULL"
            " AND archive_deleted_at IS NULL"
            " ORDER BY archive_delete_seq IS NOT NULL, archive_delete_seq, created_at, rowid",
            (deployment,),
        )
        return [_build(row) for row in rows]

    def builds_started_since(self, deployment, since):
        """How many builds of ``deployment``, in any state, started strictly after ``since``.

        ``since`` is epoch seconds. A build started exactly at ``since`` is not
        counted, which matches the minimum-interval check: a window that has
        run its full length is over. ``build_decision`` takes the count of the
        last day as ``builds_last_day``.
        """
        row = (
            self._require()
            .execute(
                "SELECT COUNT(*) FROM image_builds WHERE deployment = ? AND created_at > ?",
                (deployment, since),
            )
            .fetchone()
        )
        return row[0]

    def last_build(self, deployment):
        """The newest build of ``deployment`` by start time, in any state, or ``None``."""
        return self._newest_build(deployment)

    def last_failed_build(self, deployment):
        """The newest build of ``deployment`` in state ``failed``, or ``None``."""
        return self._newest_build(deployment, "failed")

    def candidate(self, deployment):
        """The newest build of ``deployment`` in state ``candidate``, or ``None``.

        This is the state alone. A build that an earlier pass marked unusable
        is not told apart here.
        """
        return self._newest_build(deployment, "candidate")

    def verified_candidate(self, deployment):
        """The newest ``candidate`` of ``deployment`` that has a ``verified_at``, or ``None``.

        An orphan image is recorded as a candidate that nobody verified, and it
        can be the newest one. A caller that needs a candidate that is fit to
        protect or to promote asks here, not at ``candidate``.
        """
        row = (
            self._require()
            .execute(
                f"SELECT {_BUILD_COLUMNS} FROM image_builds WHERE deployment = ? AND state = 'candidate'"
                " AND verified_at IS NOT NULL ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (deployment,),
            )
            .fetchone()
        )
        return _build(row) if row else None

    def insert_orphan(self, *, build_id, deployment, basis_digest, source_sha, image_id, created_at, reason_code):
        """Record an image that has no build row as a ``candidate`` that nobody verified.

        ``build_id`` is the id the image's tags name, so the same image is never
        recorded twice. ``created_at`` is the provider's creation time of the
        image (``0.0`` when it gave none): the row must not look like a build that
        started now, because the daily cap and the minimum interval count the
        start times of rows. The row is not active, so it cannot meet the
        ``one_active`` index, and ``verified_at`` stays empty, so nothing treats
        it as verified. The client token is derived from the id and cannot meet
        the token of a real build.

        The check for an existing row and the insert run in one transaction, which
        joins the caller's when there is one, and the insert goes through the guard
        of the other writers. A row with that id already there, an orphan or a real
        build, is refused as ``IMAGE_BUILD_EXISTS`` and nothing is written.
        """
        now = self._clock()
        values = {
            "id": build_id,
            "deployment": deployment,
            "client_token": f"orphan:{build_id}",
            "basis_digest": basis_digest,
            "source_sha": source_sha,
            "image_id": image_id,
            "state": "candidate",
            "reason_code": reason_code,
            "created_at": created_at,
            "updated_at": now,
            "deadline_at": created_at,
        }
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        with self.transaction():
            if self.build(build_id) is not None:
                raise StateRefusal("IMAGE_BUILD_EXISTS", build_id)
            with self._write_active_guard():
                self._require().execute(
                    f"INSERT INTO image_builds ({columns}) VALUES ({marks})", tuple(values.values())
                )
            return self.build(build_id)

    def version_owner(self, deployment, version):
        """The newest ``candidate`` or ``promoted`` row that owns launch-template ``version``, or ``None``.

        A failed build never owns a version: a drifted version is unusable. A pin
        record (see ``insert_pin_record``) owns the version of a hand-set pin.
        """
        row = (
            self._require()
            .execute(
                f"SELECT {_BUILD_COLUMNS} FROM image_builds WHERE deployment = ? AND template_version = ?"
                " AND state IN ('candidate', 'promoted') ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (deployment, version),
            )
            .fetchone()
        )
        return _build(row) if row else None

    def insert_pin_record(self, *, deployment, version, image_id):
        """Record the image behind a pin that no build owns, as a ``promoted`` row; return the row.

        The row is ``pin-<version>``. It starts with no verification, so it
        proves nothing until ``record_verification`` stamps it. ``created_at`` is
        ``0.0``, so the daily cap and the minimum interval never count it (as
        with an orphan), and it is not active, so it cannot meet the
        ``one_active`` index. A second call for the same version returns the row
        that exists.
        """
        build_id = f"{PIN_RECORD_PREFIX}{version}"
        existing = self.build(build_id)
        if existing is not None:
            return existing
        values = {
            "id": build_id,
            "deployment": deployment,
            "client_token": f"pin:{version}",
            "basis_digest": "",
            "source_sha": "",
            "image_id": image_id,
            "template_version": version,
            "state": "promoted",
            "reason_code": PIN_RECORD_REASON,
            "created_at": 0.0,
            "updated_at": self._clock(),
            "deadline_at": 0.0,
        }
        columns = ", ".join(values)
        marks = ", ".join("?" for _ in values)
        self._require().execute(f"INSERT INTO image_builds ({columns}) VALUES ({marks})", tuple(values.values()))
        return self.build(build_id)

    def record_verification(self, build_id, *, image_state, template_version_exists, drift_result, verified_at):
        """Replace the verification evidence of one row and nothing else.

        ``updated_at`` stays as it was: for a candidate it is the moment the
        build ended, which ``promote`` reports as the build duration.
        """
        cursor = self._require().execute(
            "UPDATE image_builds SET image_state = ?, template_version_exists = ?, drift_result = ?,"
            " verified_at = ? WHERE id = ?",
            (image_state, template_version_exists, drift_result, verified_at, build_id),
        )
        if cursor.rowcount != 1:
            raise StateRefusal("IMAGE_BUILD_UNKNOWN", build_id)
        return self.build(build_id)

    def mark_archive_deleted(self, build_id, deleted_at):
        """Record that the delete of one row's archive succeeded, and change nothing else.

        ``updated_at`` stays as it was, as ``record_verification`` leaves it: for a candidate it is the moment the
        build ended, which ``promote`` reports as the build duration, and a deletion that a later pass retries must
        not move it.
        """
        cursor = self._require().execute(
            "UPDATE image_builds SET archive_deleted_at = ? WHERE id = ?", (deleted_at, build_id)
        )
        if cursor.rowcount != 1:
            raise StateRefusal("IMAGE_BUILD_UNKNOWN", build_id)
        return self.build(build_id)

    def mark_archive_delete_tried(self, build_id, tried_at):
        """Record a deletion attempt that failed, and change nothing else (``updated_at`` stays).

        The attempt takes the next place in ``archive_delete_seq``: one more than the largest place of any row, set
        by the one statement that records the time. The order of the owed rows follows it, so a clock that moves
        back, or a time that is wrong, does not change the turn. ``tried_at`` is for diagnosis.
        """
        cursor = self._require().execute(
            "UPDATE image_builds SET archive_delete_tried_at = ?,"
            " archive_delete_seq = (SELECT COALESCE(MAX(archive_delete_seq), 0) + 1 FROM image_builds)"
            " WHERE id = ?",
            (tried_at, build_id),
        )
        if cursor.rowcount != 1:
            raise StateRefusal("IMAGE_BUILD_UNKNOWN", build_id)
        return self.build(build_id)

    def _newest_build(self, deployment, state=None):
        clause, arguments = ("", (deployment,)) if state is None else (" AND state = ?", (deployment, state))
        row = (
            self._require()
            .execute(
                f"SELECT {_BUILD_COLUMNS} FROM image_builds WHERE deployment = ?{clause}"
                " ORDER BY created_at DESC, rowid DESC LIMIT 1",
                arguments,
            )
            .fetchone()
        )
        return _build(row) if row else None

    @contextmanager
    def _write_active_guard(self):
        """Report the ``one_active`` index as a named refusal, not a raw error."""
        try:
            yield
        except sqlite3.IntegrityError as error:
            if "image_builds.deployment" in str(error):
                raise StateRefusal("IMAGE_BUILD_ALREADY_ACTIVE") from None
            raise

    # -- promotion journal ----------------------------------------------
    def journal_insert(
        self,
        *,
        kind,
        old_pin,
        new_pin,
        old_file_sha256,
        new_file_sha256,
        backup_name,
        backup_sha256,
        contained_pin,
        candidate_id=None,
    ):
        """Record a ``pending`` journal row. The caller commits it before the rename."""
        now = self._clock()
        cursor = self._require().execute(
            "INSERT INTO promotion_journal (kind, status, old_pin, new_pin, old_file_sha256,"
            " new_file_sha256, candidate_id, backup_name, backup_sha256, contained_pin,"
            " created_at, updated_at) VALUES (?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                old_pin,
                new_pin,
                old_file_sha256,
                new_file_sha256,
                candidate_id,
                backup_name,
                backup_sha256,
                contained_pin,
                now,
                now,
            ),
        )
        return self.journal(cursor.lastrowid)

    def journal_complete(self, journal_id):
        return self._journal_resolve(journal_id, "complete")

    def journal_abort(self, journal_id):
        return self._journal_resolve(journal_id, "aborted")

    def _journal_resolve(self, journal_id, status):
        cursor = self._require().execute(
            "UPDATE promotion_journal SET status = ?, updated_at = ? WHERE id = ? AND status = 'pending'",
            (status, self._clock(), journal_id),
        )
        if cursor.rowcount != 1:
            raise StateRefusal("IMAGE_JOURNAL_NOT_PENDING", str(journal_id))
        return self.journal(journal_id)

    def journal(self, journal_id):
        row = self._require().execute("SELECT * FROM promotion_journal WHERE id = ?", (journal_id,)).fetchone()
        return _journal_row(row) if row else None

    def _refuse_a_journal_outside_the_schema(self):
        """Refuse when any row's kind or status is outside the schema.

        A query that selects by status or kind would skip such a row, and a damaged ``pending`` row that is skipped
        is a promotion that nothing resolves and a rollback target that retention does not protect. The refusal
        names the row, never the value.
        """
        kinds = ", ".join("?" for _ in JOURNAL_KINDS)
        statuses = ", ".join("?" for _ in JOURNAL_STATUSES)
        row = (
            self._require()
            .execute(
                "SELECT id FROM promotion_journal WHERE typeof(kind) != 'text' OR typeof(status) != 'text'"
                f" OR kind NOT IN ({kinds}) OR status NOT IN ({statuses}) ORDER BY id LIMIT 1",
                (*JOURNAL_KINDS, *JOURNAL_STATUSES),
            )
            .fetchone()
        )
        if row is not None:
            raise StateRefusal("IMAGE_STATE_UNREADABLE", f"promotion journal row {int(row['id'])} is malformed")

    def journal_check(self):
        """Refuse unless every journal row is one this module writes; ``IMAGE_STATE_UNREADABLE`` names the first.

        An applying run checks the whole journal before its pass, so a damaged completed row that retention or
        cleanup would read later stops the run before any client is built or anything in the account changes.
        """
        self._refuse_a_journal_outside_the_schema()
        for row in self._require().execute("SELECT * FROM promotion_journal ORDER BY id"):
            _journal_row(row)

    def pending_journal_readable(self):
        """The ``pending`` rows that are well formed, oldest first, without refusing for any other row.

        Only for a report that goes with a refusal: a decision reads ``pending_journal``, which refuses instead.
        """
        rows = self._require().execute("SELECT * FROM promotion_journal WHERE status = 'pending' ORDER BY id")
        readable = []
        for row in rows:
            try:
                readable.append(_journal_row(row))
            except StateRefusal:
                continue
        return readable

    def pending_journal(self):
        """Every ``pending`` row, oldest first."""
        self._refuse_a_journal_outside_the_schema()
        rows = self._require().execute("SELECT * FROM promotion_journal WHERE status = 'pending' ORDER BY id")
        return [_journal_row(row) for row in rows]

    def journal_last_complete(self, kind=None):
        """The newest ``complete`` row, or ``None``: its ``old_pin`` is the pin it replaced.

        Without ``kind`` the row is of either kind, which is what the deletion
        rule needs. A rollback asks for ``kind="promotion"``.
        """
        self._refuse_a_journal_outside_the_schema()
        clause, arguments = ("", ()) if kind is None else (" AND kind = ?", (kind,))
        row = (
            self._require()
            .execute(
                f"SELECT * FROM promotion_journal WHERE status = 'complete'{clause} ORDER BY id DESC LIMIT 1",
                arguments,
            )
            .fetchone()
        )
        return _journal_row(row) if row else None

    def journal_since_complete(self):
        """Every row newer than the newest ``complete`` row, of any status and kind, oldest first.

        Every row when no row is complete. A row that was resolved ``aborted`` still names the two pins that its write
        was about to change, and the deployment file can still carry the new one: a pass that reads a stale file
        resolves a write that renamed the file but never completed its row as ``aborted``. A later write that fails
        through the same stale file leaves a second such row, and the live pin is then named only by the first. Until
        a row completes, no read says which of these pins is live, so the deletion rule protects them all. Only failed
        promotions since the last one that completed add rows here.
        """
        self._refuse_a_journal_outside_the_schema()
        rows = self._require().execute(
            # With no complete row every row counts, whatever its id: a fallback id such as 0 would skip a row at or
            # below it.
            "SELECT * FROM promotion_journal WHERE NOT EXISTS ("
            "SELECT 1 FROM promotion_journal WHERE status = 'complete') OR id > ("
            "SELECT MAX(id) FROM promotion_journal WHERE status = 'complete') ORDER BY id"
        )
        return [_journal_row(row) for row in rows]

    # -- observed pins ----------------------------------------------------
    def pin_last(self):
        """The newest pin observation, or ``None`` before the first."""
        row = self._require().execute("SELECT * FROM pin_log ORDER BY id DESC LIMIT 1").fetchone()
        return PinObservation(row["pin_version"], row["image_id"], row["observed_at"]) if row else None

    def pin_for_version(self, pin_version):
        """The newest observation of ``pin_version``, or ``None`` when it was never observed."""
        row = (
            self._require()
            .execute("SELECT * FROM pin_log WHERE pin_version = ? ORDER BY id DESC LIMIT 1", (pin_version,))
            .fetchone()
        )
        return PinObservation(row["pin_version"], row["image_id"], row["observed_at"]) if row else None

    def pin_observe(self, pin_version, image_id):
        """Log that the pin ``pin_version`` names ``image_id``, unless the newest row already says so.

        The log records changes, not passes, so it stays as short as the pin's
        history. The result is true when a row was added.
        """
        with self.transaction() as connection:
            last = self.pin_last()
            if last is not None and (last.pin_version, last.image_id) == (pin_version, image_id):
                return False
            connection.execute(
                "INSERT INTO pin_log (pin_version, image_id, observed_at) VALUES (?, ?, ?)",
                (pin_version, image_id, self._clock()),
            )
            return True

    # -- control --------------------------------------------------------
    def control_get(self):
        row = self._require().execute("SELECT * FROM control WHERE id = 1").fetchone()
        return Control(
            consecutive_failures=row["consecutive_failures"],
            cooldown_until=row["cooldown_until"],
            blocked=bool(row["blocked"]),
            last_check_at=row["last_check_at"],
        )

    def control_set(self, **fields):
        _check_columns(fields, _CONTROL_UPDATABLE)
        if not fields:
            return self.control_get()
        assignments = ", ".join(f"{column} = ?" for column in fields)
        self._require().execute(f"UPDATE control SET {assignments} WHERE id = 1", tuple(fields.values()))
        return self.control_get()

    def record_check_time(self, now):
        """Write ``control.last_check_at`` and read nothing back, so the result reflects the write alone."""
        self._require().execute("UPDATE control SET last_check_at = ? WHERE id = 1", (now,))

    def _require(self):
        if self._connection is None:
            raise StateRefusal("IMAGE_STATE_UNAVAILABLE")
        return self._connection


def _journal_row(row):
    """A ``Journal`` from a row, or the refusal of a row whose pins or names are not what this module writes.

    SQLite's ``INTEGER`` and ``TEXT`` affinities do not reject other types, so a hand-edited or damaged file can
    hold text or a blob where a pin belongs, a blob where a hash belongs, or a kind or a status outside the
    schema. Every column is checked for the type that this module stores in it. Such a value is never passed on:
    it would reach a detail or the output verbatim, or compare unequal to every hash and change a resolution. The
    refusal names no value.
    """
    data = dict(row)
    pins_ok = all(type(data[key]) is int and data[key] >= 1 for key in ("old_pin", "new_pin", "contained_pin"))
    texts = ("kind", "status", "old_file_sha256", "new_file_sha256", "backup_name", "backup_sha256")
    texts_ok = all(type(data[key]) is str for key in texts)
    texts_ok = texts_ok and (data["candidate_id"] is None or type(data["candidate_id"]) is str)
    texts_ok = texts_ok and all(type(data[key]) in (int, float) for key in ("created_at", "updated_at"))
    # The schema's CHECK holds kind and status to these values, but a file written without it, or with checks
    # turned off, need not.
    enums_ok = texts_ok and data["kind"] in JOURNAL_KINDS and data["status"] in JOURNAL_STATUSES
    if not (pins_ok and enums_ok):
        raise StateRefusal("IMAGE_STATE_UNREADABLE", f"promotion journal row {int(data['id'])} is malformed")
    return Journal(**data)


class _DetachedState(ImageState):
    """The copy that ``detached_copy`` returns.

    It has no other writer, so it takes no lock and never opens the file: ``connect``, ``connect_readonly`` and
    ``acquire_writer`` do nothing.
    """

    def connect(self):
        return self  # a closed copy stays closed: reopening would open the file that this one was copied from

    def acquire_writer(self):
        return self  # there is no writer to exclude, and the lock file belongs to the file

    def connect_readonly(self):
        return self._connection is not None  # never the file: a closed copy stays closed


def _give_up_on_a_locked_source(status, remaining, total):
    """The ``progress`` callback of ``backup``, which retries a locked source until it is free. A read gives up."""
    if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        raise sqlite3.OperationalError("database is locked")


def _user_version(connection):
    return connection.execute("PRAGMA user_version").fetchone()[0]


def _check_columns(fields, allowed):
    unknown = sorted(set(fields) - set(allowed))
    if unknown:
        raise ValueError("unknown image state column: " + ", ".join(unknown))


def _build(row):
    values = dict(row)
    raw = values["basis_file_hashes"]
    if raw is not None:
        # The bytes of a text value (``_BUILD_COLUMNS``). Text that is no UTF-8 reads as no hashes, which
        # ``build_file_hashes`` refuses by row; the decoding is as strict as SQLite's own.
        try:
            values["basis_file_hashes"] = raw.decode("utf-8")
        except UnicodeDecodeError:
            values["basis_file_hashes"] = None
    return Build(**values)


_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _decode_file_hashes(text):
    """Decode the JSON text of a hash map, and refuse (``ValueError``) a name that two members share.

    ``json.loads`` keeps the last of the members that share a name, so a map that names a path twice would read as
    the one it ends with, and a first value that is no hash would never be seen. The names are compared as decoded,
    so a name that a JSON escape spells another way is the same name.
    """

    def one_member_per_name(members):
        names = [name for name, _ in members]
        if len(set(names)) != len(names):
            raise ValueError("a member name occurs twice")
        return dict(members)

    return json.loads(text, object_pairs_hook=one_member_per_name)


def _check_file_hashes(hashes):
    """Refuse (``ValueError``) anything but a ``path -> 64 lower-case hex`` mapping of paths that can be basis paths.

    The configuration is the only source of a basis path, so the paths are checked by the rules that it applies to
    ``image.source.basis_paths`` (``_image_basis_paths``): a non-empty list of non-empty paths with no control
    character, no ``..`` and no leading ``/``, and no more of them than it takes. A path that it would refuse was
    never the input of a build. Nor was a path that is no text in UTF-8, a lone surrogate: its file is TOML, which
    cannot spell one, and the rules do not name it. ``str.encode`` raises an error that names the character, so it is
    caught here, and the error that leaves holds no path.
    """
    ok = isinstance(hashes, dict)
    ok = ok and all(isinstance(value, str) and _SHA256_HEX.fullmatch(value) for value in hashes.values())
    if ok:
        try:
            _image_basis_paths({"basis_paths": list(hashes)}, "basis_file_hashes", required=True)
            for path in hashes:
                path.encode("utf-8")
        except (ConfigRefusal, UnicodeEncodeError):
            ok = False
    if not ok:
        raise ValueError("basis_file_hashes must map each basis path to a lower-case hex sha256")


def build_file_hashes(build):
    """The basis-file hashes of a build row, or ``IMAGE_STATE_UNREADABLE`` when the row has none or they are damaged.

    A row that was inserted for a build always has them. A hand-edited or damaged file can hold anything in the
    column (text that is no UTF-8 and a value that is no text included, which every reader hands over as ``None``),
    so the text is parsed and checked for the shape that ``insert_build`` writes: each path named once, and each path
    one that the configuration could hold. A path that it could never hold is damage. It must not read as a change
    of the inputs, which ends the build and deletes its archive. The refusal names the row, never the value.

    The decoder raises a ``ValueError`` for a JSON error, and a ``RecursionError`` (which is no ``ValueError``) for a
    value nested deeper than it allows. Both give this refusal, and neither brings the value with it.
    """
    refusal = StateRefusal("IMAGE_STATE_UNREADABLE", f"build row {build.id} holds no valid basis_file_hashes")
    text = build.basis_file_hashes
    if type(text) is not str:
        raise refusal
    try:
        hashes = _decode_file_hashes(text)
        _check_file_hashes(hashes)
    except (ValueError, RecursionError):
        raise refusal from None
    return hashes
