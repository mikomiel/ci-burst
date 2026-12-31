import random
import shutil
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from unittest import mock
from pathlib import Path

from ci_burst.controller import _sha256
from ci_burst.errors import StateRefusal
from ci_burst.ledger import FLEET_RETENTION_SECONDS, NONTERMINAL, SCHEMA_VERSION, TERMINAL, Ledger, current_window


class LedgerTestCase(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / "state.sqlite3"
        self.clock_now = 1_800_000_000.0
        self.ledger = Ledger(self.path, clock=lambda: self.clock_now).connect()

    def tearDown(self):
        self.ledger.close()

    def add(self, **overrides):
        operation_id = overrides.pop("operation_id", "op-" + str(len(self.ledger.operations())))
        values = {
            "operation_id": operation_id,
            "client_token": overrides.pop("client_token", "ci-burst-" + operation_id),
            "request": {"LaunchTemplate": {"Version": "3"}},
            "request_sha256": "0" * 64,
            "expires_at": self.clock_now + 3600,
            "reservation_micros": 20_000_000,
            "window_start": current_window(self.clock_now, 86400),
            "region": "eu-central-1",
            "account": "111122223333",
            "admitted_lifetime_seconds": 3600,
        }
        values.update(overrides)
        with self.ledger.transaction():
            return self.ledger.new_operation(**values)


class FirstInitializationTests(unittest.TestCase):
    def test_an_interrupted_first_initialization_can_be_repeated(self):
        # Refusing one statement stops the script with every earlier one already run.
        steps = (
            (sqlite3.SQLITE_CREATE_TABLE, "operations"),
            (sqlite3.SQLITE_CREATE_INDEX, "operations_state"),
            (sqlite3.SQLITE_CREATE_INDEX, "operations_window"),
            (sqlite3.SQLITE_CREATE_TABLE, "fleet_observations"),
            (sqlite3.SQLITE_PRAGMA, "user_version"),
        )
        real_connect = sqlite3.connect
        for action, name in steps:
            with self.subTest(refused=name), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "state.sqlite3"

                def authorize(code, first, second, *_):
                    refused = code == action and first == name
                    # Reading user_version has no value and must still work.
                    if refused and (code != sqlite3.SQLITE_PRAGMA or second is not None):
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                def connect(*args, **kwargs):
                    connection = real_connect(*args, **kwargs)
                    connection.set_authorizer(authorize)
                    return connection

                with mock.patch("ci_burst.ledger.sqlite3.connect", connect):
                    with self.assertRaises(StateRefusal) as refusal:
                        Ledger(path).connect()
                self.assertEqual(refusal.exception.reason, "STATE_UNREADABLE")

                ledger = Ledger(path).connect()
                self.addCleanup(ledger.close)
                self.assertEqual(ledger.version, SCHEMA_VERSION)
                self.assertEqual(ledger.operations(), [])


class SchemaTests(LedgerTestCase):
    def test_round_trip(self):
        operation = self.add()
        self.assertEqual(operation.state, "intent")
        self.assertEqual(operation.region, "eu-central-1")
        self.assertEqual(operation.account, "111122223333")
        self.assertEqual(self.ledger.operation(operation.id).client_token, "ci-burst-op-0")
        self.assertEqual(self.ledger.operation_by_token("ci-burst-op-0").id, operation.id)

    def test_a_written_request_has_its_hash_until_one_of_them_changes(self):
        request = {"Placement": {"AvailabilityZone": "a"}, "LaunchTemplate": {"Version": "3"}, "Name": "\u017c"}
        operation = self.add(request=request, request_sha256=_sha256(request))
        self.assertTrue(operation.request_intact())
        request["Placement"]["AvailabilityZone"] = "b"
        with self.ledger.transaction():
            self.ledger.advance_operation(
                operation.id, request=request, request_sha256=_sha256(request), client_token="ci-burst-next"
            )
        advanced = self.ledger.operation(operation.id)
        self.assertNotEqual(advanced.request_json, operation.request_json)
        self.assertTrue(advanced.request_intact())
        self.assertFalse(replace(advanced, request_json=operation.request_json).request_intact())
        self.assertFalse(replace(advanced, request_sha256=operation.request_sha256).request_intact())

    def test_a_new_admission_stores_an_explicit_zero_backfill_flag(self):
        operation = self.add()
        self.assertEqual(operation.admitted_inputs_backfilled, 0)
        connection = sqlite3.connect(self.path)
        self.addCleanup(connection.close)
        row = connection.execute(
            "SELECT admitted_inputs_backfilled FROM operations WHERE id = ?", (operation.id,)
        ).fetchone()
        self.assertEqual(row[0], 0)

    def test_a_new_operation_records_the_lifetime_it_was_admitted_under(self):
        operation = self.add(admitted_lifetime_seconds=1800)
        self.assertEqual(operation.admitted_lifetime_seconds, 1800)
        connection = sqlite3.connect(self.path)
        self.addCleanup(connection.close)
        row = connection.execute(
            "SELECT admitted_lifetime_seconds FROM operations WHERE id = ?", (operation.id,)
        ).fetchone()
        self.assertEqual(row[0], 1800)
        self.assertEqual(self.add().admitted_lifetime_seconds, 3600)

    def test_a_new_operation_must_state_its_lifetime(self):
        with self.assertRaises(TypeError):
            with self.ledger.transaction():
                self.ledger.new_operation(
                    operation_id="no-lifetime",
                    client_token="ci-burst-no-lifetime",
                    request={},
                    request_sha256="0" * 64,
                    expires_at=self.clock_now + 60,
                    reservation_micros=1,
                    window_start=current_window(self.clock_now, 86400),
                    region="eu-central-1",
                    account="111122223333",
                )

    def test_restart_preserves_operations(self):
        operation = self.add()
        self.ledger.set_state(operation.id, "running", instance_id="i-1")
        path, clock = self.path, (lambda: self.clock_now)
        self.ledger.close()
        reopened = Ledger(path, clock=clock).connect()
        self.addCleanup(reopened.close)
        restored = reopened.operation(operation.id)
        self.assertEqual(restored.state, "running")
        self.assertEqual(restored.instance_id, "i-1")

    def test_missing_database_is_not_created_for_reading(self):
        path = Path(self._directory.name) / "absent.sqlite3"
        ledger = Ledger(path).connect(create=False)
        self.assertFalse(ledger.available)
        self.assertFalse(path.exists())

    def test_read_only_connection_uses_the_same_file_for_special_characters(self):
        path = Path(self._directory.name) / "state#pilot.sqlite3"
        writable = Ledger(path, clock=lambda: self.clock_now).connect()
        with writable.transaction():
            writable.new_operation(
                operation_id="special",
                client_token="ci-burst-special",
                request={"seed": True},
                request_sha256="0" * 64,
                expires_at=self.clock_now + 60,
                reservation_micros=1,
                window_start=current_window(self.clock_now, 86400),
                region="eu-central-1",
                account="111122223333",
                admitted_lifetime_seconds=3600,
            )
        writable.close()
        reader = Ledger(path, clock=lambda: self.clock_now).connect(create=False, read_only=True)
        self.addCleanup(reader.close)
        self.assertEqual([operation.id for operation in reader.operations()], ["special"])

    def test_read_only_observation_writes_no_files(self):
        path = Path(self._directory.name) / "existing.sqlite3"
        writable = Ledger(path, clock=lambda: self.clock_now).connect()
        with writable.transaction():
            writable.new_operation(
                operation_id="one",
                client_token="ci-burst-one",
                request={},
                request_sha256="0" * 64,
                expires_at=self.clock_now + 60,
                reservation_micros=1,
                window_start=current_window(self.clock_now, 86400),
                region="eu-central-1",
                account="111122223333",
                admitted_lifetime_seconds=3600,
            )
        writable.close()
        before = sorted(item.name for item in Path(self._directory.name).iterdir())
        reader = Ledger(path, clock=lambda: self.clock_now).connect(create=False, read_only=True)
        reader.operations()
        reader.close()
        self.assertEqual(before, sorted(item.name for item in Path(self._directory.name).iterdir()))

    def test_corrupt_database_is_refused(self):
        bad = Path(self._directory.name) / "corrupt.sqlite3"
        bad.write_bytes(b"not a database")
        with self.assertRaises(StateRefusal) as raised:
            Ledger(bad).connect()
        self.assertEqual(raised.exception.reason, "STATE_UNREADABLE")

    def test_a_refused_read_only_connect_closes_its_connection(self):
        bad = Path(self._directory.name) / "corrupt.sqlite3"
        bad.write_bytes(b"not a database")
        real_connect, opened = sqlite3.connect, []

        def connect(*args, **kwargs):
            opened.append(real_connect(*args, **kwargs))
            return opened[-1]

        with mock.patch("sqlite3.connect", connect), self.assertRaises(StateRefusal) as raised:
            Ledger(bad).connect(create=False, read_only=True)
        self.assertEqual(raised.exception.reason, "STATE_UNREADABLE")
        # Python 3.12 does not warn about an unclosed connection, so ask the connection itself.
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

    def test_unsupported_schema_version_is_refused(self):
        versioned = Path(self._directory.name) / "versioned.sqlite3"
        connection = sqlite3.connect(versioned)
        connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
        connection.commit()
        connection.close()
        with self.assertRaises(StateRefusal) as raised:
            Ledger(versioned).connect()
        self.assertEqual(raised.exception.reason, "STATE_VERSION_UNSUPPORTED")


class TransactionTests(LedgerTestCase):
    def test_rollback_removes_the_operation(self):
        with self.assertRaises(RuntimeError):
            with self.ledger.transaction():
                self.add(operation_id="rolled-back")
                raise RuntimeError("boom")
        self.assertIsNone(self.ledger.operation("rolled-back"))

    def test_second_writer_is_refused(self):
        self.ledger.acquire_writer()
        other = Ledger(self.path).connect()
        self.addCleanup(other.close)
        with self.assertRaises(StateRefusal) as raised:
            other.acquire_writer()
        self.assertEqual(raised.exception.reason, "WRITER_LOCKED")

    def test_writer_lock_is_released(self):
        self.ledger.acquire_writer()
        self.ledger.release_writer()
        other = Ledger(self.path).connect()
        self.addCleanup(other.close)
        other.acquire_writer()


class CommitmentTests(LedgerTestCase):
    """The window totals a fixed worst case until an operation is resolved."""

    class StubCost:
        #: A model-wide buffer that must never reach a window total: every
        #: operation carries the buffer recorded at its own admission.
        buffer_micros = 999_999_999

        def accrued_micros(self, operation, now):
            return 0

        def remaining_micros(self, operation, now):
            return operation.reservation_micros

        def buffer_for(self, operation):
            return operation.admitted_buffer_micros or 0

        def committed_micros(self, operation, now):
            if operation.state in TERMINAL:
                return self.accrued_micros(operation, now)
            return self.remaining_micros(operation, now) + self.buffer_for(operation)

    def totals(self, window):
        return self.ledger.window_totals(window, self.StubCost(), self.clock_now, 86400)

    def add_yesterday(self, **overrides):
        """Add an operation that was admitted one day, and so one window, ago."""
        now, self.clock_now = self.clock_now, self.clock_now - 86400
        try:
            return self.add(**overrides)
        finally:
            self.clock_now = now

    def test_current_window_commitment_is_counted(self):
        window = current_window(self.clock_now, 86400)
        self.add(operation_id="a", reservation_micros=1_000_000, window_start=window)
        self.add(operation_id="b", reservation_micros=2_000_000, window_start=window)
        totals = self.totals(window)
        self.assertEqual(totals["committed"], 3_000_000)
        self.assertEqual(totals["spend"], 0)

    def test_completed_spend_from_an_earlier_window_is_not_consumed_again(self):
        operation = self.add_yesterday(operation_id="old", reservation_micros=5_000_000)
        # While the operation is outstanding its worst case is still carryover.
        self.assertEqual(self.totals(current_window(self.clock_now, 86400))["committed"], 5_000_000)
        self.ledger.set_state(operation.id, "terminal")
        self.assertEqual(self.totals(current_window(self.clock_now, 86400))["committed"], 0)

    def test_outstanding_operation_carries_into_the_next_window(self):
        self.add_yesterday(operation_id="carry", reservation_micros=5_000_000)
        self.assertEqual(self.totals(current_window(self.clock_now, 86400))["committed"], 5_000_000)

    def test_restart_does_not_reset_the_commitment(self):
        window = current_window(self.clock_now, 86400)
        self.add(operation_id="a", reservation_micros=4_000_000, window_start=window)
        path, clock = self.path, (lambda: self.clock_now)
        self.ledger.close()
        reopened = Ledger(path, clock=clock).connect()
        self.addCleanup(reopened.close)
        self.assertEqual(
            reopened.window_totals(window, self.StubCost(), self.clock_now, 86400)["committed"], 4_000_000
        )

    def test_a_real_model_keeps_accrued_cost_in_its_own_window(self):
        from ci_burst.cost import CostModel

        # Five minutes into a window, with a worker that started ten minutes ago.
        window = current_window(self.clock_now, 86400)
        now, earlier = window + 300, window - 86400
        self.clock_now = now - 600
        model = CostModel(
            price_cap_micros=200_000,
            incidental_per_hour_micros=0,
            max_lifetime_seconds=3600,
            buffer_micros=50_000,
        )
        operation = self.add(operation_id="live", reservation_micros=250_000, window_start=earlier)
        self.ledger.set_instance(operation.id, "i-live")
        self.ledger.set_launch_time(operation.id, now - 600)
        self.ledger.set_state(operation.id, "running", instance_id="i-live")
        earlier_totals = self.ledger.window_totals(earlier, model, now, 86400)
        self.assertEqual(earlier_totals["spend"], 33_334)
        self.assertEqual(earlier_totals["committed"], 250_001)
        current_totals = self.ledger.window_totals(window, model, now, 86400)
        self.assertEqual(current_totals["spend"], 0)
        self.assertEqual(current_totals["committed"], 216_667)

    def test_each_operation_carries_its_own_recorded_buffer(self):
        window = current_window(self.clock_now, 86400)
        self.add(
            operation_id="a", reservation_micros=1_000_000, window_start=window,
            admitted_buffer_micros=1_000,
        )
        self.add(
            operation_id="b", reservation_micros=2_000_000, window_start=window,
            admitted_buffer_micros=3_000,
        )
        self.assertEqual(self.totals(window)["committed"], 3_004_000)

    def test_an_operation_without_a_recorded_buffer_adds_none(self):
        window = current_window(self.clock_now, 86400)
        self.add(operation_id="a", reservation_micros=1_000_000, window_start=window)
        self.assertEqual(self.totals(window)["committed"], 1_000_000)

    def test_window_rollover_changes_the_anchor(self):
        self.assertNotEqual(
            current_window(1_800_000_000.0, 86400),
            current_window(1_800_000_000.0 + 86400, 86400),
        )


V1_SCHEMA = """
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
        detail TEXT NOT NULL DEFAULT ''
    );
    CREATE INDEX operations_state ON operations (state);
    PRAGMA user_version = 1;
"""

V2_SCHEMA = """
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
        settled_at REAL
    );
    CREATE INDEX operations_state ON operations (state);
    CREATE INDEX operations_window ON operations (reservation_window);
    PRAGMA user_version = 2;
"""

V3_SCHEMA = """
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
        admitted_inputs_backfilled INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX operations_state ON operations (state);
    CREATE INDEX operations_window ON operations (reservation_window);
    PRAGMA user_version = 3;
"""

V4_SCHEMA = V3_SCHEMA.replace("PRAGMA user_version = 3;", "") + """
    CREATE TABLE fleet_observations (
        observed_at REAL PRIMARY KEY,
        contract TEXT NOT NULL,
        running_attempts INTEGER NOT NULL,
        active_registrations INTEGER NOT NULL,
        offline_registrations INTEGER NOT NULL
    );
    PRAGMA user_version = 4;
"""

V1_COLUMNS = (
    "id, client_token, state, created_at, updated_at, expires_at, reservation_micros,"
    " reservation_window, region, account, request_json, request_sha256, instance_id, detail"
)
V2_COLUMNS = V1_COLUMNS + ", price_micros, launch_time, settled_micros, settled_at"
V3_COLUMNS = V2_COLUMNS + ", admitted_incidental_per_hour_micros, admitted_buffer_micros, admitted_inputs_backfilled"


class MigrationTests(unittest.TestCase):
    """An earlier file upgrades once, after a verified copy, without losing state."""

    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / "state.sqlite3"
        self.now = 1_800_000_000.0
        self._write(1)

    def _rows(self, version):
        terminal = (
            "old-op", "ci-burst-old", "terminal", self.now - 600, self.now - 300, self.now - 60,
            170000, current_window(self.now, 86400), "eu-central-1", "111122223333", "{}", "0" * 64,
            "i-old", "",
        )
        nonterminal = (
            "live-op", "ci-burst-live", "running", self.now - 300, self.now - 100, self.now + 3300,
            170000, current_window(self.now, 86400), "eu-central-1", "111122223333", "{}",
            # The published SHA-256 of the text above, so a change of the hash or its encoding shows here.
            "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
            "i-live", "",
        )
        if version == 1:
            return [terminal, nonterminal], V1_COLUMNS
        if version == 2:
            return [
                terminal + (30_000, self.now - 600, 12_345, self.now - 400),
                nonterminal + (20_000, self.now - 300, None, None),
            ], V2_COLUMNS
        return [
            terminal + (30_000, self.now - 600, 12_345, self.now - 400, None, None, 0),
            nonterminal + (20_000, self.now - 300, None, None, 5_000, 7_000, 1),
        ], V3_COLUMNS

    def _write(self, version):
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass
        connection = sqlite3.connect(self.path)
        schema = {1: V1_SCHEMA, 2: V2_SCHEMA, 3: V3_SCHEMA, 4: V4_SCHEMA}[version]
        connection.executescript(schema)
        rows, columns = self._rows(version)
        rows, columns = self._rows(version)
        for row in rows:
            connection.execute(
                "INSERT INTO operations (%s) VALUES (%s)" % (columns, ",".join("?" * len(row))),
                row,
            )
        connection.commit()
        connection.close()

    def writable(self, backfill=(40_000, 0, 0)):
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        ledger.connect(create=True, backfill=backfill)
        self.addCleanup(ledger.close)
        return ledger

    def backups(self):
        return sorted(self.path.parent.glob("state.sqlite3.pre-v4.*"))

    def v5_backups(self):
        return sorted(self.path.parent.glob("state.sqlite3.pre-v5.*"))

    def shape(self, path):
        """Tables, columns and indexes of a ledger file, as one comparable value."""
        connection = sqlite3.connect(path)
        try:
            names = connection.execute(
                "SELECT type, name FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
            ).fetchall()
            columns = {
                table: connection.execute("PRAGMA table_info(%s)" % table).fetchall()
                for table in ("operations", "fleet_observations")
            }
            return names, columns, connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()

    def user_version(self):
        connection = sqlite3.connect(self.path)
        try:
            return connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()

    def columns(self):
        connection = sqlite3.connect(self.path)
        try:
            return {row[1] for row in connection.execute("PRAGMA table_info(operations)")}
        finally:
            connection.close()

    def tables(self):
        connection = sqlite3.connect(self.path)
        try:
            return {
                row[0]
                for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
        finally:
            connection.close()

    def test_read_only_accepts_the_previous_schema(self):
        ledger = Ledger(self.path, clock=lambda: self.now).connect(create=False, read_only=True)
        self.addCleanup(ledger.close)
        self.assertEqual(ledger.version, 1)
        operation = ledger.operation("old-op")
        self.assertEqual(operation.price_micros, 0)
        self.assertIsNone(operation.launch_time)
        self.assertIsNone(operation.admitted_incidental_per_hour_micros)
        self.assertIsNone(operation.admitted_buffer_micros)
        # An unmigrated file cannot carry the persisted marker, so it reads as a
        # normally admitted row: observation only, never admission.
        self.assertEqual(operation.admitted_inputs_backfilled, 0)

    def test_v1_upgrade_creates_one_v4_backup_and_backfills(self):
        ledger = self.writable()
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        self.assertEqual(len(self.backups()), 1)
        self.assertEqual(list(self.path.parent.glob("state.sqlite3.pre-v2.*")), [])
        terminal = ledger.operation("old-op")
        self.assertEqual(terminal.state, "terminal")
        # 300 seconds at 0.04 per hour, rounded up to one micro, plus no incidentals.
        self.assertEqual(terminal.settled_micros, 3334)
        # Terminal history keeps NULL admitted inputs and a zero marker: it is
        # never repriced and never floored.
        self.assertIsNone(terminal.admitted_incidental_per_hour_micros)
        self.assertIsNone(terminal.admitted_buffer_micros)
        self.assertEqual(terminal.admitted_inputs_backfilled, 0)
        live = ledger.operation("live-op")
        # The nonterminal row records the basis supplied to connect(), best
        # effort, and is marked as backfilled so its reservation stays the floor.
        self.assertEqual(live.admitted_incidental_per_hour_micros, 0)
        self.assertEqual(live.admitted_buffer_micros, 0)
        self.assertEqual(live.admitted_inputs_backfilled, 1)
        self.assertEqual(live.price_micros, 0)
        self.assertIsNone(live.launch_time)

    def test_v2_upgrade_backfills_only_nonterminal_rows(self):
        self._write(2)
        ledger = self.writable(backfill=(40_000, 5_000, 7_000))
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        self.assertEqual(len(self.backups()), 1)
        terminal = ledger.operation("old-op")
        # The stored settled cost and its timestamp are never rewritten.
        self.assertEqual(terminal.settled_micros, 12_345)
        self.assertEqual(terminal.settled_at, self.now - 400)
        self.assertIsNone(terminal.admitted_incidental_per_hour_micros)
        self.assertIsNone(terminal.admitted_buffer_micros)
        self.assertEqual(terminal.admitted_inputs_backfilled, 0)
        live = ledger.operation("live-op")
        self.assertEqual(live.state, "running")
        self.assertEqual(live.admitted_incidental_per_hour_micros, 5_000)
        self.assertEqual(live.admitted_buffer_micros, 7_000)
        self.assertEqual(live.admitted_inputs_backfilled, 1)
        self.assertIsNone(live.settled_micros)

    def test_a_reopened_v3_file_keeps_the_backfill_marker(self):
        self._write(2)
        ledger = self.writable(backfill=(40_000, 5_000, 7_000))
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        ledger.close()
        reopened = Ledger(self.path, clock=lambda: self.now).connect()
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.version, SCHEMA_VERSION)
        self.assertEqual(reopened.operation("live-op").admitted_inputs_backfilled, 1)
        self.assertEqual(reopened.operation("old-op").admitted_inputs_backfilled, 0)

    def test_a_row_of_every_earlier_schema_keeps_its_request_hash(self):
        # Without this, an upgrade would report healthy rows as damaged (#238).
        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                self._write(version)
                for ledger in (Ledger(self.path).connect(create=False, read_only=True), self.writable()):
                    self.assertTrue(ledger.operation("live-op").request_intact())
                    ledger.close()

    def test_read_only_keeps_a_v2_database_unwritten(self):
        self._write(2)
        before = sorted(item.name for item in self.path.parent.iterdir())
        ledger = Ledger(self.path, clock=lambda: self.now).connect(create=False, read_only=True)
        self.addCleanup(ledger.close)
        self.assertEqual(ledger.version, 2)
        self.assertEqual(ledger.operation("old-op").settled_micros, 12_345)
        self.assertIsNone(ledger.operation("live-op").admitted_buffer_micros)
        self.assertEqual(ledger.operation("live-op").admitted_inputs_backfilled, 0)
        self.assertEqual([operation.id for operation in ledger.operations()], ["old-op", "live-op"])
        self.assertEqual(before, sorted(item.name for item in self.path.parent.iterdir()))

    def test_copy_failure_refuses_before_any_schema_write(self):
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=OSError("denied")):
            with self.assertRaises(StateRefusal) as raised:
                ledger.connect(create=True, backfill=(40_000, 0, 0))
        self.assertEqual(raised.exception.reason, "STATE_BACKUP_FAILED")
        self.assertEqual(self.user_version(), 1)
        self.assertNotIn("price_micros", self.columns())
        self.assertNotIn("admitted_buffer_micros", self.columns())
        self.assertNotIn("admitted_inputs_backfilled", self.columns())

    def test_size_mismatch_refuses_before_any_schema_write(self):
        def truncated(source, target):
            Path(target).write_bytes(b"")

        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=truncated):
            with self.assertRaises(StateRefusal) as raised:
                ledger.connect(create=True, backfill=(40_000, 0, 0))
        self.assertEqual(raised.exception.reason, "STATE_BACKUP_FAILED")
        self.assertEqual(self.user_version(), 1)
        self.assertNotIn("price_micros", self.columns())
        ledger.connect(create=True, backfill=(40_000, 0, 0))
        self.assertEqual(ledger.version, SCHEMA_VERSION)

    def test_a_v2_copy_failure_leaves_the_database_unchanged(self):
        self._write(2)
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=OSError("denied")):
            with self.assertRaises(StateRefusal) as raised:
                ledger.connect(create=True, backfill=(40_000, 5_000, 7_000))
        self.assertEqual(raised.exception.reason, "STATE_BACKUP_FAILED")
        self.assertEqual(self.user_version(), 2)
        self.assertNotIn("admitted_incidental_per_hour_micros", self.columns())
        self.assertNotIn("admitted_buffer_micros", self.columns())
        self.assertEqual(self.backups(), [])
        # The refusal is retryable and the retry upgrades in one transaction.
        ledger.connect(create=True, backfill=(40_000, 5_000, 7_000))
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        self.assertEqual(ledger.operation("live-op").admitted_buffer_micros, 7_000)
        self.assertEqual(ledger.operation("old-op").settled_micros, 12_345)

    def test_a_failed_upgrade_rolls_the_whole_transaction_back(self):
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger._backfilled_cost", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                ledger.connect(create=True, backfill=(40_000, 0, 0))
        # The version-2 shape and the version-3 columns are rolled back together.
        self.assertEqual(self.user_version(), 1)
        self.assertNotIn("price_micros", self.columns())
        self.assertNotIn("admitted_buffer_micros", self.columns())
        self.assertNotIn("admitted_inputs_backfilled", self.columns())
        connection = sqlite3.connect(self.path)
        self.addCleanup(connection.close)
        self.assertEqual(
            connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 2
        )
        # A retry after the failure still migrates cleanly.
        ledger.connect(create=True, backfill=(40_000, 0, 0))
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        self.assertEqual(ledger.operation("old-op").settled_micros, 3334)

    def test_a_refused_upgrade_can_be_retried(self):
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=OSError("denied")):
            with self.assertRaises(StateRefusal):
                ledger.connect(create=True, backfill=(40_000, 0, 0))
        ledger.connect(create=True, backfill=(40_000, 0, 0))
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        self.assertEqual(ledger.operation("old-op").settled_micros, 3334)

    def test_writable_connect_without_backfill_refuses(self):
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with self.assertRaises(StateRefusal) as raised:
            ledger.connect(create=True)
        self.assertEqual(raised.exception.reason, "STATE_MIGRATION_PARAMETERS_REQUIRED")
        # The refusal left the file at its original version.
        self.assertEqual(self.user_version(), 1)

    def test_restoring_the_backup_rolls_the_ledger_back(self):
        self._write(2)
        ledger = self.writable(backfill=(40_000, 5_000, 7_000))
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        ledger.close()
        backup = self.backups()[0]
        shutil.copy2(backup, self.path)
        rolled_back = Ledger(self.path, clock=lambda: self.now).connect(create=False, read_only=True)
        self.addCleanup(rolled_back.close)
        self.assertEqual(rolled_back.version, 2)
        self.assertEqual(rolled_back.operation("old-op").settled_micros, 12_345)
        self.assertIsNone(rolled_back.operation("live-op").admitted_buffer_micros)

    def test_v3_upgrade_adds_the_fleet_table_once(self):
        self._write(3)
        ledger = self.writable()
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        self.assertEqual(len(self.backups()), 1)
        # The schema-3 rows are untouched: the upgrade only creates a table.
        self.assertEqual(ledger.operation("old-op").settled_micros, 12_345)
        self.assertEqual(ledger.operation("live-op").admitted_buffer_micros, 7_000)
        self.assertIn("fleet_observations", self.tables())
        self.assertIsNone(ledger.latest_fleet_observation())

    def test_a_v3_copy_failure_leaves_the_database_unchanged(self):
        self._write(3)
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=OSError("denied")):
            with self.assertRaises(StateRefusal) as raised:
                ledger.connect(create=True)
        self.assertEqual(raised.exception.reason, "STATE_BACKUP_FAILED")
        self.assertEqual(self.user_version(), 3)
        self.assertNotIn("fleet_observations", self.tables())
        self.assertEqual(self.backups(), [])
        # The refusal is retryable and the retry creates the table once.
        ledger.connect(create=True)
        self.assertEqual(ledger.version, SCHEMA_VERSION)
        ledger.close()
        reopened = Ledger(self.path, clock=lambda: self.now).connect(create=True)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.version, SCHEMA_VERSION)
        self.assertEqual(len(self.backups()), 1)

    def test_a_v3_size_mismatch_refuses_before_any_schema_write(self):
        self._write(3)

        def truncated(source, target):
            Path(target).write_bytes(b"")

        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=truncated):
            with self.assertRaises(StateRefusal) as raised:
                ledger.connect(create=True)
        self.assertEqual(raised.exception.reason, "STATE_BACKUP_FAILED")
        self.assertEqual(self.user_version(), 3)
        self.assertNotIn("fleet_observations", self.tables())

    def test_read_only_v3_reports_no_fleet_observation(self):
        self._write(3)
        ledger = Ledger(self.path, clock=lambda: self.now).connect(create=False, read_only=True)
        self.addCleanup(ledger.close)
        self.assertEqual(ledger.version, 3)
        # An older readable schema has no table: that is an absent observation,
        # not an unreadable ledger.
        self.assertIsNone(ledger.latest_fleet_observation())


    def test_v4_upgrade_adds_the_lifetime_column_once_and_leaves_rows_null(self):
        self._write(4)
        original = self.path.read_bytes()
        ledger = self.writable()
        self.assertEqual(ledger.version, 5)
        self.assertEqual(self.user_version(), 5)
        self.assertIn("admitted_lifetime_seconds", self.columns())
        # One copy, named for the schema it holds, with the version-4 bytes.
        self.assertEqual(self.backups(), [])
        (backup,) = self.v5_backups()
        self.assertEqual(backup.read_bytes(), original)
        # No backfill: a lifetime that was never recorded is not invented.
        self.assertIsNone(ledger.operation("old-op").admitted_lifetime_seconds)
        self.assertIsNone(ledger.operation("live-op").admitted_lifetime_seconds)
        self.assertEqual(ledger.operation("live-op").admitted_buffer_micros, 7_000)
        self.assertEqual(ledger.operation("old-op").settled_micros, 12_345)
        ledger.close()
        reopened = Ledger(self.path, clock=lambda: self.now).connect(create=True)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.version, 5)
        self.assertEqual(len(self.v5_backups()), 1)

    def test_every_earlier_schema_reaches_the_shape_of_a_fresh_one(self):
        fresh_path = self.path.parent / "fresh.sqlite3"
        fresh = Ledger(fresh_path, clock=lambda: self.now).connect()
        self.addCleanup(fresh.close)
        expected = self.shape(fresh_path)
        self.assertEqual(expected[2], 5)
        self.assertIn("admitted_lifetime_seconds", [column[1] for column in expected[1]["operations"]])
        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                self._write(version)
                original = self.path.read_bytes()
                ledger = Ledger(self.path, clock=lambda: self.now)
                ledger.acquire_writer()
                ledger.connect(create=True, backfill=(40_000, 5_000, 7_000))
                self.assertEqual(ledger.version, 5)
                self.assertEqual(self.shape(self.path), expected)
                self.assertIsNone(ledger.operation("live-op").admitted_lifetime_seconds)
                self.assertIsNone(ledger.operation("old-op").admitted_lifetime_seconds)
                # One copy and one transaction per connect: an older file takes
                # the pre-v4 copy of its original bytes, a schema-4 file takes
                # the pre-v5 copy, and none takes both.
                if version == 4:
                    (copy,) = self.v5_backups()
                    self.assertEqual(self.backups(), [])
                else:
                    (copy,) = self.backups()
                    self.assertEqual(self.v5_backups(), [])
                self.assertEqual(copy.read_bytes(), original)
                ledger.close()
                for leftover in self.path.parent.glob("state.sqlite3.pre-v*"):
                    leftover.unlink()

    def test_read_only_accepts_a_v4_file_without_the_lifetime_column(self):
        self._write(4)
        before = sorted(item.name for item in self.path.parent.iterdir())
        ledger = Ledger(self.path, clock=lambda: self.now).connect(create=False, read_only=True)
        self.addCleanup(ledger.close)
        self.assertEqual(ledger.version, 4)
        self.assertNotIn("admitted_lifetime_seconds", self.columns())
        operation = ledger.operation("live-op")
        self.assertIsNone(operation.admitted_lifetime_seconds)
        self.assertEqual(operation.admitted_buffer_micros, 7_000)
        self.assertEqual([item.id for item in ledger.operations()], ["old-op", "live-op"])
        self.assertEqual(self.user_version(), 4)
        self.assertEqual(before, sorted(item.name for item in self.path.parent.iterdir()))

    def test_a_v4_copy_failure_leaves_the_database_unchanged(self):
        self._write(4)
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=OSError("denied")):
            with self.assertRaises(StateRefusal) as raised:
                ledger.connect(create=True)
        self.assertEqual(raised.exception.reason, "STATE_BACKUP_FAILED")
        self.assertEqual(self.user_version(), 4)
        self.assertNotIn("admitted_lifetime_seconds", self.columns())
        self.assertEqual(self.v5_backups(), [])
        # The refusal is retryable and the retry adds the column once.
        ledger.connect(create=True)
        self.assertEqual(ledger.version, 5)
        self.assertIn("admitted_lifetime_seconds", self.columns())

    def test_a_v4_size_mismatch_refuses_before_any_schema_write(self):
        self._write(4)

        def truncated(source, target):
            Path(target).write_bytes(b"")

        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=truncated):
            with self.assertRaises(StateRefusal) as raised:
                ledger.connect(create=True)
        self.assertEqual(raised.exception.reason, "STATE_BACKUP_FAILED")
        self.assertEqual(self.user_version(), 4)
        self.assertNotIn("admitted_lifetime_seconds", self.columns())

    def test_a_failed_v4_upgrade_rolls_back_and_can_be_retried(self):
        self._write(4)
        ledger = Ledger(self.path, clock=lambda: self.now)
        ledger.acquire_writer()
        self.addCleanup(ledger.close)
        real_connect = sqlite3.connect

        class FailingAlter(sqlite3.Connection):
            def execute(self, sql, *args):
                if sql.startswith("PRAGMA user_version = 5"):
                    raise sqlite3.OperationalError("injected")
                return super().execute(sql, *args)

        with mock.patch(
            "ci_burst.ledger.sqlite3.connect",
            side_effect=lambda *a, **k: real_connect(*a, factory=FailingAlter, **k),
        ):
            with self.assertRaises(StateRefusal) as raised:
                ledger.connect(create=True)
        self.assertEqual(raised.exception.reason, "STATE_MIGRATION_FAILED")
        # The added column rolled back with the failed version write.
        self.assertEqual(self.user_version(), 4)
        self.assertNotIn("admitted_lifetime_seconds", self.columns())
        ledger.connect(create=True)
        self.assertEqual(ledger.version, 5)
        self.assertIn("admitted_lifetime_seconds", self.columns())


    def test_a_failed_copy_leaves_every_earlier_file_byte_identical(self):
        def truncated(source, target):
            Path(target).write_bytes(b"")

        for version in (1, 2, 3, 4):
            for name, failure in (
                ("copy error", {"side_effect": OSError("denied")}),
                ("size mismatch", {"side_effect": truncated}),
            ):
                with self.subTest(version=version, failure=name):
                    self._write(version)
                    original = self.path.read_bytes()
                    ledger = Ledger(self.path, clock=lambda: self.now)
                    ledger.acquire_writer()
                    with mock.patch("ci_burst.ledger.shutil.copy2", **failure):
                        with self.assertRaises(StateRefusal) as raised:
                            ledger.connect(create=True, backfill=(40_000, 5_000, 7_000))
                    ledger.close()
                    self.assertEqual(raised.exception.reason, "STATE_BACKUP_FAILED")
                    self.assertEqual(self.path.read_bytes(), original)
                    self.assertEqual(self.user_version(), version)
                    self.assertNotIn("admitted_lifetime_seconds", self.columns())
                    for leftover in self.path.parent.glob("state.sqlite3.pre-v*"):
                        leftover.unlink()

    def test_an_upgrade_takes_exactly_one_copy_so_a_second_one_cannot_fail(self):
        real_copy = shutil.copy2
        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                self._write(version)
                calls = []

                def first_only(source, target, **kwargs):
                    calls.append(target)
                    if len(calls) > 1:
                        raise OSError("a second copy was attempted")
                    return real_copy(source, target, **kwargs)

                ledger = Ledger(self.path, clock=lambda: self.now)
                ledger.acquire_writer()
                with mock.patch("ci_burst.ledger.shutil.copy2", side_effect=first_only):
                    ledger.connect(create=True, backfill=(40_000, 5_000, 7_000))
                self.assertEqual(ledger.version, 5)
                self.assertEqual(len(calls), 1)
                self.assertEqual(self.user_version(), 5)
                ledger.close()
                for leftover in self.path.parent.glob("state.sqlite3.pre-v*"):
                    leftover.unlink()

    def test_a_failure_inside_the_upgrade_transaction_restores_every_earlier_version(self):
        real_connect = sqlite3.connect

        class FailingVersionWrite(sqlite3.Connection):
            def execute(self, sql, *args):
                # The last statement of every upgrade, after its other writes.
                if sql == "PRAGMA user_version = %d" % SCHEMA_VERSION:
                    raise sqlite3.OperationalError("injected")
                return super().execute(sql, *args)

        for version in (1, 2, 3, 4):
            with self.subTest(version=version):
                self._write(version)
                before = self.shape(self.path)
                ledger = Ledger(self.path, clock=lambda: self.now)
                ledger.acquire_writer()
                with mock.patch(
                    "ci_burst.ledger.sqlite3.connect",
                    side_effect=lambda *a, **k: real_connect(*a, factory=FailingVersionWrite, **k),
                ):
                    with self.assertRaises(StateRefusal) as raised:
                        ledger.connect(create=True, backfill=(40_000, 5_000, 7_000))
                ledger.close()
                self.assertEqual(raised.exception.reason, "STATE_MIGRATION_FAILED")
                # Every schema change of the transaction rolled back together.
                self.assertEqual(self.user_version(), version)
                self.assertEqual(self.shape(self.path), before)
                self.assertNotIn("admitted_lifetime_seconds", self.columns())
                connection = sqlite3.connect(self.path)
                self.addCleanup(connection.close)
                self.assertEqual(connection.execute("SELECT COUNT(*) FROM operations").fetchone()[0], 2)
                for leftover in self.path.parent.glob("state.sqlite3.pre-v*"):
                    leftover.unlink()


