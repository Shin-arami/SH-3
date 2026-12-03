# P3-2G G-D3A — Evidence Persistence HMAC Integration

- **Finding:** G-04
- **Target branch:** `v2.2-development`
- **Scope:** SQLite Evidence records only
- **Prerequisite:** G-D1 / PR #5 and G-D2 / PR #6 merged
- **Status:** Merged in PR #8 to `v2.2-development` on 2026-12-03; no production key or migration is authorized

## 1. Schema v2

`sh3_evidence_records.integrity_metadata TEXT NULL` stores canonical JSON for
`IntegrityMetadata.to_dict()`. The existing `record_json` and `integrity`
columns remain unchanged. NULL means no HMAC metadata and never means
HMAC-authenticated.

`CURRENT_SCHEMA_VERSION` is 2. `apply_schema_v1()` remains the stable
historical schema-1 migration. `apply_schema_v2()` adds the nullable Evidence
metadata column and updates the schema metadata to version 2 in one transaction.
Fresh first-use setup creates v1 then applies v2. Existing v0/v1 databases are
never upgraded by a store constructor; the migration command creates and
verifies a pre-migration backup before applying v0→1→2 or 1→2.
`PRAGMA user_version` remains untouched.

## 2. Evidence authentication contract

Context: purpose `persistent-replay`, record kind `evidence`, record ID
`evidence_id`; tenant/cycle/parent IDs remain null until modeled as first-class
Evidence fields.

The HMAC semantic payload binds `kind`, `source`, `subject_id`, `version`,
`collected_at`, `payload`, `trace_id`, and the exact legacy `integrity` string.
Persisted `record_json` is parsed with the strict JSON parser and its exact field
set is checked; the SQLite primary key must equal the signed Evidence record ID.
The legacy `sha256:` value remains a compatibility checksum only.
`EvidenceRecord.verify()` retains its historical legacy-only meaning; persistent
HMAC verification is a separate `SQLiteEvidenceStore` responsibility.

## 3. Externally selected policy

- `LEGACY_ONLY`: default; preserves existing writes/reads under legacy SHA-256
  semantics and must not receive an `IntegrityProvider`. Rows carrying HMAC
  metadata are rejected rather than treated as legacy.
- `HMAC_REQUIRED`: requires an `IntegrityProvider`, signs all new records, and
  rejects rows missing HMAC metadata.

The policy is injected through `SQLiteEvidenceStore`,
`create_persistent_replay_stores`, and `create_persistent_sh3_kernel`. No DB
metadata, global provider, or implicit environment discovery selects a mode.
There is deliberately no mixed legacy-read mode: a database writer could set a
previously present HMAC metadata column to NULL and make that row look legacy.
`HMAC_REQUIRED` therefore rejects every row with missing metadata. `LEGACY_ONLY`
rejects an injected provider and makes no authenticity claim. Existing legacy
rows remain usable only in that explicitly selected mode; an offline re-sealing
process requires a separate reviewed external inventory and is outside G-D3A.

## 4. Transaction and read boundary

Registration captures one canonical `record_json` snapshot, reconstructs
and re-verifies the legacy Evidence digest from that serialized snapshot, then
uses the reconstructed record for HMAC authentication. Later caller-side changes
to nested payload mappings cannot alter the signed content or the bytes stored
in SQLite. HMAC generation is completed before `BEGIN IMMEDIATE`. The record
and metadata are inserted atomically. Duplicate reads and insertion-race winners
are verified only after the SQLite transaction has ended. `get()`, `records()`,
and `verify_all()` close SQLite read connections before calling the provider.

`check_database()` remains structural and verifies legacy SHA-256 semantics;
it does not possess a key provider and cannot claim HMAC authenticity.
Authenticated Runtime initialization calls `verify_all()` after structural
readiness. `contains()` and `count()` remain non-cryptographic existence queries.

## 5. Required verification

Test schema v0/v1 migration, verified backups, rollback on DDL failure,
`PRAGMA user_version` preservation, future-version refusal, fresh v2
provisioning, HMAC round-trip after reopen, tampering with a recomputed legacy
SHA-256 digest, missing/unknown/malformed metadata, provider failure, key
rotation, metadata-deletion downgrade rejection, duplicate registration,
concurrent inserts, and proof that provider methods run outside SQLite write
transactions.

## 6. Explicit non-goals

This phase does not authenticate Stage, Operation, Action Plan, Claim, Lease,
or Ownership. It does not provision keys, configure workload identity, create a
vendor SDK client, re-sign legacy records, or perform production migration.
HMAC alone does not detect deletion, truncation, replay, or snapshot rollback.
G-04 remains OPEN and Production Readiness remains NOT APPROVED.
