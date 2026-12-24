from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


@dataclass(slots=True, frozen=True, kw_only=True)
class TopOfBook:
    ask: Decimal | None
    bid: Decimal | None


class LiveMessageEditStatus(StrEnum):
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    MISSING = "missing"
    RETRY = "retry"
    FAILED = "failed"


@dataclass(slots=True, frozen=True)
class LiveMessageEditResult:
    status: LiveMessageEditStatus
    retry_after_seconds: float | None = None