class CreatedIndexTests(LedgerTestCase):
    def indexed(self):
        connection = sqlite3.connect(self.path)
        try:
            names = [row[1] for row in connection.execute("PRAGMA index_list(operations)")]
            return "operations_created" in names, connection.execute("PRAGMA user_version").fetchone()[0]
        finally:
            connection.close()

    def test_a_file_of_an_earlier_release_gets_the_index_without_a_new_schema_version(self):
        operation = self.add()
        self.ledger._connection.execute("DROP INDEX operations_created")
        self.ledger.close()
        self.ledger.connect(create=False, read_only=True)
        self.assertEqual(self.ledger.window_launches(operation.reservation_window, 86400), 1)
        self.assertEqual(self.indexed(), (False, 5))
        self.ledger.close()
        self.ledger.connect()
        self.assertEqual(self.indexed(), (True, 5))
        self.assertEqual(self.ledger.operations(), [operation])


class ApplyPassTests(LedgerTestCase):
    def contents(self):
        connection = sqlite3.connect(self.path)
        try:
            return (
                connection.execute("PRAGMA user_version").fetchone()[0],
                connection.execute("SELECT * FROM operations").fetchall(),
                connection.execute("SELECT name FROM sqlite_master WHERE name = 'apply_pass'").fetchall(),
            )
        finally:
            connection.close()

    def test_the_first_record_adds_the_table_without_a_new_schema_version(self):
        self.add(operation_id="a")
        version, operations, tables = self.contents()
        self.assertEqual((version, tables), (5, []))
        self.assertIsNone(self.ledger.latest_apply_pass())
        record = {"finished_at": self.clock_now, "decision": "wait", "reason": "slot_busy", "unmet_demand": 2}
        self.ledger.record_apply_pass(**record)
        self.assertEqual(self.ledger.latest_apply_pass(), record)
        self.assertEqual(self.contents(), (5, operations, [("apply_pass",)]))


