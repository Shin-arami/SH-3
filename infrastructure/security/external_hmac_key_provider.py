from __future__ import annotations

import math
import unicodedata
from collections.abc import Collection
from typing import Protocol, runtime_checkable

from infrastructure.security.integrity import IntegrityProviderError

__all__ = [
    "ExternalHMACKeyProvider",
    "ExternalHMACKeyService",
    "HMACKeyServiceAuthorizationError",
    "HMACKeyServiceError",
    "HMACKeyServiceTimeoutError",
    "HMACKeyServiceUnavailableError",
]

_TAG_BYTES = 32
_DEFAULT_REQUEST_TIMEOUT_SECONDS = 2.0


class HMACKeyServiceError(RuntimeError):
    """Base error for an external HMAC service request that cannot complete."""


class HMACKeyServiceAuthorizationError(HMACKeyServiceError):
    """The external service rejected the workload or purpose authorization."""


class HMACKeyServiceTimeoutError(HMACKeyServiceError):
    """The external service did not complete a request before its deadline."""


class HMACKeyServiceUnavailableError(HMACKeyServiceError):
    """The external HMAC service is unavailable or cannot be reached."""


@runtime_checkable
class ExternalHMACKeyService(Protocol):
    """SDK-neutral client contract implemented by a deployment-specific backend.

    Implementations must use the SH-3 process workload identity, enforce purpose
    authorization server-side, keep HMAC key material outside the process, and
    honor the supplied per-request timeout. Implementations must be thread-safe.
    A failed request must raise a ``HMACKeyServiceError`` subclass; they must not
    substitute a local key, return a fabricated tag, or retry transparently.

    For verification, an unknown, revoked, or non-retained key ID and a tag
    mismatch must return ``False``. Authorization, timeout, and availability
    failures must raise the corresponding service error.
    """

    def active_key_id(self, *, purpose: str, timeout_seconds: float) -> str:
        """Return the immutable ID of the active key for this purpose."""
        ...

    def sign_active(
        self,
        *,
        purpose: str,
        message: bytes,
        timeout_seconds: float,
    ) -> tuple[str, bytes]:
        """Sign with the active key without returning key material."""
        ...

    def verify(
        self,
        *,
        key_id: str,
        purpose: str,
        message: bytes,
        tag: bytes,
        timeout_seconds: float,
    ) -> bool:
        """Verify with the identified retained key using constant-time comparison."""
        ...


def _validate_identifier(name: str, value: object) -> str:
    if not isinstance(value, str) or value.__class__ is not str or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if value != value.strip() or any(
        unicodedata.category(character) == "Cc" for character in value
    ):
        raise ValueError(f"{name} must not contain surrounding whitespace or control characters")
    value.encode("utf-8", errors="strict")
    return value


def _validate_timeout(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError("request_timeout_seconds must be a real number")
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("request_timeout_seconds must be finite and greater than zero")
    return timeout


class ExternalHMACKeyProvider:
    """Policy-bounded adapter from an external HMAC service to ``HMACKeyProvider``.

    This adapter does not implement a cloud SDK, authenticate a workload, store a
    key, or perform HMAC locally. It validates the configured purpose allowlist
    and provider responses, and forwards a finite timeout to each backend call.
    The deployment-specific service client remains responsible for remote
    workload authentication, server-side authorization, key custody, rotation,
    and actual request-deadline enforcement.
    """

    __slots__ = ("_allowed_purposes", "_request_timeout_seconds", "_service")

    def __init__(
        self,
        service: ExternalHMACKeyService,
        *,
        allowed_purposes: Collection[str],
        request_timeout_seconds: float = _DEFAULT_REQUEST_TIMEOUT_SECONDS,
    ) -> None:
        if service is None or not isinstance(service, ExternalHMACKeyService):
            raise TypeError("service must implement ExternalHMACKeyService")
        if isinstance(allowed_purposes, (str, bytes)) or not isinstance(
            allowed_purposes, Collection
        ):
            raise TypeError("allowed_purposes must be a collection of exact purpose strings")
        purposes = frozenset(
            _validate_identifier("allowed purpose", purpose)
            for purpose in allowed_purposes
        )
        if not purposes:
            raise ValueError("allowed_purposes must not be empty")
        if "*" in purposes:
            raise ValueError("wildcard purpose authorization is not permitted")
        self._service = service
        self._allowed_purposes = purposes
        self._request_timeout_seconds = _validate_timeout(request_timeout_seconds)

    @property
    def allowed_purposes(self) -> frozenset[str]:
        """Return the immutable set of purposes permitted by local policy."""
        return self._allowed_purposes

    @property
    def request_timeout_seconds(self) -> float:
        """Return the per-request timeout forwarded to the backend."""
        return self._request_timeout_seconds

    def _authorize_purpose(self, purpose: str) -> str:
        validated = _validate_identifier("purpose", purpose)
        if validated not in self._allowed_purposes:
            raise HMACKeyServiceAuthorizationError(
                f"HMAC purpose is not allowed by local policy: {validated}"
            )
        return validated

    @staticmethod
    def _validate_message(message: bytes) -> bytes:
        if message.__class__ is not bytes:
            raise TypeError("message must be bytes")
        return message

    def active_key_id(self, *, purpose: str) -> str:
        authorized_purpose = self._authorize_purpose(purpose)
        key_id = self._service.active_key_id(
            purpose=authorized_purpose,
            timeout_seconds=self._request_timeout_seconds,
        )
        return _validate_identifier("active key ID", key_id)

    def sign_active(self, *, purpose: str, message: bytes) -> tuple[str, bytes]:
        authorized_purpose = self._authorize_purpose(purpose)
        signed = self._service.sign_active(
            purpose=authorized_purpose,
            message=self._validate_message(message),
            timeout_seconds=self._request_timeout_seconds,
        )
        if signed.__class__ is not tuple or len(signed) != 2:
            raise IntegrityProviderError(
                "external HMAC service returned an invalid signing result"
            )
        key_id, tag = signed
        validated_key_id = _validate_identifier("signing key ID", key_id)
        if tag.__class__ is not bytes or len(tag) != _TAG_BYTES:
            raise IntegrityProviderError(
                "external HMAC service returned an invalid SHA-256 tag"
            )
        return validated_key_id, tag

    def verify(
        self,
        *,
        key_id: str,
        purpose: str,
        message: bytes,
        tag: bytes,
    ) -> bool:
        validated_key_id = _validate_identifier("key ID", key_id)
        authorized_purpose = self._authorize_purpose(purpose)
        validated_message = self._validate_message(message)
        if tag.__class__ is not bytes or len(tag) != _TAG_BYTES:
            raise ValueError("tag must be exactly 32 bytes for HMAC-SHA-256")
        result = self._service.verify(
            key_id=validated_key_id,
            purpose=authorized_purpose,
            message=validated_message,
            tag=tag,
            timeout_seconds=self._request_timeout_seconds,
        )
        if result.__class__ is not bool:
            raise IntegrityProviderError(
                "external HMAC service returned a non-boolean verification result"
            )
        return result
