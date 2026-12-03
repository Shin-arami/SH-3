from __future__ import annotations

import hashlib
import hmac
import json
import sqlite3
from collections.abc import Mapping
from pathlib import Path

import pytest

from infrastructure.security import (
    EvidenceIntegrityMode,
    EvidenceRecord,
    HMACSHA256IntegrityProvider,
    IntegrityContext,
    IntegrityMetadata,
)
from infrastructure.security.persistent_replay_runtime import create_persistent_replay_stores
from infrastructure.security.persistent_store import (
    PersistentEvidenceIntegrityError,
    SQLiteEvidenceStore,
)


class _TestKeyProvider:
    def __init__(self) -> None:
        self.keys = {"test-v1": b"k" * 32, "test-v2": b"v" * 32}
        self.active = "test-v1"
        self.calls: list[str] = []

    def active_key_id(self, *, purpose: str) -> str:
        self.calls.append("active")
        assert purpose == "persistent-replay"
        return self.active

    def sign_active(self, *, purpose: str, message: bytes) -> tuple[str, bytes]:
        self.calls.append("sign")
        return self.active, hmac.new(self.keys[self.active], message, hashlib.sha256).digest()

    def verify(self, *, key_id: str, purpose: str, message: bytes, tag: bytes) -> bool:
        self.calls.append("verify")
        key = self.keys.get(key_id)
        if key is None:
            return False
        return hmac.compare_digest(hmac.new(key, message, hashlib.sha256).digest(), tag)


def _record(identifier: str = "evidence:hmac") -> EvidenceRecord:
    return EvidenceRecord.create(
        evidence_id=identifier,
        kind="learning.closed_loop",
        source="tests.persistence",
        subject_id="result:hmac",
        version="1.1.0",
        collected_at="2026-12-01T00:00:00+00:00",
        trace_id="trace:hmac",
        payload={"cycle_id": "cycle:hmac", "status": "completed", "n": 1},
    )


def _integrity(provider: _TestKeyProvider) -> HMACSHA256IntegrityProvider:
    return HMACSHA256IntegrityProvider(provider)


def test_hmac_required_persists_and_verifies_after_reopen(tmp_path: Path) -> None:
    database = tmp_path / "evidence-hmac.sqlite3"
    provider = _TestKeyProvider()
    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(provider),
    )
    record = _record()
    assert store.register(record).to_dict() == record.to_dict()
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT integrity, integrity_metadata FROM sh3_evidence_records WHERE evidence_id = ?",
            (record.evidence_id,),
        ).fetchone()
    assert row is not None
    assert row[0] == record.integrity
    metadata = json.loads(row[1])
    assert metadata["algorithm"] == "hmac-sha256"
    assert metadata["key_id"] == "test-v1"

    reopened = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(provider),
    )
    restored = reopened.get(record.evidence_id)
    assert restored is not None and restored.to_dict() == record.to_dict()
    assert reopened.verify_all() == 1


def test_hmac_signs_the_serialized_snapshot_when_caller_payload_mutates(
    tmp_path: Path,
) -> None:
    database = tmp_path / "evidence-snapshot-hmac.sqlite3"
    delegate = _integrity(_TestKeyProvider())
    record = EvidenceRecord.create(
        evidence_id="evidence:snapshot",
        kind="learning.closed_loop",
        source="tests.persistence",
        subject_id="result:snapshot",
        version="1.1.0",
        collected_at="2026-12-01T00:00:00+00:00",
        payload={"nested": {"status": "original"}},
    )

    class MutatingProvider:
        def authenticate(
            self, context: IntegrityContext, payload: Mapping[str, object]
        ) -> IntegrityMetadata:
            # Simulate caller-side mutation after the store serialized the row,
            # but before the injected signer consumes the supplied payload.
            record.payload["nested"]["status"] = "mutated-after-snapshot"
            return delegate.authenticate(context, payload)

        def verify(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            return delegate.verify(context, payload, metadata)

    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=MutatingProvider(),
    )
    registered = store.register(record)

    assert record.payload["nested"]["status"] == "mutated-after-snapshot"
    assert registered.payload["nested"]["status"] == "original"
    restored = store.get(record.evidence_id)
    assert restored is not None
    assert restored.payload["nested"]["status"] == "original"


