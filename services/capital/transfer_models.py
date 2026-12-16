from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from enum import StrEnum
from uuid import UUID

from db_asyncpg.ports.clients import ActiveClientWallet
from db_asyncpg.ports.ledger import WalletAccountSnapshot
from db_asyncpg.utils import quantize_amount
from domain import CurrencyCode, DomainStateError, DomainValidationError, quantize_rub

_MAX_LEDGER_AMOUNT = Decimal("1e30")  # NUMERIC(38,8), exclusive
_MAX_RUB_VALUATION = Decimal("1e36")  # NUMERIC(38,2), exclusive
CAPITAL_PREVIEW_LIFETIME = timedelta(minutes=15)


class CapitalTransferKind(StrEnum):
    DEPOSIT = "deposit"
    WITHDRAWAL = "withdrawal"


def validate_capital_amount(value: Decimal, label: str) -> None:
    if not value.is_finite() or not 0 < value < _MAX_LEDGER_AMOUNT:
        raise DomainValidationError(f"{label}: укажите положительное значение в пределах точности журнала.")
    with localcontext(prec=40):
        if quantize_amount(value, 8) != value:
            raise DomainValidationError(f"{label}: допускается не более 8 знаков после запятой.")


@dataclass(frozen=True, slots=True, kw_only=True)
class CapitalTransferCommand:
    owner_id: int
    kind: CapitalTransferKind
    currency: CurrencyCode
    amount: Decimal
    move_at: date
    manual_rub_rate: Decimal | None = None
    comment: str | None = None
    rub_valuation: Decimal | None = field(init=False)

    def __post_init__(self) -> None:
        if self.owner_id <= 0 or not isinstance(self.kind, CapitalTransferKind):
            raise DomainValidationError("Укажите вкладчика и вид движения капитала.")
        validate_capital_amount(self.amount, "Сумма")
        if self.currency.value == "USDT":
            if self.manual_rub_rate is None:
                raise DomainValidationError("Укажите ручной курс USDT.")
            validate_capital_amount(self.manual_rub_rate, "Курс USDT")
        elif self.currency.value != "RUB" or self.manual_rub_rate is not None:
            raise DomainValidationError("Поддерживаются RUB без ручного курса и USDT с ручным курсом.")
        object.__setattr__(self, "rub_valuation", self._value_deposit_in_rub())

    @property
    def capital_delta(self) -> Decimal:
        return self.amount if self.kind is CapitalTransferKind.DEPOSIT else -self.amount

    def _value_deposit_in_rub(self) -> Decimal | None:
        if self.kind is not CapitalTransferKind.DEPOSIT or self.manual_rub_rate is None:
            return None
        with localcontext(prec=80):
            value = quantize_rub(self.amount * self.manual_rub_rate)
        if value >= _MAX_RUB_VALUATION:
            raise DomainValidationError("Рублёвая оценка превышает допустимую точность журнала.")
        return value


@dataclass(frozen=True, slots=True, kw_only=True)
class CapitalTransferPreview:
    id: UUID
    actor_id: int
    command: CapitalTransferCommand
    wallet_binding_version: int
    wallet: ActiveClientWallet
    account: WalletAccountSnapshot
    capital_before: Decimal
    expires_at: datetime
    capital_reserved_before: Decimal = Decimal(0)

    @property
    def wallet_after(self) -> Decimal:
        return self.account.balance - self.command.capital_delta

    @property
    def capital_after(self) -> Decimal:
        return self.capital_before + self.command.capital_delta

    def validate_balances(self) -> None:
        if not self.account.balance.is_finite() or not self.capital_before.is_finite():
            raise DomainStateError("Остаток счёта требует сверки.")
        precision = self.account.precision
        if quantize_amount(self.command.amount, precision) != self.command.amount:
            raise DomainValidationError(f"Сумма должна соответствовать точности счёта ({precision} знаков).")
        if quantize_amount(self.account.balance, precision) != self.account.balance:
            raise DomainStateError("Остаток не соответствует текущей точности основного кошелька.")
        if self.command.kind is CapitalTransferKind.DEPOSIT and self.wallet_after < 0:
            raise DomainStateError("Недостаточно средств на основном кошельке.")
        if self.command.kind is CapitalTransferKind.WITHDRAWAL:
            CapitalFunds(self.capital_before, self.capital_reserved_before).require_withdrawal(self.command.amount)
        if abs(self.wallet_after) >= _MAX_LEDGER_AMOUNT:
            raise DomainStateError("Итоговый остаток основного кошелька превышает предел журнала.")


@dataclass(frozen=True, slots=True)
class CapitalFunds:
    balance: Decimal
    reserved: Decimal

    @property
    def available(self) -> Decimal:
        return self.balance - self.reserved

    def require_withdrawal(self, amount: Decimal) -> None:
        if not self.balance.is_finite():
            raise DomainStateError("Остаток счёта требует сверки.")
        if self.available < amount:
            raise DomainStateError("Недостаточно средств в капитале с учётом резервов.")


@dataclass(frozen=True, slots=True)
class CapitalTransferPosting:
    movement_id: int
    wallet_transaction_id: int


@dataclass(frozen=True, slots=True)
class CapitalTransferResult:
    preview: CapitalTransferPreview
    posting: CapitalTransferPosting