class WindowEditTests(unittest.TestCase):
    """An edit of the window length keeps spend; an unchanged length changes no total."""

    #: Longest time from an admission decision to its ledger row.
    LAG = 300
    LENGTHS = (60, 3_600, 43_200, 86_400, 100_000)

    def setUp(self):
        from ci_burst.cost import CostModel

        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / "state.sqlite3"
        #: One empty file per schema version, so a random case does no slow sync.
        self.empty = {}
        self.model = CostModel(
            price_cap_micros=40_000,
            incidental_per_hour_micros=5_000,
            max_lifetime_seconds=3600,
            buffer_micros=7_000,
        )

    def write(self, version, rows):
        """Write a ledger of one schema version and open it as a reader does."""
        if version not in self.empty:
            self.path.unlink(missing_ok=True)
            if version == SCHEMA_VERSION:
                Ledger(self.path).connect().close()
            else:
                connection = sqlite3.connect(self.path)
                connection.executescript({1: V1_SCHEMA, 2: V2_SCHEMA, 3: V3_SCHEMA, 4: V4_SCHEMA}[version])
                connection.close()
            self.empty[version] = self.path.read_bytes()
        self.path.write_bytes(self.empty[version])
        connection = sqlite3.connect(self.path)
        connection.execute("PRAGMA synchronous=OFF")
        known = {column[1] for column in connection.execute("PRAGMA table_info(operations)")}
        for row in rows:
            values = {name: value for name, value in row.items() if name in known}
            connection.execute(
                "INSERT INTO operations (%s) VALUES (%s)" % (",".join(values), ",".join("?" * len(values))),
                tuple(values.values()),
            )
        connection.commit()
        connection.close()
        ledger = Ledger(self.path).connect(create=False, read_only=True)
        self.addCleanup(ledger.close)
        return ledger

    @staticmethod
    def row(name, admitted, lag, length, *, state="terminal", lifetime=3600, settled=40_000):
        """One operation that a pass admitted at ``admitted`` and wrote ``lag`` later."""
        created = admitted + lag
        return {
            "id": name,
            "client_token": name,
            "state": state,
            "created_at": created,
            "updated_at": created + 120,
            "expires_at": admitted + lifetime,
            "reservation_micros": 52_000,
            "reservation_window": current_window(admitted, length),
            "region": "eu-central-1",
            "account": "111122223333",
            "request_json": "{}",
            "request_sha256": "0" * 64,
            "instance_id": None if state in ("intent", "failed") else "i-" + name,
            "price_micros": 20_000,
            "settled_micros": settled if state in TERMINAL else None,
            "admitted_lifetime_seconds": lifetime,
        }

    def history(self, generator, length):
        """Random operations, half of them admitted close to a window border."""
        base = current_window(1_800_000_000, length)
        rows = []
        for index in range(12):
            if generator.random() < 0.5:
                admitted = base + generator.randint(-2, 2) * length + generator.choice((-290, -1, -0.25, 0, 0.25, 1))
            else:
                admitted = base + generator.uniform(-2, 3) * length
            rows.append(
                self.row(
                    "op-%d" % index,
                    admitted,
                    generator.choice((0, 0.5, 2, generator.uniform(0, self.LAG - 1))),
                    length,
                    state=generator.choice(("intent", "running", "uncertain", "terminal", "terminal", "failed", "unknown")),
                    lifetime=generator.choice((600, 3600, 7200)),
                    settled=generator.choice((None, 0, generator.randint(1, 90_000))),
                )
            )
        return base, rows

    def test_an_unchanged_length_keeps_every_total(self):
        generator = random.Random(301)
        for case in range(200):
            version = case % SCHEMA_VERSION + 1
            length = generator.choice(self.LENGTHS)
            base, rows = self.history(generator, length)
            ledger = self.write(version, rows)
            operations = ledger.operations()
            for step in range(-3, 4):
                window = base + step * length
                now = window + generator.uniform(0, length)
                with self.subTest(case=case, version=version, length=length, step=step):
                    # An exact match of the recorded start gives the expected totals.
                    spend = forward = 0
                    for operation in operations:
                        own = operation.reservation_window == window
                        if operation.state in TERMINAL:
                            spend += self.model.committed_micros(operation, now) * own
                        elif own or operation.state in NONTERMINAL:
                            spend += self.model.accrued_micros(operation, now) * own
                            forward += self.model.remaining_micros(operation, now) + self.model.buffer_for(operation)
                    self.assertEqual(
                        ledger.window_totals(window, self.model, now, length),
                        {"spend": spend, "committed": spend + forward},
                    )
                    self.assertEqual(
                        ledger.window_launches(window, length),
                        sum(row["reservation_window"] == window for row in rows),
                    )
            ledger.close()

    def test_an_edited_length_counts_by_the_admission_time(self):
        generator = random.Random(302)
        for case in range(100):
            length, edited = generator.sample(self.LENGTHS, 2)
            _, rows = self.history(generator, length)
            ledger = self.write(SCHEMA_VERSION, rows)
            for row in rows:
                window = current_window(row["expires_at"] - row["admitted_lifetime_seconds"], edited)
                inside = [
                    other for other in rows
                    if window <= other["expires_at"] - other["admitted_lifetime_seconds"] < window + edited
                ]
                now = window + edited
                spend = sum(
                    self.model.committed_micros(operation, now)
                    if operation.state in TERMINAL
                    else self.model.accrued_micros(operation, now)
                    for operation in (ledger.operation(other["id"]) for other in inside)
                )
                with self.subTest(case=case, length=length, edited=edited, operation=row["id"]):
                    self.assertEqual(ledger.window_totals(window, self.model, now, edited)["spend"], spend)
                    self.assertEqual(ledger.window_launches(window, edited), len(inside))
            ledger.close()

    def test_an_edited_length_counts_the_spend_of_every_schema(self):
        noon = current_window(1_800_000_000, 86_400) + 43_200
        for version in range(1, SCHEMA_VERSION + 1):
            for length, edited, window in ((86_400, 43_200, noon), (43_200, 86_400, noon - 43_200)):
                with self.subTest(version=version, length=length, edited=edited):
                    row = self.row("spent", noon + 3600, 1, length)
                    # A version-1 row has no settled cost: 120 seconds at the cap.
                    expected = 40_000 if version > 1 else 1_501
                    ledger = self.write(version, [row])
                    totals = ledger.window_totals(window, self.model, noon + 7200, edited)
                    self.assertEqual(totals["spend"], expected)
                    ledger.close()

    def test_an_edit_keeps_the_accrued_spend_of_a_live_worker(self):
        noon = current_window(1_800_000_000, 86_400) + 43_200
        ledger = self.write(SCHEMA_VERSION, [self.row("live", noon + 3600, 1, 86_400, state="running")])
        before = ledger.window_totals(noon - 43_200, self.model, noon + 4200, 86_400)
        self.assertGreater(before["spend"], 0)
        self.assertEqual(ledger.window_totals(noon, self.model, noon + 4200, 43_200), before)


