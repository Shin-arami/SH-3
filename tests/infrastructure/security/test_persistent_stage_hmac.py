from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from infrastructure.security.integrity import (
    HMACSHA256IntegrityProvider,
    IntegrityContext,
    IntegrityMetadata,
)
from infrastructure.security.persistent_replay_migrate import (
    migrate_persistent_replay_database,
)
from infrastructure.security.persistent_replay_ops import (
    PersistentReplayReadinessError,
    check_database,
)
from infrastructure.security.persistent_replay_runtime import (
    create_persistent_replay_stores,
)
from infrastructure.security.persistent_schema import (
    apply_schema_v1,
    apply_schema_v2,
)
from infrastructure.security.persistent_store import (
    PersistentEvidenceIntegrityError,
    ReplayClaimOwnershipError,
    ReplayClaimStatus,
    ReplayStageExecution,
    ReplayStageKey,
    ReplayStageStatus,
    SQLiteReplayClaimStore,
    SQLiteReplayStageStore,
)
from infrastructure.security.replay_stage_integrity import (
    ReplayStageIntegrityMode,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)


class _TestKeyProvider:
    def __init__(self) -> None:
        self.keys = {"stage-v1": b"s" * 32, "stage-v2": b"t" * 32}
        self.active = "stage-v1"
        self.calls: list[str] = []

    def active_key_id(self, *, purpose: str) -> str:
        self.calls.append("active")
        assert purpose == "persistent-replay"
        return self.active

    def sign_active(self, *, purpose: str, message: bytes) -> tuple[str, bytes]:
        self.calls.append("sign")
        tag = hmac.new(self.keys[self.active], message, hashlib.sha256).digest()
        return self.active, tag

    def verify(self, *, key_id: str, purpose: str, message: bytes, tag: bytes) -> bool:
        self.calls.append("verify")
        key = self.keys.get(key_id)
        if purpose != "persistent-replay" or key is None:
            return False
        expected = hmac.new(key, message, hashlib.sha256).digest()
        return hmac.compare_digest(expected, tag)


def _provider(key_provider: _TestKeyProvider) -> HMACSHA256IntegrityProvider:
    return HMACSHA256IntegrityProvider(key_provider)


def _setup(
    database: Path, provider: _TestKeyProvider
) -> tuple[SQLiteReplayClaimStore, SQLiteReplayStageStore, ReplayStageKey, str, int]:
    claims = SQLiteReplayClaimStore(database)
    stages = SQLiteReplayStageStore(
        database,
        integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(provider),
    )
    owner = claims.claim(
        "stage-hmac-cycle", "sha256:stage-hmac-input",
        lease_seconds=120.0, now=NOW,
    )
    assert owner.status is ReplayClaimStatus.CLAIMED and owner.owner_token is not None
    key = ReplayStageKey.create(
        owner.cycle_id, owner.fingerprint, "learning.record",
        {"result_id": "stage-hmac-result"},
    )
    stages.begin(key, owner.owner_token, owner.generation, now=NOW)
    return claims, stages, key, owner.owner_token, owner.generation


def _complete(
    stages: SQLiteReplayStageStore, key: ReplayStageKey,
    owner: str, generation: int,
) -> None:
    stages.complete(
        key, owner, generation,
        {"status": "completed", "score": 0.91},
        now=NOW + timedelta(seconds=1),
    )


