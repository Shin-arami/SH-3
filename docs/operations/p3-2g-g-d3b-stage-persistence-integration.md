# P3-2G G-D3B — Stage Execution HMAC Integration

- **Finding:** G-04
- **Target branch:** `v2.2-development`
- **Feature branch:** `feat/p3-2g-g-d3b-stage-hmac-integration`
- **Baseline:** `4240040d9c72fe69451714e2d119b9d96f4732b1`
- **Scope:** completed rows in `sh3_replay_stage_executions` only
- **Status:** implementation candidate; production key provisioning and database migration are not authorized

## 1. Schema v3 and migration

Schema v3 adds nullable `result_integrity_metadata TEXT` to
`sh3_replay_stage_executions`. Existing `result_json`, `result_integrity`, stage
identity, generation, attempts, and timestamps are not rewritten or re-signed.
`PRAGMA user_version` remains untouched. Fresh provisioning applies v1, v2,
then v3. Existing v0/v1/v2 databases remain unavailable to store constructors
until explicit backup-first migration (0→1→2→3, 1→2→3, or 2→3).

## 2. Authentication contract

The integrity context uses purpose `persistent-replay`, record kind
`stage-execution`, record ID `idempotency_key`, and the modeled `cycle_id`.
The authenticated payload binds contract version, idempotency key, cycle ID and
fingerprint, stage name, input fingerprint, completed state, generation,
attempts, exact canonical `result_json`, exact legacy `result_integrity`, and
`updated_at`. The transient `owner_token` is not signed; it is required to be
NULL for completed rows and parent claim generation/lease fencing remains
transactionally enforced.

The legacy `sha256:` digest remains a compatibility checksum, not an HMAC.
HMAC metadata is stored separately and strictly parsed/canonicalized.

## 3. Explicit mode and no downgrade

`ReplayStageIntegrityMode.LEGACY_ONLY` is the default and rejects metadata rows
because no verifier is configured. `HMAC_REQUIRED` requires an injected
`IntegrityProvider`, signs every newly completed Stage row, and rejects any
completed row whose metadata is missing. Claimed rows never carry result data
or HMAC metadata. Evidence and Stage policies/providers are independent.

## 4. Transaction boundary

Stage result signing is performed before `BEGIN IMMEDIATE`. Completion uses a
read snapshot, signs outside SQLite, then starts a write transaction to recheck
parent ownership and the exact claimed-row generation/attempt snapshot before
atomically writing the completed result, legacy digest, timestamp, and HMAC
metadata. Reads, completed-result reuse, duplicate completion, and `verify_all`
close SQLite connections before invoking the external provider. Structural
`check_database()` validates metadata shape and legacy digest only; Runtime
performs `replay_stage_store.verify_all()` after structural readiness.

## 5. Verification required before merge

Run targeted Stage idempotency/HMAC, schema migration, readiness, Runtime, and
full-suite tests; Ruff and Mypy; inspect diffs for historical v1 DDL changes,
transaction/provider boundaries, row-field preservation, and accidental scope
expansion. Confirm backup preservation, v2→v3 and 0/1→3 paths, rollback behavior,
`PRAGMA user_version`, metadata-deletion downgrade rejection, recomputed-SHA
tampering, key rotation, provider failure, and concurrent completion races.

## 6. Non-goals

No Operation, Action Plan, Claim, Lease, Ownership, or rollback HMAC is added.
No real production key, KMS/HSM integration, workload identity, historical
re-signing, or production database migration is authorized. HMAC does not prove
freshness/completeness and does not detect deletion, truncation, replay of a
valid snapshot, or rollback. G-04 remains OPEN; Production Readiness remains
NOT APPROVED.
