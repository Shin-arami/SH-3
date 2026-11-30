from __future__ import annotations

import hashlib
import hmac
from collections.abc import Mapping

import pytest

from infrastructure.security.external_hmac_key_provider import (
    ExternalHMACKeyProvider,
    HMACKeyServiceAuthorizationError,
    HMACKeyServiceUnavailableError,
)
from infrastructure.security.integrity import (
    HMACSHA256IntegrityProvider,
    IntegrityContext,
    IntegrityProviderError,
)


class _FakeExternalService:
    """Test-only external service; this is not a production key provider."""

    def __init__(self) -> None:
        self.keys: dict[str, bytes] = {"key-v1": b"a" * 32, "key-v2": b"b" * 32}
        self.active_id = "key-v1"
        self.calls: list[tuple[str, str, float]] = []
        self.fail_with: Exception | None = None
        self.invalid_verify_result: object | None = None
        self.invalid_sign_result: object | None = None

    def _record(self, operation: str, purpose: str, timeout_seconds: float) -> None:
        self.calls.append((operation, purpose, timeout_seconds))
        if self.fail_with is not None:
            raise self.fail_with

    def active_key_id(self, *, purpose: str, timeout_seconds: float) -> str:
        self._record("active_key_id", purpose, timeout_seconds)
        return self.active_id

    def sign_active(
        self,
        *,
        purpose: str,
        message: bytes,
        timeout_seconds: float,
    ) -> tuple[str, bytes]:
        self._record("sign_active", purpose, timeout_seconds)
        if self.invalid_sign_result is not None:
            return self.invalid_sign_result  # type: ignore[return-value]
        key_id = self.active_id
        tag = hmac.new(self.keys[key_id], message, hashlib.sha256).digest()
        return key_id, tag

    def verify(
        self,
        *,
        key_id: str,
        purpose: str,
        message: bytes,
        tag: bytes,
        timeout_seconds: float,
    ) -> bool:
        self._record("verify", purpose, timeout_seconds)
        if self.invalid_verify_result is not None:
            return self.invalid_verify_result  # type: ignore[return-value]
        key = self.keys.get(key_id)
        if key is None:
            return False
        expected = hmac.new(key, message, hashlib.sha256).digest()
        return hmac.compare_digest(expected, tag)


def _provider(
    service: _FakeExternalService,
    *,
    timeout: float = 0.75,
) -> ExternalHMACKeyProvider:
    return ExternalHMACKeyProvider(
        service,
        allowed_purposes={"persistent-replay"},
        request_timeout_seconds=timeout,
    )


def test_external_provider_adapts_service_and_forwards_per_request_timeout() -> None:
    service = _FakeExternalService()
    key_provider = _provider(service, timeout=0.75)
    integrity = HMACSHA256IntegrityProvider(key_provider)
    context = IntegrityContext(
        purpose="persistent-replay",
        record_kind="evidence",
        record_id="evidence-001",
        tenant_id="tenant-a",
        cycle_id="cycle-001",
    )

    metadata = integrity.authenticate(context, {"value": 42})

    assert metadata.key_id == "key-v1"
    assert integrity.verify(context, {"value": 42}, metadata)
    assert [call[0] for call in service.calls] == [
        "active_key_id",
        "sign_active",
        "verify",
    ]
    assert all(call[1] == "persistent-replay" for call in service.calls)
    assert all(call[2] == 0.75 for call in service.calls)


def test_external_provider_rejects_disallowed_purpose_before_remote_call() -> None:
    service = _FakeExternalService()
    key_provider = _provider(service)

    with pytest.raises(HMACKeyServiceAuthorizationError):
        key_provider.active_key_id(purpose="arbitrary-signing")

    assert service.calls == []


def test_external_provider_rejects_wildcard_purpose_policy() -> None:
    service = _FakeExternalService()

    with pytest.raises(ValueError, match="wildcard"):
        ExternalHMACKeyProvider(service, allowed_purposes={"*"})


def test_external_provider_requires_non_empty_exact_purpose_allowlist() -> None:
    service = _FakeExternalService()

    with pytest.raises(ValueError, match="must not be empty"):
        ExternalHMACKeyProvider(service, allowed_purposes=set())
    with pytest.raises(TypeError, match="collection"):
        ExternalHMACKeyProvider(service, allowed_purposes="persistent-replay")