def test_persistent_runtime_injects_provider_and_verifies_evidence_on_startup(
    tmp_path: Path,
) -> None:
    database = tmp_path / "evidence-runtime-hmac.sqlite3"
    provider = _integrity(_TestKeyProvider())
    stores = create_persistent_replay_stores(
        database,
        create_if_missing=True,
        evidence_integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider,
    )
    record = _record()
    stores.evidence_store.register(record)

    reopened = create_persistent_replay_stores(
        database,
        evidence_integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider,
    )
    assert reopened.evidence_store.get(record.evidence_id) is not None
    with pytest.raises(ValueError, match="requires an IntegrityProvider"):
        create_persistent_replay_stores(
            database,
            evidence_integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        )


def test_persistent_runtime_fails_startup_when_evidence_hmac_is_tampered(
    tmp_path: Path,
) -> None:
    database = tmp_path / "evidence-runtime-tamper.sqlite3"
    provider = _integrity(_TestKeyProvider())
    stores = create_persistent_replay_stores(
        database,
        create_if_missing=True,
        evidence_integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider,
    )
    record = _record()
    stores.evidence_store.register(record)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_evidence_records SET integrity_metadata = NULL WHERE evidence_id = ?",
            (record.evidence_id,),
        )

    with pytest.raises(PersistentEvidenceIntegrityError, match="metadata is required"):
        create_persistent_replay_stores(
            database,
            evidence_integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
            integrity_provider=provider,
        )


def test_hmac_required_rejects_missing_provider_and_legacy_rows(tmp_path: Path) -> None:
    database = tmp_path / "legacy-evidence.sqlite3"
    legacy = SQLiteEvidenceStore(database)
    record = _record()
    legacy.register(record)

    with pytest.raises(ValueError, match="requires an IntegrityProvider"):
        SQLiteEvidenceStore(
            database, integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED
        )
    with pytest.raises(ValueError, match="LEGACY_ONLY"):
        SQLiteEvidenceStore(
            database,
            integrity_mode=EvidenceIntegrityMode.LEGACY_ONLY,
            integrity_provider=_integrity(_TestKeyProvider()),
        )
    protected = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(_TestKeyProvider()),
    )
    with pytest.raises(PersistentEvidenceIntegrityError, match="metadata is required"):
        protected.get(record.evidence_id)


def test_hmac_detects_database_writer_recomputing_legacy_digest(tmp_path: Path) -> None:
    database = tmp_path / "evidence-tamper.sqlite3"
    provider = _TestKeyProvider()
    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(provider),
    )
    original = _record()
    store.register(original)
    tampered = EvidenceRecord.create(
        evidence_id=original.evidence_id,
        kind=original.kind,
        source=original.source,
        subject_id=original.subject_id,
        version=original.version,
        collected_at=original.collected_at,
        trace_id=original.trace_id,
        payload={"cycle_id": "cycle:hmac", "status": "rewritten", "n": 2},
    )
    encoded = json.dumps(tampered.to_dict(), sort_keys=True, separators=(",", ":"))
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_evidence_records SET record_json = ?, integrity = ? WHERE evidence_id = ?",
            (encoded, tampered.integrity, original.evidence_id),
        )
    with pytest.raises(PersistentEvidenceIntegrityError, match="HMAC verification failed"):
        store.get(original.evidence_id)


def test_hmac_rejects_sqlite_row_key_substitution(tmp_path: Path) -> None:
    database = tmp_path / "evidence-row-key-tamper.sqlite3"
    provider = _TestKeyProvider()
    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(provider),
    )
    record = _record()
    store.register(record)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_evidence_records SET evidence_id = ? WHERE evidence_id = ?",
            ("evidence:substituted", record.evidence_id),
        )
    with pytest.raises(PersistentEvidenceIntegrityError, match="row key"):
        store.get("evidence:substituted")


