from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from infrastructure.security import EvidenceRecord
from infrastructure.security.persistent_operation_store import (
    ReplayOperationKey,
    ReplayOperationKind,
    SQLiteReplayOperationStore,
)
from infrastructure.security.persistent_replay_ops import (
    PersistentReplayReadinessError,
    backup_database,
    check_database,
    restore_database,
)
from infrastructure.security.persistent_store import (
    PersistentEvidenceIntegrityError,
    ReplayStageKey,
    SQLiteEvidenceStore,
    SQLiteReplayClaimStore,
    SQLiteReplayStageStore,
)


def _evidence(evidence_id: str = "learning-closed-loop:ops-check") -> EvidenceRecord:
    return EvidenceRecord.create(
        evidence_id=evidence_id,
        kind="learning.closed_loop",
        source="kernel.learning_feedback_loop",
        subject_id="result:ops-check",
        version="1.1.0",
        trace_id="trace:ops-check",
        collected_at="2026-10-15T00:00:00+00:00",
        payload={"cycle_id": "learning-cycle:ops-check", "status": "completed"},
    )


def _seed_database(database: Path) -> None:
    SQLiteEvidenceStore(database).register(_evidence())
    old_time = datetime.now(UTC) - timedelta(seconds=10)
    SQLiteReplayClaimStore(database).claim(
        "learning-cycle:expired-ops-check",
        "sha256:ops-check",
        lease_seconds=1.0,
        now=old_time,
    )


def _seed_operation_database(
    database: Path,
) -> tuple[SQLiteReplayOperationStore, ReplayOperationKey, str, int, datetime, str]:
    SQLiteEvidenceStore(database)
    claims = SQLiteReplayClaimStore(database)
    stages = SQLiteReplayStageStore(database)
    operations = SQLiteReplayOperationStore(database)
    now = datetime.now(UTC)
    cycle_id = "learning-cycle:operation-metadata-readiness"
    cycle_fingerprint = "sha256:operation-metadata-readiness"
    claim = claims.claim(
        cycle_id,
        cycle_fingerprint,
        lease_seconds=600.0,
        now=now,
    )
    assert claim.owner_token is not None
    stage_key = ReplayStageKey.create(
        cycle_id,
        cycle_fingerprint,
        "optimizer.operation-metadata-readiness",
        {"test": "integrity-metadata-readiness"},
    )
    stages.begin(stage_key, claim.owner_token, claim.generation, now=now)
    operation_key = ReplayOperationKey.create(
        idempotency_key="operation:integrity-metadata-readiness",
        tenant_id="tenant:integrity-metadata-readiness",
        cycle_id=cycle_id,
        cycle_fingerprint=cycle_fingerprint,
        parent_stage_key=stage_key.idempotency_key,
        operation_kind=ReplayOperationKind.ACTION,
        operation_name="integrity-metadata-readiness",
        ordinal=0,
        input_payload={"value": "test"},
    )
    return (
        operations,
        operation_key,
        claim.owner_token,
        claim.generation,
        now,
        stage_key.idempotency_key,
    )


def test_check_reports_counts_and_expired_claims(tmp_path: Path) -> None:
    database = tmp_path / "evidence.sqlite3"
    _seed_database(database)

    report = check_database(database)

    assert report.database_path == database.resolve()
    assert report.evidence_count == 1
    assert report.replay_claim_count == 1
    assert report.expired_claim_count == 1
    assert report.sqlite_version
    assert report.journal_mode in {
        "wal",
        "delete",
        "truncate",
        "persist",
        "memory",
        "off",
    }


def test_check_fails_closed_on_application_evidence_tampering(tmp_path: Path) -> None:
    database = tmp_path / "evidence.sqlite3"
    _seed_database(database)
    evidence = _evidence()

    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT record_json FROM sh3_evidence_records WHERE evidence_id = ?",
            (evidence.evidence_id,),
        ).fetchone()
        assert row is not None
        payload = json.loads(row[0])
        payload["payload"]["status"] = "tampered"
        connection.execute(
            "UPDATE sh3_evidence_records SET record_json = ? WHERE evidence_id = ?",
            (
                json.dumps(payload, sort_keys=True, separators=(",", ":")),
                evidence.evidence_id,
            ),
        )

    with pytest.raises(PersistentReplayReadinessError, match="application integrity"):
        check_database(database)


def test_check_fails_closed_on_independent_evidence_row_integrity_metadata_tampering(
    tmp_path: Path,
) -> None:
    database = tmp_path / "evidence.sqlite3"
    _seed_database(database)
    evidence = _evidence()
    store = SQLiteEvidenceStore(database)

    with sqlite3.connect(database) as connection:
        original_row = connection.execute(
            "SELECT record_json, integrity FROM sh3_evidence_records "
            "WHERE evidence_id = ?",
            (evidence.evidence_id,),
        ).fetchone()
        assert original_row is not None
        original_record_json, original_integrity = original_row
        tampered_integrity = "sha256:" + "0" * 64
        assert tampered_integrity != original_integrity
        connection.execute(
            "UPDATE sh3_evidence_records SET integrity = ? "
            "WHERE evidence_id = ?",
            (tampered_integrity, evidence.evidence_id),
        )

    with pytest.raises(PersistentEvidenceIntegrityError, match="row integrity"):
        store.get(evidence.evidence_id)

    with pytest.raises(PersistentReplayReadinessError, match="application integrity"):
        check_database(database)

    with sqlite3.connect(database) as connection:
        stored_row = connection.execute(
            "SELECT record_json, integrity FROM sh3_evidence_records "
            "WHERE evidence_id = ?",
            (evidence.evidence_id,),
        ).fetchone()
        assert stored_row is not None
        stored_record_json, stored_integrity = stored_row

    assert stored_record_json == original_record_json
    assert stored_integrity == tampered_integrity


