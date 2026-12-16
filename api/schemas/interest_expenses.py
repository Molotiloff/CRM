from datetime import date

from pydantic import BaseModel

from api.schemas.common import DecimalAmount


class InterestExpenseEntryDto(BaseModel):
    transactionId: str
    ownerId: str
    postedOn: date
    payoutMonth: date
    currency: str
    amount: DecimalAmount
    rubRate: DecimalAmount | None
    originalTransactionId: str | None
    originalPostedOn: date | None


class InterestExpensesResponse(BaseModel):
    month: date
    rubAmount: DecimalAmount
    usdtAmount: DecimalAmount
    rubTotal: DecimalAmount
    unvaluedUsdtCount: int
    entries: list[InterestExpenseEntryDto]