class FleetObservationTests(unittest.TestCase):
    def setUp(self):
        self._directory = tempfile.TemporaryDirectory()
        self.addCleanup(self._directory.cleanup)
        self.path = Path(self._directory.name) / "state.sqlite3"
        self.now = 1_800_000_000.0
        self.ledger = Ledger(self.path, clock=lambda: self.now).connect()
        self.addCleanup(self.ledger.close)

    def _count(self):
        connection = sqlite3.connect(self.path)
        try:
            return connection.execute("SELECT COUNT(*) FROM fleet_observations").fetchone()[0]
        finally:
            connection.close()

    def test_records_and_reads_the_newest_snapshot(self):
        self.ledger.record_fleet_observation(
            observed_at=self.now,
            contract="forgejo-17.0.1-runners",
            running_attempts=2,
            active_registrations=3,
            offline_registrations=4,
        )
        self.assertEqual(
            self.ledger.latest_fleet_observation(),
            {
                "observed_at": self.now,
                "contract": "forgejo-17.0.1-runners",
                "running_attempts": 2,
                "active_registrations": 3,
                "offline_registrations": 4,
            },
        )
        self.ledger.record_fleet_observation(
            observed_at=self.now + 60,
            contract="forgejo-17.0.1-runners",
            running_attempts=0,
            active_registrations=1,
            offline_registrations=0,
        )
        self.assertEqual(self.ledger.latest_fleet_observation()["observed_at"], self.now + 60)
        self.assertEqual(self._count(), 2)

    def test_prunes_snapshots_older_than_the_retention(self):
        self.ledger.record_fleet_observation(
            observed_at=self.now,
            contract="forgejo-17.0.1-runners",
            running_attempts=1,
            active_registrations=1,
            offline_registrations=0,
        )
        self.ledger.record_fleet_observation(
            observed_at=self.now + FLEET_RETENTION_SECONDS + 1,
            contract="forgejo-17.0.1-runners",
            running_attempts=0,
            active_registrations=0,
            offline_registrations=0,
        )
        self.assertEqual(self._count(), 1)


if __name__ == "__main__":
    unittest.main()
