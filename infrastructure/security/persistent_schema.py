from __future__ import annotations

import sqlite3
from os import PathLike
from pathlib import Path

__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "PersistentSchemaError",
    "PersistentSchemaMigrationRequiredError",
    "UnsupportedPersistentSchemaVersionError",
    "apply_schema_v1",
    "apply_schema_v2",
    "apply_schema_v3",
    "apply_schema_v4",
    "ensure_schema_for_store",
    "read_schema_version",
    "validate_schema_v1_objects",
    "validate_schema_v2_objects",
    "validate_schema_v3_objects",
    "validate_schema_v4_objects",
]

CURRENT_SCHEMA_VERSION = 4
_SCHEMA_VERSION_V1 = 1
_SCHEMA_VERSION_V2 = 2
_SCHEMA_VERSION_V3 = 3
_SCHEMA_VERSION_V4 = 4
_SCHEMA_METADATA_TABLE = "sh3_schema_metadata"
_SCHEMA_TABLES = frozenset(
    {
        _SCHEMA_METADATA_TABLE,
        "sh3_evidence_records",
        "sh3_replay_claims",
        "sh3_replay_stage_executions",
        "sh3_replay_operations",
        "sh3_replay_operation_plans",
    }
)
_SCHEMA_INDEXES = frozenset(
    {
        "sh3_replay_claims_state_idx",
        "sh3_replay_stage_cycle_state_idx",
        "sh3_replay_operations_cycle_state_idx",
        "sh3_replay_operations_parent_stage_idx",
    }
)


class PersistentSchemaError(RuntimeError):
    """Base error for an unsupported or incomplete persistent database schema."""


class PersistentSchemaMigrationRequiredError(PersistentSchemaError):
    """Raised when an existing unversioned database requires explicit migration."""


class UnsupportedPersistentSchemaVersionError(PersistentSchemaError):
    """Raised when the database schema version is newer or otherwise unsupported."""


def _user_tables(connection: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
        if not str(row[0]).startswith("sqlite_")
    }


def read_schema_version(connection: sqlite3.Connection) -> int:
    """Read SH-3's schema version without taking ownership of PRAGMA user_version.

    Historical SH-3 snapshot/restore contracts preserve ``PRAGMA user_version``
    as an independent SQLite application marker. Schema lifecycle metadata is
    therefore kept in the dedicated ``sh3_schema_metadata`` table.
    """
    metadata_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (_SCHEMA_METADATA_TABLE,),
    ).fetchone()
    if metadata_exists is None:
        return 0

    columns = {
        str(row[1])
        for row in connection.execute(
            f"PRAGMA table_info({_SCHEMA_METADATA_TABLE})"
        )
    }
    if not {"singleton", "schema_version", "updated_at"}.issubset(columns):
        raise PersistentSchemaError(
            "schema metadata table has an incompatible column layout"
        )

    rows = connection.execute(
        f"SELECT singleton, schema_version FROM {_SCHEMA_METADATA_TABLE}"
    ).fetchall()
    if len(rows) != 1 or rows[0][0] != 1:
        raise PersistentSchemaError(
            "schema metadata table must contain exactly one singleton row"
        )
    version_value = rows[0][1]
    if isinstance(version_value, bool) or not isinstance(version_value, int):
        raise PersistentSchemaError("database schema version must be an integer")
    return int(version_value)


def validate_schema_v1_objects(
    connection: sqlite3.Connection,
    *,
    validate_indexes: bool = True,
) -> None:
    tables = _user_tables(connection)
    missing_tables = _SCHEMA_TABLES - tables
    if missing_tables:
        raise PersistentSchemaError(
            "version-1 database is missing table(s): "
            + ", ".join(sorted(missing_tables))
        )

    if not validate_indexes:
        return

    indexes = {
        str(row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'"
        )
    }
    missing_indexes = _SCHEMA_INDEXES - indexes
    if missing_indexes:
        raise PersistentSchemaError(
            "version-1 database is missing index(es): "
            + ", ".join(sorted(missing_indexes))
        )