@pytest.mark.parametrize(
    ("field", "replacement"),
    (("key_id", "attacker-key"), ("tag", "00" * 32)),
)
def test_hmac_rejects_tampered_key_id_or_tag_metadata(
    tmp_path: Path, field: str, replacement: str
) -> None:
    database = tmp_path / "evidence-metadata-tamper.sqlite3"
    provider = _TestKeyProvider()
    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(provider),
    )
    record = _record()
    store.register(record)
    with sqlite3.connect(database) as connection:
        raw_metadata = connection.execute(
            "SELECT integrity_metadata FROM sh3_evidence_records WHERE evidence_id = ?",
            (record.evidence_id,),
        ).fetchone()[0]
        metadata = json.loads(raw_metadata)
        metadata[field] = replacement
        connection.execute(
            "UPDATE sh3_evidence_records SET integrity_metadata = ? WHERE evidence_id = ?",
            (json.dumps(metadata, sort_keys=True, separators=(",", ":")), record.evidence_id),
        )
    with pytest.raises(PersistentEvidenceIntegrityError, match="HMAC verification failed"):
        store.get(record.evidence_id)


def test_hmac_provider_failure_does_not_persist_a_partial_evidence_row(tmp_path: Path) -> None:
    database = tmp_path / "evidence-provider-failure.sqlite3"

    class UnavailableKeyProvider:
        def active_key_id(self, *, purpose: str) -> str:
            raise OSError("external HMAC service unavailable")

        def sign_active(self, *, purpose: str, message: bytes) -> tuple[str, bytes]:
            raise AssertionError("sign_active must not run after active key lookup fails")

        def verify(self, *, key_id: str, purpose: str, message: bytes, tag: bytes) -> bool:
            raise AssertionError("verify must not run for an unsigned row")

    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=HMACSHA256IntegrityProvider(UnavailableKeyProvider()),
    )
    record = _record()
    with pytest.raises(PersistentEvidenceIntegrityError, match="HMAC authentication failed"):
        store.register(record)
    assert store.count() == 0


def test_hmac_key_rotation_signs_with_active_key_and_verifies_retained_key(tmp_path: Path) -> None:
    database = tmp_path / "evidence-key-rotation.sqlite3"
    keys = _TestKeyProvider()
    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(keys),
    )
    first = _record("evidence:key-v1")
    second = _record("evidence:key-v2")
    store.register(first)
    keys.active = "test-v2"
    store.register(second)
    with sqlite3.connect(database) as connection:
        key_ids = tuple(
            json.loads(row[0])["key_id"]
            for row in connection.execute(
                "SELECT integrity_metadata FROM sh3_evidence_records ORDER BY evidence_id"
            )
        )
    assert key_ids == ("test-v1", "test-v2")
    assert store.get(first.evidence_id) is not None
    assert store.get(second.evidence_id) is not None


def test_hmac_metadata_without_provider_is_not_downgraded_to_legacy(tmp_path: Path) -> None:
    database = tmp_path / "evidence-metadata-no-provider.sqlite3"
    provider = _TestKeyProvider()
    protected = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(provider),
    )
    record = _record()
    protected.register(record)

    legacy_mode = SQLiteEvidenceStore(database)
    with pytest.raises(PersistentEvidenceIntegrityError, match="no verifier is configured"):
        legacy_mode.get(record.evidence_id)


def test_hmac_required_rejects_metadata_deletion_downgrade(tmp_path: Path) -> None:
    database = tmp_path / "evidence-metadata-deleted.sqlite3"
    provider = _TestKeyProvider()
    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=_integrity(provider),
    )
    record = _record()
    store.register(record)
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_evidence_records SET integrity_metadata = NULL WHERE evidence_id = ?",
            (record.evidence_id,),
        )
    with pytest.raises(PersistentEvidenceIntegrityError, match="metadata is required"):
        store.get(record.evidence_id)


def test_provider_calls_are_outside_sqlite_write_transactions(tmp_path: Path) -> None:
    database = tmp_path / "evidence-no-lock-provider.sqlite3"

    class LockCheckingProvider:
        def __init__(self) -> None:
            self.delegate = _integrity(_TestKeyProvider())
            self.calls = 0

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
            return self.delegate.authenticate(context, payload)

        def verify(
            self,
            context: IntegrityContext,
            payload: Mapping[str, object],
            metadata: IntegrityMetadata,
        ) -> bool:
            self._check_unlocked()
            return self.delegate.verify(context, payload, metadata)

    provider = LockCheckingProvider()
    store = SQLiteEvidenceStore(
        database,
        integrity_mode=EvidenceIntegrityMode.HMAC_REQUIRED,
        integrity_provider=provider
    )
    record = _record()
    store.register(record)
    store.get(record.evidence_id)
    store.register(record)  # duplicate verification uses no write transaction
    assert provider.calls >= 3
