from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from db_asyncpg.ports.clients import ActiveClientWallet
from domain import CurrencyCode, DomainStateError
from domain.user_role import UserRole


class PayoutKind(StrEnum):
    FIXED_INTEREST = "fixed_interest"
    PROFIT_SHARE = "profit_share"


@dataclass(frozen=True, slots=True, kw_only=True)
class CapitalActor:
    """Identity and role verified by the calling transport."""

    telegram_user_id: int | None
    role: UserRole | None


@dataclass(frozen=True, slots=True, kw_only=True)
class CreateCapitalOwner:
    name: str
    payout_kind: PayoutKind


@dataclass(frozen=True, slots=True)
class WalletBinding:
    owner_id: int
    client_id: int | None
    version: int

    def require_current(self, current: WalletBinding) -> None:
        if self != current:
            raise DomainStateError("Привязка основного кошелька изменилась. Нужен новый предпросмотр.")


@dataclass(frozen=True, slots=True)
class CapitalOwner:
    owner_id: int
    name: str
    is_active: bool
    payout_kind: PayoutKind | None
    wallet_binding: WalletBinding


@dataclass(frozen=True, slots=True, kw_only=True)
class WalletBindingPreview:
    actor_id: int
    current: WalletBinding
    target: ActiveClientWallet


@dataclass(frozen=True, slots=True)
class StatementAccess:
    owner_id: int
    telegram_user_id: int | None
    version: int


@dataclass(frozen=True, slots=True, kw_only=True)
class StatementAccessPreview:
    actor_id: int
    current: StatementAccess
    telegram_user_id: int | None


@dataclass(frozen=True, slots=True)
class CapitalBalance:
    currency: CurrencyCode
    amount: Decimal


@dataclass(frozen=True, slots=True, kw_only=True)
class CapitalOwnerBalances:
    owner_id: int
    name: str
    is_active: bool
    balances: tuple[CapitalBalance, ...]


@dataclass(frozen=True, slots=True)
class CapitalMovement:
    movement_id: int
    currency: CurrencyCode
    amount: Decimal
    move_at: date
    kind: str
    rub_rate: Decimal
    rub_valuation: Decimal | None = None

    @property
    def direction(self) -> Literal["deposit", "withdrawal", "unknown"]:
        if not self.amount.is_finite():
            return "unknown"
        return "deposit" if self.amount >= 0 else "withdrawal"


class CapitalPayoutStatus(StrEnum):
    POSTED = "posted"
    PENDING = "pending"
    PARTIAL = "partial"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class CapitalPayout:
    payout_id: int
    period: date
    kind: str
    principal_currency: CurrencyCode
    payout_currency: CurrencyCode
    accrued: Decimal
    paid: Decimal
    wallet_transaction_id: int | None = None

    @property
    def status(self) -> CapitalPayoutStatus:
        if not self.paid.is_finite() or not self.accrued.is_finite():
            return CapitalPayoutStatus.UNKNOWN
        if self.kind == PayoutKind.FIXED_INTEREST or self.paid >= self.accrued:
            return CapitalPayoutStatus.POSTED
        if self.paid:
            return CapitalPayoutStatus.PARTIAL
        return CapitalPayoutStatus.PENDING


@dataclass(frozen=True, slots=True)
class CapitalProfitShare:
    period: date
    currency: CurrencyCode
    amount: Decimal
    posted: bool
    wallet_transaction_id: int | None
    slot: str

    @property
    def status(self) -> CapitalPayoutStatus:
        return CapitalPayoutStatus.POSTED if self.posted else CapitalPayoutStatus.PENDING


@dataclass(frozen=True, slots=True)
class CapitalPayoutAdjustment:
    posted_on: date
    currency: CurrencyCode
    amount: Decimal
    original_transaction_id: int
    wallet_transaction_id: int


@dataclass(frozen=True, slots=True)
class CapitalStatement:
    owner_id: int
    name: str
    balances: tuple[CapitalBalance, ...]
    movements: tuple[CapitalMovement, ...]
    payouts: tuple[CapitalPayout, ...]
    profit_shares: tuple[CapitalProfitShare, ...] = ()
    adjustments: tuple[CapitalPayoutAdjustment, ...] = ()


@dataclass(frozen=True, slots=True)
class CapitalTurnover:
    balances: tuple[CapitalBalance, ...]
    statements: tuple[CapitalStatement, ...]