def apply_schema_v1(connection: sqlite3.Connection) -> None:
    """Apply the complete schema without changing existing rows.

    This function is used only by first-use initialization and the explicit
    migration runner. DDL and the SH-3 schema metadata row participate in the
    caller's transaction when one is already active. PRAGMA user_version is
    intentionally left untouched for backward compatibility.
    """
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        statements = (
            """
            CREATE TABLE IF NOT EXISTS sh3_schema_metadata (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                schema_version INTEGER NOT NULL CHECK (schema_version >= 1),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sh3_evidence_records (
                evidence_id TEXT PRIMARY KEY NOT NULL,
                record_json TEXT NOT NULL,
                integrity TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS sh3_replay_claims (
                cycle_id TEXT PRIMARY KEY NOT NULL,
                fingerprint TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('claimed', 'completed', 'released')),
                generation INTEGER NOT NULL,
                attempts INTEGER NOT NULL,
                owner_token TEXT,
                lease_expires_at REAL,
                evidence_id TEXT,
                updated_at REAL NOT NULL
            )
            """,
            "CREATE INDEX IF NOT EXISTS sh3_replay_claims_state_idx "
            "ON sh3_replay_claims(state, lease_expires_at)",
            """
            CREATE TABLE IF NOT EXISTS sh3_replay_stage_executions (
                idempotency_key TEXT PRIMARY KEY NOT NULL,
                cycle_id TEXT NOT NULL,
                cycle_fingerprint TEXT NOT NULL,
                stage_name TEXT NOT NULL,
                input_fingerprint TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('claimed', 'completed')),
                generation INTEGER NOT NULL CHECK (generation >= 1),
                attempts INTEGER NOT NULL CHECK (attempts >= 1),
                owner_token TEXT,
                result_json TEXT,
                result_integrity TEXT,
                updated_at REAL NOT NULL,
                FOREIGN KEY (cycle_id) REFERENCES sh3_replay_claims(cycle_id),
                CHECK (
                    (state = 'claimed' AND owner_token IS NOT NULL
                        AND result_json IS NULL AND result_integrity IS NULL)
                    OR
                    (state = 'completed' AND owner_token IS NULL
                        AND result_json IS NOT NULL AND result_integrity IS NOT NULL)
                )
            )
            """,
            "CREATE INDEX IF NOT EXISTS sh3_replay_stage_cycle_state_idx "
            "ON sh3_replay_stage_executions(cycle_id, state)",
            """
            CREATE TABLE IF NOT EXISTS sh3_replay_operations (
                tenant_scope TEXT NOT NULL,
                idempotency_key TEXT NOT NULL,
                cycle_id TEXT NOT NULL,
                cycle_fingerprint TEXT NOT NULL,
                parent_stage_key TEXT NOT NULL,
                operation_kind TEXT NOT NULL CHECK (operation_kind IN ('action', 'rollback')),
                operation_name TEXT NOT NULL,
                ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
                parent_operation_key TEXT,
                input_fingerprint TEXT NOT NULL,
                state TEXT NOT NULL CHECK (state IN ('claimed', 'completed')),
                generation INTEGER NOT NULL CHECK (generation >= 1),
                attempts INTEGER NOT NULL CHECK (attempts >= 1),
                owner_token TEXT,
                result_json TEXT,
                result_integrity TEXT,
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_scope, idempotency_key),
                FOREIGN KEY (cycle_id) REFERENCES sh3_replay_claims(cycle_id),
                FOREIGN KEY (parent_stage_key)
                    REFERENCES sh3_replay_stage_executions(idempotency_key),
                FOREIGN KEY (tenant_scope, parent_operation_key)
                    REFERENCES sh3_replay_operations(tenant_scope, idempotency_key),
                CHECK (
                    (operation_kind = 'action' AND parent_operation_key IS NULL)
                    OR
                    (operation_kind = 'rollback' AND parent_operation_key IS NOT NULL)
                ),
                CHECK (
                    (state = 'claimed' AND owner_token IS NOT NULL
                        AND result_json IS NULL AND result_integrity IS NULL)
                    OR
                    (state = 'completed' AND owner_token IS NULL
                        AND result_json IS NOT NULL AND result_integrity IS NOT NULL)
                )
            )
            """,
            "CREATE INDEX IF NOT EXISTS sh3_replay_operations_cycle_state_idx "
            "ON sh3_replay_operations(cycle_id, state)",
            "CREATE INDEX IF NOT EXISTS sh3_replay_operations_parent_stage_idx "
            "ON sh3_replay_operations(parent_stage_key, operation_kind, ordinal)",
            """
            CREATE TABLE IF NOT EXISTS sh3_replay_operation_plans (
                tenant_scope TEXT NOT NULL,
                parent_stage_key TEXT NOT NULL,
                cycle_id TEXT NOT NULL,
                cycle_fingerprint TEXT NOT NULL,
                plan_version INTEGER NOT NULL CHECK (plan_version >= 1),
                actions_json TEXT NOT NULL,
                actions_integrity TEXT NOT NULL,
                generation INTEGER NOT NULL CHECK (generation >= 1),
                owner_token TEXT NOT NULL,
                updated_at REAL NOT NULL,
                PRIMARY KEY (tenant_scope, parent_stage_key),
                FOREIGN KEY (cycle_id) REFERENCES sh3_replay_claims(cycle_id),
                FOREIGN KEY (parent_stage_key)
                    REFERENCES sh3_replay_stage_executions(idempotency_key)
            )
            """,
        )
        for statement in statements:
            connection.execute(statement)
        connection.execute(
            "INSERT INTO sh3_schema_metadata (singleton, schema_version) "
            "VALUES (1, ?) ON CONFLICT(singleton) DO NOTHING",
            (_SCHEMA_VERSION_V1,),
        )
        version = read_schema_version(connection)
        if version != _SCHEMA_VERSION_V1:
            raise UnsupportedPersistentSchemaVersionError(
                f"database schema version {version} is not supported by schema v1"
            )
        validate_schema_v1_objects(connection)
        if owns_transaction:
            connection.execute("COMMIT")
    except Exception:
        if owns_transaction and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def validate_schema_v2_objects(
    connection: sqlite3.Connection,
    *,
    validate_indexes: bool = True,
) -> None:
    """Validate version 1 plus the nullable Evidence HMAC metadata column."""
    validate_schema_v1_objects(
        connection,
        validate_indexes=validate_indexes,
    )

    columns = {
        str(row[1]): row
        for row in connection.execute(
            "PRAGMA table_info(sh3_evidence_records)"
        )
    }
    metadata_column = columns.get("integrity_metadata")
    if metadata_column is None:
        raise PersistentSchemaError(
            "version-2 database is missing "
            "sh3_evidence_records.integrity_metadata"
        )
    if str(metadata_column[2]).upper() != "TEXT":
        raise PersistentSchemaError(
            "sh3_evidence_records.integrity_metadata must use TEXT affinity"
        )
    if bool(metadata_column[3]) or int(metadata_column[5]) != 0:
        raise PersistentSchemaError(
            "sh3_evidence_records.integrity_metadata "
            "must be nullable and not a primary key"
        )
    if read_schema_version(connection) != _SCHEMA_VERSION_V2:
        raise UnsupportedPersistentSchemaVersionError(
            "version-2 object validation requires schema version 2"
        )


