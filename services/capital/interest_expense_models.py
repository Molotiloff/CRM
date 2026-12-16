from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from domain import CurrencyCode

from .payout_models import PayoutMonth


@dataclass(frozen=True, slots=True)
class InterestExpenseEntry:
    transaction_id: int
    owner_id: int
    payout_month: PayoutMonth
    posted_at: datetime
    currency: CurrencyCode
    amount: Decimal
    manual_rub_rate: Decimal | None
    original_transaction_id: int | None
    original_posted_at: datetime | None


@dataclass(frozen=True, slots=True)
class InterestExpenseReport:
    month: PayoutMonth
    entries: tuple[InterestExpenseEntry, ...]
    rub_amount: Decimal
    usdt_amount: Decimal
    rub_total: Decimal
    unvalued_usdt_count: int
