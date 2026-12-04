# P3-2G G-D3C — Operation Result and Action Plan HMAC Design

- **Finding:** G-04
- **Status:** design candidate; not implementation approval
- **Target branch:** `v2.2-development`
- **Current baseline:** `f0f5e1912a9ce3916122aff830cf9f69d87e2d1d` (PR #9 merge)
- **Prerequisites:** G-D1/G-D2, G-D3A Evidence HMAC, and G-D3B Stage HMAC merged
- **Proposed schema:** v4, explicit migration 3→4

## 1. Objective and scope

Authenticate two persisted record families that remain protected only by unkeyed SHA-256 digests:

1. Completed Action/Rollback outcomes in `sh3_replay_operations`.
2. Immutable ordered Action Plan content in `sh3_replay_operation_plans`.

Keep Operation results and Action Plans in one G-D3C boundary because they share `SQLiteReplayOperationStore`, Runtime wiring, readiness validation, tenant scoping, and the same external provider trust boundary. Keep Claim/Lease/Ownership authentication separate as G-D3D.

This design does not authorize production key provisioning, an external SDK implementation, production database migration, historical re-signing, or deployment changes.

## 2. Current code surfaces inspected at the G-D3B merge baseline

- `infrastructure/security/persistent_operation_store.py` defines `SQLiteReplayOperationStore`, `sh3_replay_operations`, and `sh3_replay_operation_plans`.
- Operation outcomes store canonical `result_json` plus an unkeyed `result_integrity` SHA-256 digest.
- Action Plans store canonical `actions_json` plus an unkeyed `actions_integrity` SHA-256 digest. Plan version 2 binds Action name, contract ID, implementation version, rollback version, and replay policy.
- `get()`, `begin()`, `complete()`, and `get_or_create_action_plan()` currently return/reuse completed records after local integrity and compatibility checks; no HMAC provider is configured for these records.
- `infrastructure/security/persistent_replay_ops.py` validates structure, parent links, tenant-scoped identity, Action/Rollback state, Action Plan contracts, and SHA-256 digests. It does not authenticate HMAC metadata.
- `infrastructure/security/persistent_replay_runtime.py` constructs the operation store and runs structural readiness; G-D3C must inject the Operation policy/provider and run `verify_all()` after readiness.
- `persistent_schema.py` version 1 creates both Operation tables. Schema v3 currently carries the Stage HMAC metadata column only.

## 3. Schema v4 proposal

Add two nullable `TEXT` columns:

- `sh3_replay_operations.result_integrity_metadata`
- `sh3_replay_operation_plans.actions_integrity_metadata`

Add `validate_schema_v4_objects()` and `apply_schema_v4()` with an explicit source-version requirement of 3. Fresh provisioning applies v1→v2→v3→v4 in one transaction. Existing v0/v1/v2/v3 databases are not upgraded by ordinary constructors or readiness checks; they require the explicit backup-first migration runner.

Migration 3→4 must:

- Publish and verify a pre-migration backup before DDL.
- Apply both `ALTER TABLE ... ADD COLUMN ... TEXT` operations and advance `sh3_schema_metadata.schema_version` in one transaction.
- Preserve every existing Operation and Plan field byte-for-byte/logically exactly, including JSON, legacy SHA-256 values, tenant scope, identity, generation, attempts, ownership, and timestamps.
- Leave both new metadata columns NULL for historical rows; never re-label SHA-256 as HMAC and never re-sign historical data.
- Preserve `PRAGMA user_version` exactly.
- Roll back both DDL operations and the schema marker on failure; retain the verified backup.

## 4. Authentication contexts and payloads

Use the existing `IntegrityProvider`, `IntegrityContext`, `IntegrityMetadata`, and `HMACSHA256IntegrityProvider`. Keep Evidence and Stage settings independent; add an explicit Operation integrity mode/provider rather than reusing their mode fields implicitly.

### 4.1 Operation result

Proposed context:

- `purpose="persistent-replay"`
- `record_kind="operation-execution"`
- `record_id=idempotency_key`
- `tenant_id=tenant_id` (global scope remains `None`, corresponding to the stored empty `tenant_scope`)
- `cycle_id=cycle_id`
- `parent_id=parent_stage_key`

The authenticated payload must bind the exact tenant scope, idempotency key, cycle ID and fingerprint, parent Stage key, operation kind, operation name, ordinal, parent Action key for Rollback, input fingerprint, completed state, generation, attempts, exact canonical `result_json`, exact legacy `result_integrity`, and `updated_at`.

### 4.2 Action Plan

Proposed context:

- `purpose="persistent-replay"`
- `record_kind="operation-plan"`
- `record_id=parent_stage_key`
- `tenant_id=tenant_id`
- `cycle_id=cycle_id`
- `parent_id=parent_stage_key`

The authenticated payload must bind tenant scope, parent Stage key, cycle ID and fingerprint, plan version, exact canonical `actions_json`, and exact legacy `actions_integrity`.

The Action Plan's `generation`, `owner_token`, and `updated_at` are mutable lease/ownership fields: `get_or_create_action_plan()` updates them during takeover. Do not include those mutable fields in the immutable plan-content HMAC unless a separately designed re-sign protocol is approved. Continue to validate those fields transactionally against the active parent Claim and Stage. Their broader authenticity belongs to G-D3D, not this plan-content signature.

## 5. Mode, legacy policy, and downgrade behavior

Add `ReplayOperationIntegrityMode` with `LEGACY_ONLY` and `HMAC_REQUIRED` and an independently injected `IntegrityProvider`.

| Mode | Completed row/plan has NULL HMAC metadata | Completed row/plan has HMAC metadata | New completion/plan write |
|---|---|---|---|
| `LEGACY_ONLY`, no Provider | Accept only after canonical JSON and legacy SHA-256 validation | Reject; no verifier is available | Store legacy SHA-256 only; do not create HMAC metadata |
| `LEGACY_ONLY`, Provider configured | Accept only after canonical JSON and legacy SHA-256 validation | Verify HMAC with the configured Provider; reject any verification failure | Store legacy SHA-256 only; do not create HMAC metadata |
| `HMAC_REQUIRED`, Provider required | Reject; historical NULL metadata is not accepted | Verify HMAC with the configured Provider; reject any verification failure | Authenticate and persist HMAC metadata for every newly completed Operation result and newly created Action Plan |

Additional rules:

- Every HMAC-bearing record requires a configured verifier, regardless of the selected mode. A missing Provider must never cause the record to be treated as legacy.
- `LEGACY_ONLY` is an explicit compatibility policy for historical SHA-256-only data. It does not provide metadata-presence enforcement: a deployment that switches from `HMAC_REQUIRED` to `LEGACY_ONLY` can no longer distinguish an old NULL-metadata row from a row whose HMAC metadata was deleted. Such a mode change is an explicit security downgrade and must not occur automatically. Deployments requiring HMAC-presence enforcement must run `HMAC_REQUIRED` continuously.
- `HMAC_REQUIRED` requires an injected Provider at configuration/construction time and signs every newly completed in-scope record. Claimed/incomplete rows remain unsigned until completion.
- Do not add a mixed or fallback mode that accepts HMAC metadata after verification failure or silently downgrades missing metadata to SHA-256.
- After a v3→v4 migration, old rows intentionally have NULL metadata. They remain usable only under the explicitly selected `LEGACY_ONLY` policy until a separately authorized reconciliation/re-signing procedure exists. `HMAC_REQUIRED` must refuse these rows.

## 6. Transaction and verification boundaries

External signer/verifier calls must never execute while a SQLite write transaction is open.

- Operation `complete()` for a claimed row: Before calling the Provider, choose and freeze the exact updated_at value. Include that exact value in the authenticated payload and persist the same value unchanged after BEGIN IMMEDIATE revalidation. Never recompute updated_at after signing. capture a read snapshot and validate identity/parent preconditions; close the read connection; authenticate the proposed canonical result outside SQLite; open `BEGIN IMMEDIATE`; revalidate the parent Claim, parent Stage, parent Action (for Rollback), Operation state, generation, attempts, owner token, `updated_at`, and the complete row snapshot; atomically write the completed result, legacy digest, timestamp, and HMAC metadata. Abort without publishing any result or metadata if the snapshot or ownership changed.
- Operation `complete()` for an already-completed row (idempotent retry): read and materialize the complete persisted row plus its HMAC metadata; close the read connection; verify the stored HMAC outside SQLite and compare the canonical requested result/digest with the authenticated stored result; open a new transaction; revalidate Claim/Stage/parent-Action ownership and state, and compare the complete current row—including result JSON, legacy digest, HMAC metadata, generation, attempts, and `updated_at`—with the authenticated snapshot. Return only if the row is unchanged and ownership checks still pass; otherwise fail closed. Do not return a completed result from inside the transaction used to fetch or compare it.
- Operation `get()` and completed-result reuse from `begin()`: materialize the row, close SQLite, then verify HMAC. Where an ownership decision is required, revalidate that decision transactionally before returning a result.
- Action Plan `get_or_create_action_plan()`: preflight and snapshot existing plan, close SQLite, then authenticate a new plan or verify an existing one. Reopen a write transaction and revalidate Claim/Stage ownership plus the exact plan snapshot before insert/takeover/return. Keep the HMAC payload limited to immutable plan content so generation takeover does not require an in-transaction external signing call.
- `verify_all()`: read all Operation and Plan rows, close the SQLite connection, then verify records according to the configured integrity mode. Under HMAC_REQUIRED, claimed Operations with NULL result_integrity_metadata are allowed, while claimed Operations with non-NULL metadata are rejected. Completed Operations require non-NULL metadata and successful HMAC verification. Every Action Plan requires non-NULL metadata and successful HMAC verification. Under LEGACY_ONLY, records with NULL HMAC metadata are accepted only after canonical JSON and legacy SHA-256 validation; records with non-NULL HMAC metadata require a configured Provider and successful HMAC verification. Any malformed metadata or verification failure fails closed.
- `check_database()`: remain structural/read-only. Strictly parse metadata JSON and validate canonical metadata shape plus legacy digest, but do not claim HMAC authenticity without a provider. For `sh3_replay_operations`, reject any claimed row that contains non-NULL `result_integrity_metadata`; claimed/incomplete Operations remain unsigned until completion, including in `HMAC_REQUIRED` mode.
- Runtime: after structural readiness and after SQLite connections are closed, run Evidence, Stage, and Operation `verify_all()` using their separately injected policies/providers.

## 7. Required tests

- HMAC round-trip and restart verification for an Operation result and an Action Plan.
- Database-writer tampering of result/plan JSON followed by recomputation of SHA-256 is rejected by HMAC.
- Bind and reject substitution across tenant, cycle, parent Stage, Action/Rollback kind, ordinal, parent Action, input fingerprint, and Plan version.
- Missing metadata, deleted metadata, malformed/noncanonical metadata, unknown key ID, wrong key, and invalid verification result fail closed.
- HMAC metadata without a configured verifier is rejected; HMAC_REQUIRED rejects historical NULL metadata.
- Provider failure leaves an Operation claimed with no partial result or leaves a new Action Plan absent; no partial HMAC metadata is published.
- Provider authenticate/verify can acquire `BEGIN IMMEDIATE` from another connection, proving no SQLite write transaction is held across provider I/O.
- Concurrent duplicate Operation completion and concurrent plan creation/takeover preserve a single authenticated immutable result/plan.
- Plan generation takeover retains the same valid content HMAC while updating only mutable ownership fields.
- Rollback result binds its parent Action and cannot be transplanted to another Action.
- Runtime startup `verify_all()` detects a bad Operation or Plan tag.
- v3→v4 migration preserves all legacy Operation/Plan values and `PRAGMA user_version`, creates a verified backup, and rolls back atomically on injected DDL failure.
- Legacy policy remains explicit; no SHA-256 value is represented as HMAC.
- HMAC metadata on a claimed Operation is rejected structurally; HMAC_REQUIRED accepts an unsigned claimed row but requires metadata after completion.

## 8. Non-goals and dependencies

- G-D3C does not add HMAC to Claims, Lease expiry, Owner Token, or ownership-generation transitions; those remain G-D3D.
- It does not solve tenant isolation as an authorization boundary; the tenancy model remains G-08.
- It does not prevent database deletion, truncation, omission, replay of a valid snapshot, or rollback. Those require an independent external monotonic checkpoint or append-only trust anchor.
- It does not provision production keys, KMS/HSM clients, workload identity, remote authorization, or production backup/restore controls.
- No production database migration or historical re-signing is authorized.

## 9. Exit criteria for G-D3C

G-D3C may be proposed for merge only after schema-v4 migration/rollback tests, Operation and Plan tampering tests, provider-boundary concurrency tests, Runtime startup verification, Ruff, Mypy, focused tests, full pytest, and GitHub CI/Security checks pass. The PR must document the exact legacy policy and explicitly retain G-04 as OPEN.

G-04 remains OPEN until G-D3D and the operational trust-boundary requirements are also completed and independently reviewed. Production Readiness remains NOT APPROVED.
