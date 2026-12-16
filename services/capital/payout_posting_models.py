from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from enum import StrEnum
from uuid import UUID

from db_asyncpg.utils import quantize_amount
from domain import CurrencyCode, DomainStateError, DomainValidationError

from .payout_models import PayoutMonth
from .transfer_models import validate_capital_amount


class ProfitShareSlot(StrEnum):
    ODD = "odd"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class FixedPayoutPosting:
    payout_id: int
    preview_id: UUID
    currency: CurrencyCode
    amount: Decimal
    wallet_transaction_id: int | None


@dataclass(frozen=True, slots=True)
class ProfitSharePosting:
    slot: ProfitShareSlot
    owner_id: int
    amount: Decimal
    preview_id: UUID
    wallet_transaction_id: int | None = None
    posted_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ProfitDistribution:
    month: PayoutMonth
    currency: CurrencyCode
    total: Decimal
    odd: ProfitSharePosting
    other: ProfitSharePosting


@dataclass(frozen=True, slots=True)
class OriginalPayoutWallet:
    transaction_id: int
    client_id: int
    account_id: int
    currency: CurrencyCode


@dataclass(frozen=True, slots=True, kw_only=True)
class PayoutCorrectionCommand:
    original_transaction_id: int
    amount_delta: Decimal
    reason: str

    def __post_init__(self) -> None:
        if self.original_transaction_id <= 0 or not self.reason.strip():
            raise DomainValidationError("Укажите исходное зачисление и причину корректировки.")
        validate_capital_amount(self.amount_delta.copy_abs(), "Сумма корректировки")


@dataclass(frozen=True, slots=True, kw_only=True)
class PayoutCorrectionPreview:
    id: UUID
    command: PayoutCorrectionCommand
    wallet: OriginalPayoutWallet
    chat_id: int
    precision: int
    balance_before: Decimal
    actor_id: int
    expires_at: datetime
    wallet_transaction_id: int | None = None
    posted_at: datetime | None = None

    @property
    def balance_after(self) -> Decimal:
        return wallet_balance_after(self.balance_before, self.command.amount_delta, self.precision)

    @property
    def warning(self) -> str:
        if self.balance_after < 0:
            return "После отдельной корректировки баланс станет отрицательным. Исходное зачисление сохранится."
        return "Корректировка изменит баланс отдельной проводкой. Исходное зачисление сохранится."


def wallet_balance_after(balance: Decimal, delta: Decimal, precision: int) -> Decimal:
    with localcontext(prec=40):
        if not balance.is_finite() or quantize_amount(balance, precision) != balance:
            raise DomainStateError("Остаток кошелька требует сверки с точностью счёта.")
        if quantize_amount(delta, precision) != delta:
            raise DomainValidationError(f"Сумма должна соответствовать точности счёта ({precision} знаков).")
        after = balance + delta
    if after.copy_abs() >= Decimal("1e30"):
        raise DomainStateError("Итоговый остаток кошелька превышает предел журнала.")
    return after
