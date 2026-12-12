from __future__ import annotations

from enum import StrEnum, unique

__all__ = ["ReplayOperationIntegrityMode"]


@unique
class ReplayOperationIntegrityMode(StrEnum):
    """Externally selected policy for persisted Operation result authentication."""

    LEGACY_ONLY = "legacy_only"
    HMAC_REQUIRED = "hmac_required"
