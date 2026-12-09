from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

import pytest

from infrastructure.security import EvidenceRecord
from infrastructure.security.persistent_replay_migrate import (
    migrate_persistent_replay_database,
)
from infrastructure.security.persistent_replay_ops import (
    PersistentReplayReadinessError,
    check_database,
    restore_database,
)
from infrastructure.security.persistent_replay_runtime import (
    create_persistent_replay_stores,
)
from infrastructure.security.persistent_schema import CURRENT_SCHEMA_VERSION


def _legacy_database(path: Path) -> tuple[str, str]:
    """Create the supported pre-versioned evidence/claim schema and seed data."""
    record = EvidenceRecord.create(
        evidence_id="learning-closed-loop:migration-test",
        kind="learning.closed_loop",
        source="tests.schema_migration",
        subject_id="result:migration-test",
        version="1.1.0",
        trace_id="trace:migration-test",
        collected_at="2026-11-27T00:00:00+00:00",
        payload={"cycle_id": "learning-cycle:migration-test", "status": "completed"},
    )
    encoded = json.dumps(
        record.to_dict(), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    with sqlite3.connect(path) as connection:
        connection.execute(
            """
            CREATE TABLE sh3_evidence_records (
                evidence_id TEXT PRIMARY KEY NOT NULL,
                record_json TEXT NOT NULL,
                integrity TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        connection.execute(
            """
            CREATE TABLE sh3_replay_claims (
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
            """
        )
        connection.execute(
            "CREATE INDEX sh3_replay_claims_state_idx "
            "ON sh3_replay_claims(state, lease_expires_at)"
        )
        connection.execute(
            "INSERT INTO sh3_evidence_records "
            "(evidence_id, record_json, integrity) VALUES (?, ?, ?)",
            (record.evidence_id, encoded, record.integrity),
        )
        connection.execute(
            "INSERT INTO sh3_replay_claims "
            "(cycle_id, fingerprint, state, generation, attempts, owner_token, "
            "lease_expires_at, evidence_id, updated_at) "
            "VALUES (?, ?, 'released', 1, 1, NULL, NULL, NULL, ?)",
            ("learning-cycle:migration-test", "sha256:migration-test", time.time()),
        )
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 115000")
    return record.evidence_id, record.integrity


def _schema_v3_database(path: Path) -> tuple[str, str]:
    evidence_id, integrity = _legacy_database(path)
    from infrastructure.security.persistent_schema import (
        apply_schema_v1,
        apply_schema_v2,
        apply_schema_v3,
    )

    with sqlite3.connect(path, isolation_level=None) as connection:
        connection.execute("BEGIN IMMEDIATE")
        apply_schema_v1(connection)
        apply_schema_v2(connection)
        apply_schema_v3(connection)
        connection.execute("COMMIT")
    return evidence_id, integrity


def _schema_version(path: Path) -> int:
    from infrastructure.security.persistent_schema import read_schema_version

    with sqlite3.connect(path) as connection:
        return read_schema_version(connection)


def _table_names(path: Path) -> set[str]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    return {str(row[0]) for row in rows}


def test_readiness_is_read_only_and_runtime_refuses_unversioned_database(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy.sqlite3"
    _legacy_database(database)
    before_tables = _table_names(database)

    with pytest.raises(PersistentReplayReadinessError, match="schema version 0"):
        check_database(database)
    with pytest.raises(PersistentReplayReadinessError, match="schema version 0"):
        create_persistent_replay_stores(database)

    assert _schema_version(database) == 0
    assert _table_names(database) == before_tables
    assert "sh3_replay_operations" not in before_tables


def test_migration_0_to_2_preserves_legacy_evidence_and_claim_rows_and_creates_backup(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy.sqlite3"
    backup = tmp_path / "legacy-before-migration.sqlite3"
    evidence_id, integrity = _legacy_database(database)
    with sqlite3.connect(database) as connection:
        legacy_record_json = connection.execute(
            "SELECT record_json FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()[0]

    report = migrate_persistent_replay_database(
        database,
        backup,
        confirm_migration=True,
    )

    assert report.source_schema_version == 0
    assert report.target_schema_version == CURRENT_SCHEMA_VERSION == 4
    assert report.applied_migrations == ("0001_complete_replay_schema", "0002_evidence_hmac_metadata", "0003_stage_hmac_metadata", "0004_operation_plan_hmac_metadata")
    assert report.already_current is False
    assert report.backup_path == backup.resolve()
    assert backup.is_file()
    assert report.readiness.schema_version == 4
    assert report.readiness.evidence_count == 1
    assert report.readiness.replay_claim_count == 1
    assert _schema_version(database) == 4
    assert {
        "sh3_schema_metadata",
        "sh3_evidence_records",
        "sh3_replay_claims",
        "sh3_replay_stage_executions",
        "sh3_replay_operations",
        "sh3_replay_operation_plans",
    }.issubset(_table_names(database))

    with sqlite3.connect(database) as connection:
        migrated_evidence = connection.execute(
            "SELECT record_json, integrity, integrity_metadata FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()
        migrated_claim = connection.execute(
            "SELECT fingerprint, state, generation, attempts FROM sh3_replay_claims "
            "WHERE cycle_id = ?",
            ("learning-cycle:migration-test",),
        ).fetchone()
    assert migrated_evidence is not None
    assert migrated_evidence[0] == legacy_record_json
    assert migrated_evidence[1] == integrity
    assert migrated_evidence[2] is None
    assert migrated_claim == ("sha256:migration-test", "released", 1, 1)

    stores = create_persistent_replay_stores(database)
    assert stores.database_path == database.resolve()
    assert check_database(database).schema_version == 4


def test_migration_requires_explicit_confirmation_and_verified_backup_path(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    _legacy_database(database)

    with pytest.raises(ValueError, match="confirm_migration=True"):
        migrate_persistent_replay_database(database, backup)
    assert _schema_version(database) == 0
    assert not backup.exists()

    backup.write_bytes(b"operator-owned backup")
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        migrate_persistent_replay_database(
            database, backup, confirm_migration=True
        )
    assert _schema_version(database) == 0
    assert backup.read_bytes() == b"operator-owned backup"


def test_migration_failure_rolls_back_schema_and_keeps_verified_backup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from infrastructure.security import persistent_replay_migrate as migration_module

    database = tmp_path / "legacy.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _legacy_database(database)
    original_apply = migration_module.apply_schema_v1

    def fail_after_ddl(connection: sqlite3.Connection) -> None:
        original_apply(connection)
        raise RuntimeError("injected migration failure")

    monkeypatch.setattr(migration_module, "apply_schema_v1", fail_after_ddl)
    with pytest.raises(RuntimeError, match="injected migration failure"):
        migrate_persistent_replay_database(
            database, backup, confirm_migration=True
        )

    assert backup.is_file()
    assert _schema_version(database) == 0
    assert "sh3_replay_stage_executions" not in _table_names(database)
    assert check_database(
        database, _allow_unversioned_schema=True
    ).schema_version == 0
    assert check_database(
        backup, _allow_unversioned_schema=True
    ).schema_version == 0


def test_migration_rejects_future_schema_version_without_mutation(
    tmp_path: Path,
) -> None:
    database = tmp_path / "future.sqlite3"
    backup = tmp_path / "backup.sqlite3"
    _legacy_database(database)
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE sh3_schema_metadata ("
                           "singleton INTEGER PRIMARY KEY CHECK (singleton = 1), "
                           "schema_version INTEGER NOT NULL CHECK (schema_version >= 1), "
                           "updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
        connection.execute("INSERT INTO sh3_schema_metadata "
                           "(singleton, schema_version) VALUES (1, 5)")
    before_tables = _table_names(database)

    with pytest.raises(PersistentReplayReadinessError, match="no supported migration path"):
        migrate_persistent_replay_database(
            database, backup, confirm_migration=True
        )

    assert _schema_version(database) == 5
    assert _table_names(database) == before_tables
    assert not backup.exists()


def test_migration_is_idempotent_after_schema_reaches_current_version(
    tmp_path: Path,
) -> None:
    database = tmp_path / "legacy.sqlite3"
    backup = tmp_path / "legacy-backup.sqlite3"
    _legacy_database(database)

    first = migrate_persistent_replay_database(
        database, backup, confirm_migration=True
    )
    second = migrate_persistent_replay_database(
        database, backup, confirm_migration=True
    )

    assert first.already_current is False
    assert second.already_current is True
    assert second.backup_path is None
    assert second.applied_migrations == ()
    assert _schema_version(database) == CURRENT_SCHEMA_VERSION


def test_provisioning_sets_authoritative_database_schema_version(
    tmp_path: Path,
) -> None:
    from infrastructure.security.persistent_replay_provision import (
        provision_persistent_replay_database,
    )

    database = tmp_path / "new.sqlite3"
    report = provision_persistent_replay_database(
        database, confirm_first_use=True
    )
    assert report.schema_version == CURRENT_SCHEMA_VERSION
    assert _schema_version(database) == CURRENT_SCHEMA_VERSION



def test_pre_migration_backup_can_be_explicitly_restored_and_migrated(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.sqlite3"
    pre_migration_backup = tmp_path / "source-pre-migration.sqlite3"
    rejected_restore = tmp_path / "rejected-restore.sqlite3"
    recovered_copy = tmp_path / "recovered-version-zero.sqlite3"
    recovered_copy_backup = tmp_path / "recovered-copy-pre-migration.sqlite3"
    _legacy_database(source)

    migration = migrate_persistent_replay_database(
        source,
        pre_migration_backup,
        confirm_migration=True,
    )
    assert migration.source_schema_version == 0
    assert migration.target_schema_version == 4
    assert _schema_version(source) == 4
    assert _schema_version(pre_migration_backup) == 0

    # Ordinary restore remains fail-closed for a pre-migration backup.
    with pytest.raises(PersistentReplayReadinessError, match="schema version 0"):
        restore_database(pre_migration_backup, rejected_restore)
    assert not rejected_restore.exists()

    # Recovery is possible only through the explicit unversioned-schema opt-in.
    restored = restore_database(
        pre_migration_backup,
        recovered_copy,
        allow_unversioned_schema=True,
    )
    assert restored.database_path == recovered_copy.resolve()
    assert _schema_version(recovered_copy) == 0
    assert _table_names(recovered_copy) == _table_names(pre_migration_backup)
    with sqlite3.connect(recovered_copy) as connection:
        user_version_row = connection.execute("PRAGMA user_version").fetchone()
    assert user_version_row is not None
    assert user_version_row[0] == 115000

    # Restoring a version-0 backup does not bypass normal Runtime readiness.
    with pytest.raises(PersistentReplayReadinessError, match="schema version 0"):
        create_persistent_replay_stores(recovered_copy)
    assert _schema_version(recovered_copy) == 0

    # The recovered copy can be migrated explicitly with its own verified backup.
    recovered_migration = migrate_persistent_replay_database(
        recovered_copy,
        recovered_copy_backup,
        confirm_migration=True,
    )
    assert recovered_migration.source_schema_version == 0
    assert recovered_migration.target_schema_version == 4
    assert recovered_migration.backup_path == recovered_copy_backup.resolve()
    assert _schema_version(recovered_copy) == 4
    assert _schema_version(recovered_copy_backup) == 0
    assert recovered_migration.readiness.evidence_count == 1
    assert recovered_migration.readiness.replay_claim_count == 1
    with sqlite3.connect(recovered_copy) as connection:
        migrated_user_version_row = connection.execute(
            "PRAGMA user_version"
        ).fetchone()
    assert migrated_user_version_row is not None
    assert migrated_user_version_row[0] == 115000



def test_migration_1_to_2_failure_rolls_back_column_and_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from infrastructure.security import persistent_replay_migrate as migration_module
    from infrastructure.security.persistent_schema import apply_schema_v1

    database = tmp_path / "version-one-failure.sqlite3"
    backup = tmp_path / "version-one-failure-backup.sqlite3"
    _legacy_database(database)
    with sqlite3.connect(database, isolation_level=None) as connection:
        connection.execute("BEGIN IMMEDIATE")
        apply_schema_v1(connection)
        connection.execute("COMMIT")
    original_apply = migration_module.apply_schema_v2

    def fail_after_ddl(connection: sqlite3.Connection) -> None:
        original_apply(connection)
        raise RuntimeError("injected schema-v2 migration failure")

    monkeypatch.setattr(migration_module, "apply_schema_v2", fail_after_ddl)
    with pytest.raises(RuntimeError, match="injected schema-v2 migration failure"):
        migrate_persistent_replay_database(
            database, backup, confirm_migration=True
        )

    assert backup.is_file()
    assert _schema_version(backup) == 1
    assert _schema_version(database) == 1
    with sqlite3.connect(database) as connection:
        columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(sh3_evidence_records)")
        }
        user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    assert "integrity_metadata" not in columns
    assert user_version == 115000


def test_migration_1_to_2_adds_nullable_metadata_without_rewriting_legacy_rows(
    tmp_path: Path,
) -> None:
    from infrastructure.security.persistent_schema import (
        PersistentSchemaMigrationRequiredError,
        apply_schema_v1,
    )
    from infrastructure.security.persistent_store import SQLiteEvidenceStore


    database = tmp_path / "version-one.sqlite3"
    backup = tmp_path / "version-one-backup.sqlite3"
    evidence_id, integrity = _legacy_database(database)
    with sqlite3.connect(database) as connection:
        legacy_record_json = connection.execute(
            "SELECT record_json FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()[0]
    with sqlite3.connect(database, isolation_level=None) as connection:
        connection.execute("BEGIN IMMEDIATE")
        apply_schema_v1(connection)
        connection.execute("COMMIT")
    assert _schema_version(database) == 1
    with pytest.raises(PersistentSchemaMigrationRequiredError, match="schema version 1"):
        SQLiteEvidenceStore(database)
    with pytest.raises(PersistentReplayReadinessError, match="schema version 1"):
        create_persistent_replay_stores(database)

    report = migrate_persistent_replay_database(
        database, backup, confirm_migration=True
    )

    assert report.source_schema_version == 1
    assert report.target_schema_version == 4
    assert report.applied_migrations == ("0002_evidence_hmac_metadata", "0003_stage_hmac_metadata", "0004_operation_plan_hmac_metadata")
    assert _schema_version(backup) == 1
    assert _schema_version(database) == 4
    with sqlite3.connect(database) as connection:
        user_version = connection.execute("PRAGMA user_version").fetchone()[0]
        row = connection.execute(
            "SELECT record_json, integrity, integrity_metadata FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()
        column = next(
            item for item in connection.execute("PRAGMA table_info(sh3_evidence_records)")
            if item[1] == "integrity_metadata"
        )
    assert user_version == 115000
    assert row is not None
    assert row[0] == legacy_record_json
    assert row[1] == integrity
    assert row[2] is None
    assert column[3] == 0


def test_schema_v1_backup_can_be_explicitly_restored_and_migrated_to_v2(
    tmp_path: Path,
) -> None:
    from infrastructure.security.persistent_schema import apply_schema_v1

    source = tmp_path / "version-one-source.sqlite3"
    backup = tmp_path / "version-one-backup.sqlite3"
    rejected_destination = tmp_path / "version-one-rejected-restore.sqlite3"
    restored = tmp_path / "version-one-restored.sqlite3"
    migration_backup = tmp_path / "version-one-restored-pre-v2.sqlite3"
    evidence_id, integrity = _legacy_database(source)

    with sqlite3.connect(source, isolation_level=None) as connection:
        connection.execute("BEGIN IMMEDIATE")
        apply_schema_v1(connection)
        connection.execute("COMMIT")
    with sqlite3.connect(source) as connection:
        record_json_before = connection.execute(
            "SELECT record_json FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()[0]

    with (
        sqlite3.connect(source) as source_connection,
        sqlite3.connect(backup) as backup_connection,
    ):
        source_connection.backup(backup_connection)

    with pytest.raises(PersistentReplayReadinessError, match="schema version 1"):
        restore_database(backup, rejected_destination)
    assert not rejected_destination.exists()

    restore_report = restore_database(
        backup,
        restored,
        allow_legacy_schema=True,
    )
    assert restore_report.schema_version == 1
    assert _schema_version(restored) == 1
    with pytest.raises(PersistentReplayReadinessError, match="schema version 1"):
        check_database(restored)

    migration = migrate_persistent_replay_database(
        restored,
        migration_backup,
        confirm_migration=True,
    )
    assert migration.source_schema_version == 1
    assert migration.target_schema_version == 4
    assert migration.applied_migrations == ("0002_evidence_hmac_metadata", "0003_stage_hmac_metadata", "0004_operation_plan_hmac_metadata")
    assert _schema_version(restored) == 4
    assert _schema_version(migration_backup) == 1
    with sqlite3.connect(restored) as connection:
        row = connection.execute(
            "SELECT record_json, integrity, integrity_metadata "
            "FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()
    assert row is not None
    assert row[0] == record_json_before
    assert row[1] == integrity
    assert row[2] is None
def test_migration_3_to_4_adds_nullable_operation_metadata_and_preserves_backup(
    tmp_path: Path,
) -> None:
    database = tmp_path / "version-three.sqlite3"
    backup = tmp_path / "version-three-backup.sqlite3"
    evidence_id, integrity = _schema_v3_database(database)
    with sqlite3.connect(database) as connection:
        record_json_before = connection.execute(
            "SELECT record_json FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()[0]
        user_version_before = connection.execute("PRAGMA user_version").fetchone()[0]

    report = migrate_persistent_replay_database(
        database,
        backup,
        confirm_migration=True,
    )

    assert report.source_schema_version == 3
    assert report.target_schema_version == 4
    assert report.applied_migrations == ("0004_operation_plan_hmac_metadata",)
    assert report.backup_path == backup.resolve()
    assert _schema_version(backup) == 3
    assert _schema_version(database) == 4
    with sqlite3.connect(database) as connection:
        operation_column = next(
            row
            for row in connection.execute(
                "PRAGMA table_info(sh3_replay_operations)"
            )
            if row[1] == "result_integrity_metadata"
        )
        plan_column = next(
            row
            for row in connection.execute(
                "PRAGMA table_info(sh3_replay_operation_plans)"
            )
            if row[1] == "actions_integrity_metadata"
        )
        migrated_evidence = connection.execute(
            "SELECT record_json, integrity, integrity_metadata "
            "FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence_id,),
        ).fetchone()
        user_version_after = connection.execute("PRAGMA user_version").fetchone()[0]

    assert operation_column[2].upper() == "TEXT"
    assert operation_column[3] == 0
    assert plan_column[2].upper() == "TEXT"
    assert plan_column[3] == 0
    assert migrated_evidence == (record_json_before, integrity, None)
    assert user_version_after == user_version_before == 115000
    with sqlite3.connect(backup) as connection:
        backup_user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    assert backup_user_version == 115000


def test_migration_3_to_4_failure_rolls_back_both_columns_and_version(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from infrastructure.security import persistent_replay_migrate as migration_module

    database = tmp_path / "version-three-failure.sqlite3"
    backup = tmp_path / "version-three-failure-backup.sqlite3"
    _schema_v3_database(database)
    original_apply = migration_module.apply_schema_v4

    def fail_after_ddl(connection: sqlite3.Connection) -> None:
        original_apply(connection)
        raise RuntimeError("injected schema-v4 migration failure")

    monkeypatch.setattr(migration_module, "apply_schema_v4", fail_after_ddl)
    with pytest.raises(RuntimeError, match="injected schema-v4 migration failure"):
        migrate_persistent_replay_database(
            database,
            backup,
            confirm_migration=True,
        )

    assert backup.is_file()
    assert _schema_version(backup) == 3
    assert _schema_version(database) == 3
    with sqlite3.connect(database) as connection:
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
        user_version = connection.execute("PRAGMA user_version").fetchone()[0]

    assert "result_integrity_metadata" not in operation_columns
    assert "actions_integrity_metadata" not in plan_columns
    assert user_version == 115000