def test_backup_and_restore_create_verified_non_overwriting_copies(
    tmp_path: Path,
) -> None:
    database = tmp_path / "evidence.sqlite3"
    backup = tmp_path / "backups" / "evidence-backup.sqlite3"
    restored = tmp_path / "recovered" / "evidence-restored.sqlite3"
    _seed_database(database)

    backup_report = backup_database(database, backup)
    restore_report = restore_database(backup, restored)

    assert backup_report.evidence_count == 1
    assert backup_report.replay_claim_count == 1
    assert restore_report.evidence_count == 1
    assert restore_report.replay_claim_count == 1
    assert check_database(restored).expired_claim_count == 1
    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        restore_database(backup, restored)


def test_backup_refuses_to_overwrite_existing_destination(tmp_path: Path) -> None:
    database = tmp_path / "evidence.sqlite3"
    destination = tmp_path / "existing-backup.sqlite3"
    _seed_database(database)
    destination.write_bytes(b"do-not-overwrite")

    with pytest.raises(FileExistsError, match="refusing to overwrite"):
        backup_database(database, destination)

    assert destination.read_bytes() == b"do-not-overwrite"


def test_check_rejects_inconsistent_claim_ownership_state(tmp_path: Path) -> None:
    database = tmp_path / "evidence.sqlite3"
    SQLiteEvidenceStore(database)
    SQLiteReplayClaimStore(database).claim(
        "learning-cycle:invalid-claim",
        "sha256:invalid-claim",
        lease_seconds=60.0,
    )
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_claims SET owner_token = NULL "
            "WHERE cycle_id = ?",
            ("learning-cycle:invalid-claim",),
        )

    with pytest.raises(PersistentReplayReadinessError, match="no owner token"):
        check_database(database)
def test_check_rejects_integrity_metadata_on_claimed_operation(
    tmp_path: Path,
) -> None:
    database = tmp_path / "claimed-operation-metadata.sqlite3"
    operations, key, owner_token, generation, now, _ = _seed_operation_database(
        database
    )
    operations.begin(key, owner_token, generation, now=now)

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operations SET result_integrity_metadata = ? "
            "WHERE tenant_scope = ? AND idempotency_key = ?",
            ("{}", key.tenant_scope, key.idempotency_key),
        )

    with pytest.raises(PersistentReplayReadinessError, match="replay operation"):
        check_database(database)


def test_check_rejects_malformed_completed_operation_integrity_metadata(
    tmp_path: Path,
) -> None:
    database = tmp_path / "completed-operation-metadata.sqlite3"
    operations, key, owner_token, generation, now, _ = _seed_operation_database(
        database
    )
    operations.begin(key, owner_token, generation, now=now)
    operations.complete(
        key,
        owner_token,
        generation,
        {"completed": True},
        now=now,
    )

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operations SET result_integrity_metadata = ? "
            "WHERE tenant_scope = ? AND idempotency_key = ?",
            ("{}", key.tenant_scope, key.idempotency_key),
        )

    with pytest.raises(PersistentReplayReadinessError, match="replay operation"):
        check_database(database)


def test_check_rejects_malformed_action_plan_integrity_metadata(
    tmp_path: Path,
) -> None:
    database = tmp_path / "action-plan-metadata.sqlite3"
    operations, _, owner_token, generation, now, parent_stage_key = (
        _seed_operation_database(database)
    )
    cycle_id = "learning-cycle:operation-metadata-readiness"
    cycle_fingerprint = "sha256:operation-metadata-readiness"
    tenant_id = "tenant:integrity-metadata-readiness"
    actions = ("integrity-metadata-readiness",)
    contracts = (
        {
            "name": "integrity-metadata-readiness",
            "contract_id": "contract:integrity-metadata-readiness",
            "implementation_version": "1.0.0",
            "rollback_version": "1.0.0",
            "replay_policy": "reuse_result",
        },
    )
    operations.get_or_create_action_plan(
        tenant_id=tenant_id,
        cycle_id=cycle_id,
        cycle_fingerprint=cycle_fingerprint,
        parent_stage_key=parent_stage_key,
        owner_token=owner_token,
        generation=generation,
        actions=actions,
        action_contracts=contracts,
        now=now,
    )

    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE sh3_replay_operation_plans SET actions_integrity_metadata = ? "
            "WHERE tenant_scope = ? AND parent_stage_key = ?",
            ("{}", tenant_id, parent_stage_key),
        )

    with pytest.raises(PersistentReplayReadinessError, match="replay operation plan"):
        check_database(database)
