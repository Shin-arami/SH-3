from __future__ import annotations

from enum import StrEnum, unique

__all__ = ["ReplayStageIntegrityMode"]


@unique
class ReplayStageIntegrityMode(StrEnum):
    """Externally selected policy for persisted Stage result authentication."""

    LEGACY_ONLY = "legacy_only"
    HMAC_REQUIRED = "hmac_required"