def apply_schema_v2(connection: sqlite3.Connection) -> None:
    """Apply the ordered version-1 to version-2 Evidence metadata migration."""
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        version = read_schema_version(connection)
        if version == _SCHEMA_VERSION_V2:
            validate_schema_v2_objects(connection)
            if owns_transaction:
                connection.execute("COMMIT")
            return
        if version != _SCHEMA_VERSION_V1:
            raise UnsupportedPersistentSchemaVersionError(
                f"schema v2 requires source version 1; found {version}"
            )
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(sh3_evidence_records)")
        }
        if "integrity_metadata" in columns:
            raise PersistentSchemaError(
                "version-1 database already contains integrity_metadata; refusing ambiguous upgrade"
            )
        connection.execute(
            "ALTER TABLE sh3_evidence_records ADD COLUMN integrity_metadata TEXT"
        )
        connection.execute(
            "UPDATE sh3_schema_metadata SET schema_version = ?, "
            "updated_at = CURRENT_TIMESTAMP WHERE singleton = 1 AND schema_version = ?",
            (_SCHEMA_VERSION_V2, _SCHEMA_VERSION_V1),
        )
        if connection.execute("SELECT changes()").fetchone()[0] != 1:
            raise PersistentSchemaError("schema version update was not applied exactly once")
        if read_schema_version(connection) != _SCHEMA_VERSION_V2:
            raise UnsupportedPersistentSchemaVersionError(
                "schema v2 version marker was not written"
            )
        validate_schema_v2_objects(connection)
        if owns_transaction:
            connection.execute("COMMIT")
    except Exception:
        if owns_transaction and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise



def validate_schema_v3_objects(
    connection: sqlite3.Connection,
    *,
    validate_indexes: bool = True,
) -> None:
    """Validate schema v2 plus nullable Stage result HMAC metadata."""
    validate_schema_v1_objects(connection, validate_indexes=validate_indexes)
    evidence_columns = {
        str(row[1]): row
        for row in connection.execute("PRAGMA table_info(sh3_evidence_records)")
    }
    evidence_metadata = evidence_columns.get("integrity_metadata")
    if (
        evidence_metadata is None
        or str(evidence_metadata[2]).upper() != "TEXT"
        or bool(evidence_metadata[3])
        or int(evidence_metadata[5]) != 0
    ):
        raise PersistentSchemaError(
            "version-3 database requires nullable TEXT Evidence integrity_metadata"
        )
    stage_columns = {
        str(row[1]): row
        for row in connection.execute("PRAGMA table_info(sh3_replay_stage_executions)")
    }
    stage_metadata = stage_columns.get("result_integrity_metadata")
    if stage_metadata is None:
        raise PersistentSchemaError(
            "version-3 database is missing "
            "sh3_replay_stage_executions.result_integrity_metadata"
        )
    if str(stage_metadata[2]).upper() != "TEXT":
        raise PersistentSchemaError(
            "sh3_replay_stage_executions.result_integrity_metadata "
            "must use TEXT affinity"
        )
    if bool(stage_metadata[3]) or int(stage_metadata[5]) != 0:
        raise PersistentSchemaError(
            "sh3_replay_stage_executions.result_integrity_metadata must be "
            "nullable and not a primary key"
        )
    if read_schema_version(connection) != _SCHEMA_VERSION_V3:
        raise UnsupportedPersistentSchemaVersionError(
            "version-3 object validation requires schema version 3"
        )


def _validate_nullable_text_column(
    connection: sqlite3.Connection,
    *,
    table_name: str,
    column_name: str,
) -> None:
    columns = {
        str(row[1]): row
        for row in connection.execute(
            f"PRAGMA table_info({table_name})"
        )
    }
    column = columns.get(column_name)

    if column is None:
        raise PersistentSchemaError(
            f"version-4 database is missing "
            f"{table_name}.{column_name}"
        )

    if (
        str(column[2]).upper() != "TEXT"
        or bool(column[3])
        or int(column[5]) != 0
    ):
        raise PersistentSchemaError(
            f"version-4 database requires nullable TEXT "
            f"{table_name}.{column_name}"
        )


def validate_schema_v4_objects(
    connection: sqlite3.Connection,
    *,
    validate_indexes: bool = True,
) -> None:
    """Validate schema v3 plus nullable Operation and Action Plan HMAC metadata."""

    validate_schema_v1_objects(
        connection,
        validate_indexes=validate_indexes,
    )

    required_metadata_columns = (
        ("sh3_evidence_records", "integrity_metadata"),
        (
            "sh3_replay_stage_executions",
            "result_integrity_metadata",
        ),
        (
            "sh3_replay_operations",
            "result_integrity_metadata",
        ),
        (
            "sh3_replay_operation_plans",
            "actions_integrity_metadata",
        ),
    )

    for table_name, column_name in required_metadata_columns:
        _validate_nullable_text_column(
            connection,
            table_name=table_name,
            column_name=column_name,
        )

    if read_schema_version(connection) != _SCHEMA_VERSION_V4:
        raise UnsupportedPersistentSchemaVersionError(
            "version-4 object validation requires schema version 4"
        )


