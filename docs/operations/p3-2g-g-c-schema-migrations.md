# P3-2G G-C — Persistent Replay Database Schema Lifecycle

## Scope

The dedicated `sh3_schema_metadata.schema_version` value is authoritative for the SH-3 persistent replay schema. `PRAGMA user_version` remains an independent SQLite application marker because existing snapshot/restore contracts depend on its exact preservation. Version 1 defines the complete five-table persistent replay schema: Evidence, Replay Claims, Stage Executions, Operations, and Operation Plans. Version 2 adds nullable `sh3_evidence_records.integrity_metadata` for Evidence HMAC metadata.

The readiness CLI JSON contract remains unchanged: its `schema_version` field identifies the report format. The database schema version is not added to that JSON payload; migration output reports source and target database schema versions. The in-process `DatabaseReadinessReport.schema_version` identifies the database schema version.

## Version policy

- A newly provisioned, empty database is initialized at database schema version 2. First-use setup applies schema v1 and then schema v2 in one transaction.
- Existing pre-versioned databases are treated as version 0.
- Supported ordered migrations are 0 → 1 → 2 and 1 → 2.
- Existing version-0 or version-1 databases are not upgraded by store constructors or Runtime startup.
- Unknown, negative, or future versions fail closed. No downgrade or speculative repair is attempted.

## Migration procedure

Run from the repository root using Python 3.12 or newer:

```powershell
py -3.12 -m infrastructure.security.persistent_replay_migrate `
  --database "C:\data\sh3-replay.sqlite3" `
  --backup "C:\data\backups\sh3-replay-pre-v2.sqlite3" `
  --confirm-migration
```

The backup destination must not already exist. The migration acquires a SQLite write reservation, validates the source database, creates and verifies an online backup, and then applies the required ordered schema steps in one transaction. A version-0 database receives migrations 0001 and 0002. A version-1 database receives migration 0002 only. Migration 0002 adds the nullable Evidence `integrity_metadata` column and advances `sh3_schema_metadata.schema_version` to 2. Existing Evidence `record_json`, legacy `integrity` values, and Claim, Stage, Operation, and Action Plan rows are not rewritten or deleted.

If DDL fails before commit, SQLite rolls the schema changes and schema metadata update back together. The source remains at its original schema version (0 or 1), the verified backup is retained, and the pre-existing `PRAGMA user_version` value remains untouched. A database already at version 2 is reported as current; the migration does not create or overwrite a backup in that case.

## Startup and readiness behavior

`check_database()` remains read-only and requires database schema version 2 by default. It performs structural checks and legacy Evidence digest validation, but it has no key provider and does not prove HMAC authenticity. The Runtime Factory validates an existing database before constructing stores. Existing version-0 and version-1 databases are rejected until explicitly migrated. Store constructors initialize a truly new/empty SQLite file to version 2 only; they do not upgrade existing historical databases.

The explicit first-use Provisioner creates a new database and verifies that it reaches version 2. Runtime creation of a missing database remains opt-in through the existing `create_if_missing=True` pathway.

## Action Plan compatibility is separate

Database schema version 1 or 2 does not convert legacy Action Plan version-1 rows into Action Plan version 2. G-B's Action contract checks remain in force. A database schema migration updates the SQLite table layout only; it does not fabricate implementation or rollback compatibility metadata for historical Action Plans.

## Recovery

A pre-migration backup may be schema version 0 or 1. It is not runtime-ready until migrated to version 2. If migration DDL fails, the source remains at its original version and the verified backup is retained. If a post-commit operational check fails, stop application writers and preserve both files.

Restore the verified pre-migration backup to a separate, non-existing path with the explicit legacy recovery opt-in:

```python
restore_database(backup_path, recovery_path, allow_legacy_schema=True)
```

The opt-in permits verification and restoration of a schema-0 or schema-1 snapshot; it does not make the restored copy runtime-ready. Then run the explicit migration against the restored copy, using a new, non-existing backup path. A version-0 copy follows 0 → 1 → 2; a version-1 copy follows 1 → 2. Never overwrite the original or delete historical rows to bypass a readiness failure.

## Verification

Tests cover version-0 migration to version 2, version-1 migration to version 2, exact preservation of Evidence `record_json` and legacy integrity values, pre-migration backup publication and explicit recovery, migration failure rollback, future-version refusal, `PRAGMA user_version` preservation, read-only readiness, Runtime refusal before migration, first-use version-2 initialization, and idempotent re-entry for an already-current database.

## Evidence HMAC metadata (schema version 2)

Version 2 adds nullable `integrity_metadata TEXT` to `sh3_evidence_records`. The column stores canonical public `IntegrityMetadata` JSON only. It never contains raw key bytes or workload credentials. Existing version-0/1 Evidence rows retain their `record_json` and legacy `integrity` values exactly and are not re-signed. NULL metadata remains legacy and is not HMAC authenticity proof.

Fresh first-use initialization creates v1 then applies v2 before Runtime uses the file. Store constructors do not upgrade existing version-0 or version-1 databases; use the explicit migration command with a new verified backup path.

The ordinary `check_database()` command performs structural checks and legacy Evidence digest validation. Authenticated Runtime startup additionally requires externally injected integrity policy/provider configuration and invokes the Evidence HMAC verification scan after SQLite read connections close. HMAC_REQUIRED rejects any Evidence row with missing HMAC metadata.
