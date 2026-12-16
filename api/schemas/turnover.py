from datetime import date
from typing import Literal

from pydantic import BaseModel

from api.schemas.common import DecimalAmount
from services.capital.models import CapitalPayoutStatus


class TurnoverBalanceDto(BaseModel):
    currency: str
    amount: DecimalAmount | None


class TurnoverOwnerDto(BaseModel):
    id: str
    name: str
    balances: list[TurnoverBalanceDto]


class TurnoverMovementDto(BaseModel):
    id: str
    ownerId: str
    date: date
    direction: Literal["deposit", "withdrawal", "unknown"]
    currency: str
    amount: DecimalAmount | None


class TurnoverPayoutDto(BaseModel):
    id: str
    ownerId: str
    date: date
    kind: Literal["fixed_interest", "profit_share", "correction", "legacy"]
    status: CapitalPayoutStatus
    currency: str
    amount: DecimalAmount | None
    paidAmount: DecimalAmount | None


class TurnoverResponse(BaseModel):
    balances: list[TurnoverBalanceDto]
    owners: list[TurnoverOwnerDto]
    recentMovements: list[TurnoverMovementDto]
    recentPayouts: list[TurnoverPayoutDto]