def apply_schema_v3(connection: sqlite3.Connection) -> None:
    """Apply the ordered version-2 to version-3 Stage metadata migration."""
    owns_transaction = not connection.in_transaction
    if owns_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        version = read_schema_version(connection)
        if version == _SCHEMA_VERSION_V3:
            validate_schema_v3_objects(connection)
            if owns_transaction:
                connection.execute("COMMIT")
            return
        if version != _SCHEMA_VERSION_V2:
            raise UnsupportedPersistentSchemaVersionError(
                f"schema v3 requires source version 2; found {version}"
            )
        columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(sh3_replay_stage_executions)"
            )
        }
        if "result_integrity_metadata" in columns:
            raise PersistentSchemaError(
                "version-2 Stage table already contains result_integrity_metadata; "
                "refusing ambiguous upgrade"
            )
        connection.execute(
            "ALTER TABLE sh3_replay_stage_executions "
            "ADD COLUMN result_integrity_metadata TEXT"
        )
        connection.execute(
            "UPDATE sh3_schema_metadata SET schema_version = ?, "
            "updated_at = CURRENT_TIMESTAMP "
            "WHERE singleton = 1 AND schema_version = ?",
            (_SCHEMA_VERSION_V3, _SCHEMA_VERSION_V2),
        )
        if connection.execute("SELECT changes()").fetchone()[0] != 1:
            raise PersistentSchemaError(
                "schema version update was not applied exactly once"
            )
        if read_schema_version(connection) != _SCHEMA_VERSION_V3:
            raise UnsupportedPersistentSchemaVersionError(
                "schema v3 version marker was not written"
            )
        validate_schema_v3_objects(connection)
        if owns_transaction:
            connection.execute("COMMIT")
    except Exception:
        if owns_transaction and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def apply_schema_v4(connection: sqlite3.Connection) -> None:
    """Apply the ordered version-3 to version-4 Operation metadata migration."""

    owns_transaction = not connection.in_transaction

    if owns_transaction:
        connection.execute("BEGIN IMMEDIATE")

    try:
        version = read_schema_version(connection)

        if version == _SCHEMA_VERSION_V4:
            validate_schema_v4_objects(connection)
            if owns_transaction:
                connection.execute("COMMIT")
            return

        if version != _SCHEMA_VERSION_V3:
            raise UnsupportedPersistentSchemaVersionError(
                f"schema v4 requires source version 3; found {version}"
            )

        # Verify the complete v3 source layout before changing either table.
        validate_schema_v3_objects(connection)

        operation_columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(sh3_replay_operations)"
            )
        }
        plan_columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(sh3_replay_operation_plans)"
            )
        }

        if "result_integrity_metadata" in operation_columns:
            raise PersistentSchemaError(
                "version-3 Operation table already contains "
                "result_integrity_metadata; refusing ambiguous upgrade"
            )

        if "actions_integrity_metadata" in plan_columns:
            raise PersistentSchemaError(
                "version-3 Action Plan table already contains "
                "actions_integrity_metadata; refusing ambiguous upgrade"
            )

        connection.execute(
            "ALTER TABLE sh3_replay_operations "
            "ADD COLUMN result_integrity_metadata TEXT"
        )

        connection.execute(
            "ALTER TABLE sh3_replay_operation_plans "
            "ADD COLUMN actions_integrity_metadata TEXT"
        )

        connection.execute(
            "UPDATE sh3_schema_metadata "
            "SET schema_version = ?, updated_at = CURRENT_TIMESTAMP "
            "WHERE singleton = 1 AND schema_version = ?",
            (_SCHEMA_VERSION_V4, _SCHEMA_VERSION_V3),
        )

        if connection.execute("SELECT changes()").fetchone()[0] != 1:
            raise PersistentSchemaError(
                "schema version update was not applied exactly once"
            )

        if read_schema_version(connection) != _SCHEMA_VERSION_V4:
            raise UnsupportedPersistentSchemaVersionError(
                "schema v4 version marker was not written"
            )

        validate_schema_v4_objects(connection)

        if owns_transaction:
            connection.execute("COMMIT")

    except Exception:
        if owns_transaction and connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def ensure_schema_for_store(
    database_path: str | PathLike[str],
    *,
    timeout_seconds: float,
) -> None:
    """Validate schema v3 or initialize a truly empty database to the current version.

    Existing version-0, version-1, and version-2 databases require explicit migration.
    """
    path = Path(database_path)
    existed_before = path.exists()
    was_empty_file = existed_before and path.stat().st_size == 0
    try:
        connection = sqlite3.connect(
            path,
            timeout=timeout_seconds,
            isolation_level=None,
        )
    except sqlite3.Error:
        raise
    try:
        connection.execute(f"PRAGMA busy_timeout = {int(timeout_seconds * 1000)}")
        connection.execute("PRAGMA foreign_keys = ON")
        version = read_schema_version(connection)
        tables = _user_tables(connection)
        if version == _SCHEMA_VERSION_V4:
            validate_schema_v4_objects(connection)
            return
        if version in {
            _SCHEMA_VERSION_V1,
            _SCHEMA_VERSION_V2,
            _SCHEMA_VERSION_V3,
            } or (version == 0 and tables):
            raise PersistentSchemaMigrationRequiredError(
                f"existing database has schema version {version} and requires the "
                "explicit persistent replay migration command; store constructors "
                "do not upgrade existing databases"
            )
        if version != 0:
            raise UnsupportedPersistentSchemaVersionError(
                f"database schema version {version} is unsupported; "
                f"this build supports version {CURRENT_SCHEMA_VERSION}"
            )
        if existed_before and not was_empty_file:
            raise PersistentSchemaError(
                "refusing to initialize a non-empty SQLite file with no schema; "
                "use explicit first-use provisioning for a new database"
            )
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("BEGIN IMMEDIATE")
        try:
            apply_schema_v1(connection)
            apply_schema_v2(connection)
            apply_schema_v3(connection)
            apply_schema_v4(connection)
            connection.execute("COMMIT")
        except Exception:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
    finally:
        connection.close()
