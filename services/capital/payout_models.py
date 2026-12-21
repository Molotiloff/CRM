from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal, localcontext
from enum import StrEnum
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db_asyncpg.ports.clients import ActiveClientWallet
from db_asyncpg.utils import quantize_amount
from domain import CurrencyCode, DomainValidationError

from .models import CapitalOwner, WalletBinding

CAPITAL_CURRENCIES = frozenset({CurrencyCode("RUB"), CurrencyCode("USDT")})


@dataclass(frozen=True, slots=True)
class PayoutMonth:
    start: date

    def __post_init__(self) -> None:
        if self.start.day != 1 or self.start == date(9999, 12, 1):
            raise DomainValidationError("Укажите первое число расчётного месяца.")

    @property
    def end(self) -> date:
        if self.start.month == 12:
            return date(self.start.year + 1, 1, 1)
        return date(self.start.year, self.start.month + 1, 1)

    @property
    def days(self) -> int:
        return (self.end - self.start).days


class EffectiveDay(StrEnum):
    SAME_DAY = "same_day"
    NEXT_DAY = "next_day"


class InterestRounding(StrEnum):
    TOTAL_HALF_UP = "total_half_up"
    TOTAL_DOWN = "total_down"


class MonthlyRateUnit(StrEnum):
    FRACTION = "monthly_fraction"
    PERCENT = "monthly_percent"


@dataclass(frozen=True, slots=True)
class ApprovedBy:
    actor_id: int
    at: datetime


@dataclass(frozen=True, slots=True)
class InterestPolicy:
    timezone: str
    day_start: time
    deposits_effective: EffectiveDay
    withdrawals_effective: EffectiveDay
    rounding: InterestRounding
    approval: ApprovedBy

    def closes_at(self, month: PayoutMonth) -> datetime:
        try:
            timezone = ZoneInfo(self.timezone)
        except ZoneInfoNotFoundError as exc:
            raise DomainValidationError("У утверждённого правила указан неизвестный часовой пояс.") from exc
        return datetime.combine(month.end, self.day_start, tzinfo=timezone).astimezone(UTC)


@dataclass(frozen=True, slots=True)
class InterestTerms:
    id: int
    effective_from: date
    monthly_rate: Decimal
    unit: MonthlyRateUnit
    payout_currency: CurrencyCode
    approval: ApprovedBy

    @property
    def monthly_fraction(self) -> Decimal:
        return self.monthly_rate.scaleb(-2) if self.unit is MonthlyRateUnit.PERCENT else self.monthly_rate


@dataclass(frozen=True, slots=True, kw_only=True)
class SetInterestTerms:
    owner_id: int
    principal_currency: CurrencyCode
    effective_from: date
    monthly_percent: Decimal
    payout_currency: CurrencyCode

    def __post_init__(self) -> None:
        if self.owner_id <= 0 or self.owner_id >= 2**63:
            raise DomainValidationError("Укажите положительный ID вкладчика.")
        if self.principal_currency not in CAPITAL_CURRENCIES or self.payout_currency not in CAPITAL_CURRENCIES:
            raise DomainValidationError("Валюта вклада и валюта выплаты должны быть RUB или USDT.")
        rate = self.monthly_percent
        if not rate.is_finite() or not 0 <= rate < Decimal("1e26"):
            raise DomainValidationError("Укажите неотрицательную месячную ставку в процентах.")
        with localcontext(prec=40):
            if quantize_amount(rate, 12) != rate:
                raise DomainValidationError("Укажите ставку с точностью до 12 знаков после запятой.")


@dataclass(frozen=True, slots=True, kw_only=True)
class InterestTermsPreview:
    actor_id: int
    owner: CapitalOwner
    command: SetInterestTerms
    versions: tuple[InterestTerms, ...]


@dataclass(frozen=True, slots=True)
class InterestMovement:
    move_at: date
    amount: Decimal


@dataclass(frozen=True, slots=True)
class InterestInterval:
    start: date
    end: date
    balance: Decimal
    terms: InterestTerms | None

    @property
    def days(self) -> int:
        return (self.end - self.start).days


@dataclass(frozen=True, slots=True)
class InterestBasis:
    month: PayoutMonth
    intervals: tuple[InterestInterval, ...]
    payout_currency: CurrencyCode
    weighted_sum: Decimal


@dataclass(frozen=True, slots=True)
class FixedInterestCommand:
    owner_id: int
    month: PayoutMonth
    principal_currency: CurrencyCode
    manual_rub_rate: Decimal | None = None
    approved_amount: Decimal | None = None

    def __post_init__(self) -> None:
        if self.owner_id <= 0 or self.principal_currency not in CAPITAL_CURRENCIES:
            raise DomainValidationError("Укажите вкладчика и валюту вклада RUB или USDT.")


@dataclass(frozen=True, slots=True)
class ReportedProfit:
    month: PayoutMonth
    currency: CurrencyCode
    amount: Decimal
    reference: str

    def __post_init__(self) -> None:
        if not self.amount.is_finite() or not self.reference.strip():
            raise DomainValidationError("Укажите сумму и основание отчёта о прибыли.")


@dataclass(frozen=True, slots=True)
class ProfitSplitCommand:
    month: PayoutMonth
    amount: Decimal
    report: ReportedProfit | None = None

    def __post_init__(self) -> None:
        if self.report is not None and self.report.month != self.month:
            raise DomainValidationError("Отчёт о прибыли должен относиться к выбранному месяцу.")


@dataclass(frozen=True, slots=True)
class ProfitSplitSettings:
    odd_share_owner_id: int
    other_owner_id: int
    currency: CurrencyCode
    precision: int
    approval: ApprovedBy


class ProfitWarning(StrEnum):
    EXCEEDS_PROFIT = "exceeds_profit"
    REPORT_UNAVAILABLE = "report_unavailable"
    REPORT_CURRENCY_MISMATCH = "report_currency_mismatch"


@dataclass(frozen=True, slots=True)
class ProfitShares:
    odd_share: Decimal
    other_share: Decimal
    warning: ProfitWarning | None


@dataclass(frozen=True, slots=True)
class PayoutDestination:
    binding: WalletBinding
    wallet: ActiveClientWallet | None = None
    account_id: int | None = None
    precision: int | None = None
    balance: Decimal | None = field(default=None, compare=False)


class PayoutPreviewKind(StrEnum):
    FIXED_INTEREST = "fixed_interest"
    PROFIT_SHARE = "profit_share"


@dataclass(frozen=True, slots=True, kw_only=True)
class PayoutPreview:
    id: UUID
    kind: PayoutPreviewKind
    month: PayoutMonth
    payout_currency: CurrencyCode
    calculated_amount: Decimal
    approved_amount: Decimal
    snapshot: str
    actor_id: int
    expires_at: datetime
    owner_id: int | None = None
    principal_currency: CurrencyCode | None = None
    manual_rub_rate: Decimal | None = None
    superseded_at: datetime | None = None
    approved_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class FixedInterestPreview:
    draft: PayoutPreview
    basis: InterestBasis
    policy: InterestPolicy
    destination: PayoutDestination


@dataclass(frozen=True, slots=True)
class ProfitSplitPreview:
    draft: PayoutPreview
    shares: ProfitShares
    odd_share_destination: PayoutDestination
    other_destination: PayoutDestination
    odd_posted: bool = False
    other_posted: bool = False
