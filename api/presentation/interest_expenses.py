from api.schemas.interest_expenses import InterestExpenseEntryDto, InterestExpensesResponse
from services.capital.interest_expense_models import InterestExpenseReport
from services.capital.interest_expenses import interest_expense_day


def present_interest_expenses(report: InterestExpenseReport) -> InterestExpensesResponse:
    return InterestExpensesResponse(
        month=report.month.start,
        rubAmount=format(report.rub_amount, "f"),
        usdtAmount=format(report.usdt_amount, "f"),
        rubTotal=format(report.rub_total, "f"),
        unvaluedUsdtCount=report.unvalued_usdt_count,
        entries=[
            InterestExpenseEntryDto(
                transactionId=str(entry.transaction_id),
                ownerId=str(entry.owner_id),
                postedOn=interest_expense_day(entry.posted_at),
                payoutMonth=entry.payout_month.start,
                currency=entry.currency.value,
                amount=format(entry.amount, "f"),
                rubRate=format(entry.manual_rub_rate, "f") if entry.manual_rub_rate is not None else None,
                originalTransactionId=str(entry.original_transaction_id) if entry.original_transaction_id is not None else None,
                originalPostedOn=interest_expense_day(entry.original_posted_at) if entry.original_posted_at is not None else None,
            )
            for entry in report.entries
        ],
    )