@pytest.mark.parametrize("timeout", [0, -1, float("nan"), float("inf"), True])
def test_external_provider_rejects_invalid_timeout(timeout: object) -> None:
    service = _FakeExternalService()

    with pytest.raises((TypeError, ValueError)):
        ExternalHMACKeyProvider(
            service,
            allowed_purposes={"persistent-replay"},
            request_timeout_seconds=timeout,  # type: ignore[arg-type]
        )


def test_external_provider_rejects_malformed_active_key_id() -> None:
    service = _FakeExternalService()
    service.active_id = " key-v1 "

    with pytest.raises(ValueError, match="active key ID"):
        _provider(service).active_key_id(purpose="persistent-replay")


def test_external_provider_rejects_malformed_signing_result() -> None:
    service = _FakeExternalService()
    service.invalid_sign_result = ("key-v1", b"short")

    with pytest.raises(IntegrityProviderError, match="invalid SHA-256 tag"):
        _provider(service).sign_active(
            purpose="persistent-replay",
            message=b"envelope",
        )


def test_external_provider_rejects_malformed_verification_result() -> None:
    service = _FakeExternalService()
    service.invalid_verify_result = 1

    with pytest.raises(IntegrityProviderError, match="non-boolean"):
        _provider(service).verify(
            key_id="key-v1",
            purpose="persistent-replay",
            message=b"envelope",
            tag=b"x" * 32,
        )


def test_external_provider_propagates_service_failure_without_retry_or_fallback() -> None:
    service = _FakeExternalService()
    service.fail_with = HMACKeyServiceUnavailableError("service unavailable")
    key_provider = _provider(service)

    with pytest.raises(HMACKeyServiceUnavailableError):
        key_provider.active_key_id(purpose="persistent-replay")

    assert len(service.calls) == 1


def test_external_provider_returns_false_for_unknown_key_id() -> None:
    service = _FakeExternalService()

    assert not _provider(service).verify(
        key_id="unknown-key",
        purpose="persistent-replay",
        message=b"envelope",
        tag=b"x" * 32,
    )


def test_external_provider_uses_active_key_for_new_signatures_and_retains_old_verify() -> None:
    service = _FakeExternalService()
    key_provider = _provider(service)
    integrity = HMACSHA256IntegrityProvider(key_provider)
    context = IntegrityContext(
        purpose="persistent-replay",
        record_kind="stage",
        record_id="stage-001",
    )
    original = integrity.authenticate(context, {"result": "completed"})

    service.active_id = "key-v2"
    rotated = integrity.authenticate(context, {"result": "completed"})

    assert original.key_id == "key-v1"
    assert rotated.key_id == "key-v2"
    assert integrity.verify(context, {"result": "completed"}, original)
    assert integrity.verify(context, {"result": "completed"}, rotated)


def test_external_provider_rejects_non_bytes_messages_and_malformed_tags() -> None:
    service = _FakeExternalService()
    key_provider = _provider(service)

    with pytest.raises(TypeError, match="message must be bytes"):
        key_provider.sign_active(
            purpose="persistent-replay",
            message="not bytes",  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="32 bytes"):
        key_provider.verify(
            key_id="key-v1",
            purpose="persistent-replay",
            message=b"envelope",
            tag=b"short",
        )
    assert service.calls == []


def test_external_provider_defensively_copies_purpose_allowlist() -> None:
    service = _FakeExternalService()
    allowed = {"persistent-replay"}
    key_provider = ExternalHMACKeyProvider(service, allowed_purposes=allowed)
    allowed.add("arbitrary-signing")

    assert key_provider.allowed_purposes == frozenset({"persistent-replay"})
    with pytest.raises(HMACKeyServiceAuthorizationError):
        key_provider.active_key_id(purpose="arbitrary-signing")


def test_external_provider_passes_original_message_bytes_unchanged() -> None:
    service = _FakeExternalService()
    key_provider = _provider(service)
    payload: Mapping[str, object] = {"value": "exact bytes"}
    integrity = HMACSHA256IntegrityProvider(key_provider)
    context = IntegrityContext(
        purpose="persistent-replay",
        record_kind="operation",
        record_id="operation-001",
    )

    metadata = integrity.authenticate(context, payload)

    assert integrity.verify(context, payload, metadata)
