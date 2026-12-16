from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from domain import CurrencyCode, DomainValidationError

from .transfer_models import (
    CapitalFunds,
    CapitalTransferCommand,
    CapitalTransferKind,
    validate_capital_amount,
)


class RecordedFactKind(StrEnum):
    CASH_SETTLEMENT = "cash_settlement"
    CASH_DESK_MOVE = "cash_desk_move"
    PAYMENT_EVENT = "payment_event"


@dataclass(frozen=True, slots=True)
class RecordedFactRef:
    kind: RecordedFactKind
    id: int

    def __post_init__(self) -> None:
        if not isinstance(self.kind, RecordedFactKind) or self.id <= 0:
            raise DomainValidationError("Укажите идентификатор факта из кассового или USDT-журнала.")


@dataclass(frozen=True, slots=True)
class CapitalFactTerms:
    kind: CapitalTransferKind
    currency: CurrencyCode
    amount: Decimal
    occurred_on: date

    def __post_init__(self) -> None:
        if not isinstance(self.kind, CapitalTransferKind) or self.currency.value not in {"RUB", "USDT"}:
            raise DomainValidationError("Укажите направление факта и валюту RUB или USDT.")
        validate_capital_amount(self.amount, "Сумма факта")

    def matches(self, command: CapitalTransferCommand) -> bool:
        return (self.kind, self.currency, self.amount) == (command.kind, command.currency, command.amount)


@dataclass(frozen=True, slots=True, kw_only=True)
class ManualCapitalFact:
    reference: str
    evidence: str
    terms: CapitalFactTerms
    external_unposted_confirmed: bool

    def observation(self) -> CapitalFactObservation:
        if not self.external_unposted_confirmed or not self.evidence.strip():
            raise DomainValidationError("Подтвердите внешний факт вне журналов и укажите проверяемое основание.")
        reference = self.reference.strip().lower()
        if self.terms.currency.value == "USDT":
            if re.fullmatch(r"[0-9a-f]{64}", reference) is None:
                raise DomainValidationError("Укажите хеш подтверждённого перевода USDT.")
            source_ref = usdt_source_ref(reference)
        else:
            if not reference or ":" in reference:
                raise DomainValidationError("Укажите стабильный номер документа по внешней операции RUB.")
            source_ref = f"manual_cash:{reference}"
        return CapitalFactObservation(source_ref, self.terms, manual_evidence=self.evidence.strip())


def usdt_source_ref(tx_hash: str) -> str:
    return f"usdt_tx:{tx_hash.strip().lower()}"


@dataclass(frozen=True, slots=True)
class CapitalFactObservation:
    source_ref: str
    terms: CapitalFactTerms
    recorded: RecordedFactRef | None = None
    manual_evidence: str | None = None


@dataclass(frozen=True, slots=True)
class CapitalDirectFact:
    observation: CapitalFactObservation
    actor_id: int
    review_reason: str | None = None


class DirectCapitalState(StrEnum):
    PREVIEW = "preview"
    RESERVED = "reserved"
    REVIEW = "review"
    POSTED = "posted"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True, kw_only=True)
class DirectCapitalOperation:
    id: UUID
    actor_id: int
    command: CapitalTransferCommand
    funds: CapitalFunds
    expires_at: datetime
    state: DirectCapitalState = DirectCapitalState.PREVIEW
    fact_ref: str | None = None
    movement_id: int | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class CancelDirectWithdrawal:
    operation_id: UUID
    no_issuance_confirmed: bool
    no_payment_in_progress_confirmed: bool
    reason: str
