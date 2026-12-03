# P3-2G G-C — Persistent Replay Database Schema Lifecycle

## Scope

The dedicated `sh3_schema_metadata.schema_version` value is authoritative for the SH-3 persistent replay schema. `PRAGMA user_version` remains an independent SQLite application marker because existing snapshot/restore contracts depend on its exact preservation. Version 1 defines the complete five-table persistent replay schema: Evidence, Replay Claims, Stage Executions, Operations, and Operation Plans. Version 2 adds nullable `sh3_evidence_records.integrity_metadata` for Evidence HMAC metadata. Version 3 adds nullable `sh3_replay_stage_executions.result_integrity_metadata` for Stage result HMAC metadata.

The readiness CLI JSON contract remains unchanged: its `schema_version` field identifies the report format. The database schema version is not added to that JSON payload; migration output reports source and target database schema versions. The in-process `DatabaseReadinessReport.schema_version` identifies the database schema version.

## Version policy

- A newly provisioned, empty database is initialized at database schema version 3. First-use setup applies schema v1, v2, and v3 in one transaction.
- Existing pre-versioned databases are treated as version 0.
- Supported ordered migrations are 0 → 1 → 2 → 3, 1 → 2 → 3, and 2 → 3.
- Existing version-0, version-1, or version-2 databases are not upgraded by store constructors or Runtime startup.
- Unknown, negative, or future versions fail closed. No downgrade or speculative repair is attempted.

## Migration procedure

Run from the repository root using Python 3.12 or newer:

```powershell
py -3.12 -m infrastructure.security.persistent_replay_migrate `
  --database "C:\data\sh3-replay.sqlite3" `
  --backup "C:\data\backups\sh3-replay-pre-v3.sqlite3" `
  --confirm-migration
```

The backup destination must not already exist. The migration acquires a SQLite write reservation, validates the source database, creates and verifies an online backup, and then applies the required ordered schema steps in one transaction. A version-0 database receives migrations 0001, 0002, and 0003; a version-1 database receives 0002 and 0003; a version-2 database receives 0003 only. Migration 0002 adds Evidence `integrity_metadata`; migration 0003 adds Stage `result_integrity_metadata` and advances the schema marker to 3. Existing Evidence and Stage results, legacy digests, identity, ownership, and timestamp fields are not re-signed or rewritten.

If DDL fails before commit, SQLite rolls the schema changes and schema metadata update back together. The source remains at its original schema version (0, 1, or 2), the verified backup is retained, and the pre-existing `PRAGMA user_version` value remains untouched. A database already at version 3 is reported as current; the migration does not create or overwrite a backup in that case.

## Startup and readiness behavior

`check_database()` remains read-only and requires database schema version 3 by default. It performs structural checks, canonical HMAC metadata shape validation, and legacy Evidence/Stage digest validation, but it has no key provider and does not prove HMAC authenticity. The Runtime Factory validates an existing database before constructing stores. Existing version-0, version-1, and version-2 databases are rejected until explicitly migrated. Store constructors initialize a truly new/empty SQLite file to version 3 only; they do not upgrade existing historical databases.

The explicit first-use Provisioner creates a new database and verifies that it reaches version 3. Runtime creation of a missing database remains opt-in through the existing `create_if_missing=True` pathway.

## Action Plan compatibility is separate

Database schema version 1, 2, or 3 does not convert legacy Action Plan version-1 rows into Action Plan version 2. G-B's Action contract checks remain in force. A database schema migration updates the SQLite table layout only; it does not fabricate implementation or rollback compatibility metadata for historical Action Plans.

## Recovery

A pre-migration backup may be schema version 0, 1, or 2. It is not runtime-ready until migrated to version 3. If migration DDL fails, the source remains at its original version and the verified backup is retained. If a post-commit operational check fails, stop application writers and preserve both files.

Restore the verified pre-migration backup to a separate, non-existing path with the explicit legacy recovery opt-in:

```python
restore_database(backup_path, recovery_path, allow_legacy_schema=True)
```

The opt-in permits verification and restoration of a schema-0, schema-1, or schema-2 snapshot; it does not make the restored copy runtime-ready. Then run the explicit migration against the restored copy, using a new, non-existing backup path. A version-0 copy follows 0 → 1 → 2 → 3; a version-1 copy follows 1 → 2 → 3; a version-2 copy follows 2 → 3. Never overwrite the original or delete historical rows to bypass a readiness failure.

## Verification

Tests cover version-0 and version-1 migrations through version 3, version-2 to version-3 migration, Stage row preservation without re-signing, exact preservation of Evidence `record_json` and legacy integrity values, pre-migration backup publication and explicit recovery, migration failure rollback, future-version refusal, `PRAGMA user_version` preservation, read-only readiness, Runtime refusal before migration, first-use version-3 initialization, and idempotent re-entry for an already-current database.

## Evidence HMAC metadata (schema version 2)

Version 2 adds nullable `integrity_metadata TEXT` to `sh3_evidence_records`. The column stores canonical public `IntegrityMetadata` JSON only. It never contains raw key bytes or workload credentials. Existing version-0/1 Evidence rows retain their `record_json` and legacy `integrity` values exactly and are not re-signed. NULL metadata remains legacy and is not HMAC authenticity proof.

This section records the historical schema-v2 Evidence HMAC step. Current first-use initialization applies schema v1, v2, and then v3 before Runtime uses the file. Store constructors do not upgrade existing version-0, version-1, or version-2 databases; use the explicit migration command with a new verified backup path.

The ordinary `check_database()` command performs structural checks and legacy Evidence digest validation. Authenticated Runtime startup additionally requires externally injected integrity policy/provider configuration and invokes the Evidence HMAC verification scan after SQLite read connections close. HMAC_REQUIRED rejects any Evidence row with missing HMAC metadata.


## Stage HMAC metadata (schema version 3)

Version 3 adds nullable `result_integrity_metadata TEXT` to
`sh3_replay_stage_executions`. Existing Stage rows retain their exact result JSON,
legacy SHA-256 digest, identity, generation, attempts, and timestamp; migration
does not re-sign historical rows. The metadata stores canonical public
`IntegrityMetadata` JSON and never key material.

The G-D3B candidate applies v3 after the historical v1/v2 migrations.
`ReplayStageIntegrityMode.LEGACY_ONLY` remains the default and rejects rows
containing HMAC metadata without a verifier. `HMAC_REQUIRED` requires an injected
provider and rejects completed rows with missing metadata. Structural readiness
checks metadata shape but does not authenticate tags; authenticated Runtime
startup verifies all Stage results after SQLite connections close. Evidence and
Stage providers are configured independently.