def test_completed_stage_rejects_stale_parent_claim_owner(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-stale-completion-owner.sqlite3"
    keys = _TestKeyProvider()
    claims, stages, key, original_owner, original_generation = _setup(
        database, keys
    )
    _complete(stages, key, original_owner, original_generation)

    assert claims.release(
        key.cycle_id,
        original_owner,
        original_generation,
        now=NOW + timedelta(seconds=2),
    )
    replacement = claims.claim(
        key.cycle_id,
        key.cycle_fingerprint,
        lease_seconds=120.0,
        now=NOW + timedelta(seconds=3),
    )
    assert replacement.status is ReplayClaimStatus.CLAIMED
    assert replacement.owner_token is not None
    assert replacement.generation == original_generation + 1

    with pytest.raises(
        ReplayClaimOwnershipError, match="replay claim ownership was lost"
    ):
        stages.complete(
            key,
            original_owner,
            original_generation,
            {"status": "completed", "score": 0.91},
            now=NOW + timedelta(seconds=4),
        )

    replay = stages.begin(
        key,
        replacement.owner_token,
        replacement.generation,
        now=NOW + timedelta(seconds=4),
    )
    assert replay.status is ReplayStageStatus.COMPLETED
    assert replay.result == {"status": "completed", "score": 0.91}


def test_stage_hmac_round_trip_reopen_and_verify_all(tmp_path: Path) -> None:
    database = tmp_path / "stage-hmac.sqlite3"
    keys = _TestKeyProvider()
    _, stages, key, owner, generation = _setup(database, keys)
    _complete(stages, key, owner, generation)

    with sqlite3.connect(database) as connection:
        metadata_json = connection.execute(
            "SELECT result_integrity_metadata FROM sh3_replay_stage_executions "
            "WHERE idempotency_key = ?",
            (key.idempotency_key,),
        ).fetchone()[0]
    assert isinstance(json.loads(metadata_json), dict)

    reopened = SQLiteReplayStageStore(
        database,
        integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(keys),
    )
    execution = reopened.get(key)
    assert execution is not None and execution.status is ReplayStageStatus.COMPLETED
    assert execution.result == {"status": "completed", "score": 0.91}
    assert reopened.verify_all() == 1
    replay = reopened.begin(key, owner, generation, now=NOW + timedelta(seconds=2))
    assert replay.status is ReplayStageStatus.COMPLETED


def test_stage_hmac_detects_database_writer_recomputing_legacy_sha256(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-tamper.sqlite3"
    keys = _TestKeyProvider()
    _, stages, key, owner, generation = _setup(database, keys)
    _complete(stages, key, owner, generation)
    forged = '{"score":0.12,"status":"completed"}'
    digest = "sha256:" + hashlib.sha256(forged.encode("utf-8")).hexdigest()
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_stage_executions SET result_json = ?, "
            "result_integrity = ? "
            "WHERE idempotency_key = ?",
            (forged, digest, key.idempotency_key),
        )
    with pytest.raises(
        PersistentEvidenceIntegrityError, match="Stage HMAC verification failed"
    ):
        stages.get(key)


def test_concurrent_duplicate_completion_uses_one_authenticated_result(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-complete-race.sqlite3"
    keys = _TestKeyProvider()
    _, stages, key, owner, generation = _setup(database, keys)
    second_store = SQLiteReplayStageStore(
        database,
        integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(keys),
    )

    def complete(store: SQLiteReplayStageStore) -> ReplayStageExecution:
        return store.complete(
            key,
            owner,
            generation,
            {"status": "completed", "score": 0.91},
            now=NOW + timedelta(seconds=1),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(complete, stages)
        second_future = executor.submit(complete, second_store)
        first = first_future.result()
        second = second_future.result()

    assert first.status is ReplayStageStatus.COMPLETED
    assert second.status is ReplayStageStatus.COMPLETED
    assert first.result == second.result == {"status": "completed", "score": 0.91}
    assert stages.verify_all() == 1
    with sqlite3.connect(database) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM sh3_replay_stage_executions "
            "WHERE idempotency_key = ? AND result_integrity_metadata IS NOT NULL",
            (key.idempotency_key,),
        ).fetchone()[0]
    assert count == 1


def test_hmac_required_rejects_metadata_deletion_and_legacy_mode_rejects_metadata(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-downgrade.sqlite3"
    keys = _TestKeyProvider()
    _, stages, key, owner, generation = _setup(database, keys)
    _complete(stages, key, owner, generation)
    legacy = SQLiteReplayStageStore(database)
    with pytest.raises(
        PersistentEvidenceIntegrityError, match="no verifier is configured"
    ):
        legacy.get(key)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_stage_executions SET result_integrity_metadata = NULL "
            "WHERE idempotency_key = ?", (key.idempotency_key,),
        )
    with pytest.raises(PersistentEvidenceIntegrityError, match="metadata is required"):
        stages.get(key)


def test_stage_hmac_binds_generation_attempts_and_updated_at(tmp_path: Path) -> None:
    for column, value in (("generation", 2), ("attempts", 2), ("updated_at", 999.0)):
        database = tmp_path / f"stage-hmac-{column}.sqlite3"
        keys = _TestKeyProvider()
        _, stages, key, owner, generation = _setup(database, keys)
        _complete(stages, key, owner, generation)
        with sqlite3.connect(database) as connection:
            connection.execute(
                "UPDATE sh3_replay_stage_executions "
                f"SET {column} = ? WHERE idempotency_key = ?",
                (value, key.idempotency_key),
            )
        with pytest.raises(
            PersistentEvidenceIntegrityError,
            match="Stage HMAC verification failed",
        ):
            stages.get(key)


def test_provider_failure_leaves_stage_claimed_without_partial_result(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-provider-failure.sqlite3"
    claims = SQLiteReplayClaimStore(database)
    owner = claims.claim(
        "provider-failure-cycle", "sha256:provider-failure",
        lease_seconds=60.0, now=NOW,
    )
    assert owner.owner_token is not None
    key = ReplayStageKey.create(owner.cycle_id, owner.fingerprint, "stage", {"x": 1})
    class FailingProvider:
        def authenticate(
            self, context: IntegrityContext, payload: Mapping[str, object]
        ) -> IntegrityMetadata:
            raise RuntimeError("signing unavailable")

        def verify(
            self, context: IntegrityContext, payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            return False
    stages = SQLiteReplayStageStore(
        database, integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        integrity_provider=FailingProvider(),
    )
    stages.begin(key, owner.owner_token, owner.generation, now=NOW)
    with pytest.raises(PersistentEvidenceIntegrityError, match="authentication failed"):
        stages.complete(
            key, owner.owner_token, owner.generation, {"x": 2},
            now=NOW + timedelta(seconds=1),
        )
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT state, result_json, result_integrity, result_integrity_metadata "
            "FROM sh3_replay_stage_executions WHERE idempotency_key = ?",
            (key.idempotency_key,),
        ).fetchone()
    assert row == ("claimed", None, None, None)


def test_stage_provider_calls_are_outside_sqlite_write_transactions(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-no-lock.sqlite3"
    delegate = _provider(_TestKeyProvider())
    class LockCheckingProvider:
        calls = 0

        def _check_unlocked(self) -> None:
            self.calls += 1
            connection = sqlite3.connect(database, timeout=0.05, isolation_level=None)
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("ROLLBACK")
            finally:
                connection.close()

        def authenticate(
            self, context: IntegrityContext, payload: Mapping[str, object]
        ) -> IntegrityMetadata:
            self._check_unlocked()
            return delegate.authenticate(context, payload)

        def verify(
            self, context: IntegrityContext, payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            self._check_unlocked()
            return delegate.verify(context, payload, metadata)
    provider = LockCheckingProvider()
    claims = SQLiteReplayClaimStore(database)
    stages = SQLiteReplayStageStore(
        database, integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider,
    )
    owner = claims.claim("no-lock-cycle", "sha256:no-lock", lease_seconds=60.0, now=NOW)
    assert owner.owner_token is not None
    key = ReplayStageKey.create(
        owner.cycle_id, owner.fingerprint, "stage", {"input": 1}
    )
    stages.begin(key, owner.owner_token, owner.generation, now=NOW)
    _complete(stages, key, owner.owner_token, owner.generation)
    stages.get(key)
    stages.verify_all()
    assert provider.calls >= 3


def test_check_database_validates_stage_metadata_shape_without_authenticating(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-malformed-metadata.sqlite3"
    keys = _TestKeyProvider()
    _, stages, key, owner, generation = _setup(database, keys)
    _complete(stages, key, owner, generation)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_stage_executions SET result_integrity_metadata = ? "
            "WHERE idempotency_key = ?",
            ('{"unexpected":true}', key.idempotency_key),
        )
    with pytest.raises(
        PersistentReplayReadinessError,
        match="replay stage execution failed application integrity",
    ):
        check_database(database)


def test_stage_hmac_key_rotation_verifies_retained_key_and_signs_with_active_key(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-rotation.sqlite3"
    keys = _TestKeyProvider()
    _, stages, first_key, owner, generation = _setup(database, keys)
    _complete(stages, first_key, owner, generation)

    keys.active = "stage-v2"
    rotated_store = SQLiteReplayStageStore(
        database,
        integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(keys),
    )
    first_replay = rotated_store.get(first_key)
    assert first_replay is not None

    second_key = ReplayStageKey.create(
        first_key.cycle_id, first_key.cycle_fingerprint,
        "learning.optimize", {"input": "rotation"},
    )
    rotated_store.begin(second_key, owner, generation, now=NOW + timedelta(seconds=2))
    rotated_store.complete(
        second_key, owner, generation, {"score": 0.95},
        now=NOW + timedelta(seconds=3),
    )
    with sqlite3.connect(database) as connection:
        key_ids = {
            json.loads(row[0])["key_id"]
            for row in connection.execute(
                "SELECT result_integrity_metadata FROM sh3_replay_stage_executions"
            )
        }
    assert key_ids == {"stage-v1", "stage-v2"}


def test_v2_to_v3_migration_preserves_completed_stage_and_user_version(
    tmp_path: Path,
) -> None:
    database = tmp_path / "v2-stage.sqlite3"
    backup = tmp_path / "v2-stage-backup.sqlite3"
    result_json = '{"score":0.8,"status":"completed"}'
    result_integrity = (
        "sha256:" + hashlib.sha256(result_json.encode("utf-8")).hexdigest()
    )
    key = ReplayStageKey.create(
        "v2-cycle", "sha256:v2-cycle", "learning.record", {"input": 1}
    )
    connection = sqlite3.connect(database, isolation_level=None)
    try:
        connection.execute("BEGIN IMMEDIATE")
        apply_schema_v1(connection)
        apply_schema_v2(connection)
        connection.execute("PRAGMA user_version = 731")
        connection.execute(
            "INSERT INTO sh3_replay_claims "
            "(cycle_id, fingerprint, state, generation, attempts, owner_token, "
            "lease_expires_at, evidence_id, updated_at) "
            "VALUES (?, ?, 'released', 1, 1, NULL, NULL, NULL, ?)",
            (key.cycle_id, key.cycle_fingerprint, 100.0),
        )
        connection.execute(
            "INSERT INTO sh3_replay_stage_executions "
            "(idempotency_key, cycle_id, cycle_fingerprint, stage_name, "
            "input_fingerprint, state, generation, attempts, owner_token, "
            "result_json, result_integrity, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'completed', 1, 2, NULL, ?, ?, 101.0)",
            (
                key.idempotency_key, key.cycle_id, key.cycle_fingerprint,
                key.stage_name, key.input_fingerprint, result_json, result_integrity,
            ),
        )
        connection.execute("COMMIT")
    finally:
        connection.close()

    report = migrate_persistent_replay_database(
        database, backup, confirm_migration=True
    )
    assert report.source_schema_version == 2
    assert report.target_schema_version == 4
    assert report.applied_migrations == (
        "0003_stage_hmac_metadata", "0004_operation_plan_hmac_metadata"
    )
    with sqlite3.connect(database) as migrated:
        migrated_row = migrated.execute(
            "SELECT idempotency_key, cycle_id, cycle_fingerprint, stage_name, "
            "input_fingerprint, state, generation, attempts, owner_token, "
            "result_json, result_integrity, updated_at, result_integrity_metadata "
            "FROM sh3_replay_stage_executions"
        ).fetchone()
        migrated_user_version = migrated.execute("PRAGMA user_version").fetchone()[0]
    assert migrated_row == (
        key.idempotency_key, key.cycle_id, key.cycle_fingerprint, key.stage_name,
        key.input_fingerprint, "completed", 1, 2, None, result_json,
        result_integrity, 101.0, None,
    )
    assert migrated_user_version == 731
    with sqlite3.connect(backup) as saved:
        assert saved.execute("PRAGMA user_version").fetchone()[0] == 731

    legacy_reader = SQLiteReplayStageStore(
        database,
        integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(_TestKeyProvider()),
    )
    with pytest.raises(PersistentEvidenceIntegrityError, match="metadata is required"):
        legacy_reader.get(key)


def test_runtime_injects_stage_policy_and_verifies_on_startup(tmp_path: Path) -> None:
    database = tmp_path / "runtime-stage-hmac.sqlite3"
    keys = _TestKeyProvider()
    runtime = create_persistent_replay_stores(
        database, create_if_missing=True,
        stage_integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        stage_integrity_provider=_provider(keys),
    )
    assert runtime.replay_stage_store is not None
    owner = runtime.replay_claim_store.claim(
        "runtime-stage-cycle", "sha256:runtime-stage", lease_seconds=60.0, now=NOW
    )
    assert owner.owner_token is not None
    key = ReplayStageKey.create(
        owner.cycle_id, owner.fingerprint, "stage", {"input": 3}
    )
    runtime.replay_stage_store.begin(key, owner.owner_token, owner.generation, now=NOW)
    _complete(runtime.replay_stage_store, key, owner.owner_token, owner.generation)

    reopened = create_persistent_replay_stores(
        database, stage_integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        stage_integrity_provider=_provider(keys),
    )
    assert reopened.replay_stage_store is not None
    assert reopened.replay_stage_store.verify_all() == 1


def test_stage_completion_rechecks_parent_lease_after_external_signing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "stage-hmac-expired-during-signing.sqlite3"
    keys = _TestKeyProvider()
    claims = SQLiteReplayClaimStore(database)
    stages = SQLiteReplayStageStore(
        database,
        integrity_mode=ReplayStageIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_provider(keys),
    )
    owner = claims.claim(
        "lease-during-signing-cycle",
        "sha256:lease-during-signing",
        lease_seconds=30.0,
        now=NOW,
    )
    assert owner.owner_token is not None
    key = ReplayStageKey.create(
        owner.cycle_id, owner.fingerprint, "stage", {"input": "lease"}
    )
    stages.begin(key, owner.owner_token, owner.generation, now=NOW)

    original_now = SQLiteReplayClaimStore._now_timestamp
    calls = 0

    def advancing_clock(now: datetime | None) -> float:
        nonlocal calls
        if now is not None:
            return original_now(now)
        calls += 1
        # The first value is used to capture the signed Stage timestamp.
        # The second represents time after a potentially slow external signer.
        return NOW.timestamp() + (10.0 if calls == 1 else 31.0)

    monkeypatch.setattr(
        SQLiteReplayClaimStore, "_now_timestamp", staticmethod(advancing_clock)
    )

    with pytest.raises(ReplayClaimOwnershipError, match="lease expired"):
        stages.complete(
            key,
            owner.owner_token,
            owner.generation,
            {"status": "completed"},
        )

    assert calls == 2
    current = stages.get(key)
    assert current is not None
    assert current.status is ReplayStageStatus.CLAIMED
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT result_json, result_integrity, result_integrity_metadata "
            "FROM sh3_replay_stage_executions WHERE idempotency_key = ?",
            (key.idempotency_key,),
        ).fetchone()
    assert row == (None, None, None)


def test_complete_returns_detached_canonical_result_snapshot(
    tmp_path: Path,
) -> None:
    database = tmp_path / "stage-hmac-result-snapshot.sqlite3"
    keys = _TestKeyProvider()
    _, stages, key, owner, generation = _setup(database, keys)

    nested_values: list[int] = [1]
    caller_result = {
        "nested": {"values": nested_values},
        "tuple_value": (2, 3),
    }
    completed = stages.complete(
        key,
        owner,
        generation,
        caller_result,
        now=NOW + timedelta(seconds=1),
    )

    # Mutating the caller-owned object after persistence must not mutate the
    # result returned by complete(). The return value must match persisted JSON.
    nested_values.append(99)
    expected = {
        "nested": {"values": [1]},
        "tuple_value": [2, 3],
    }
    assert completed.result == expected

    reopened = stages.get(key)
    assert reopened is not None
    assert reopened.result == expected
    assert completed.result == reopened.result
