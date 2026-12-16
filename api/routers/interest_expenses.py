from datetime import date

from fastapi import APIRouter, Depends, Request, Response, status

from api.dependencies import require_role
from api.models import ApiUser, UserRole
from api.openapi import error_responses
from api.presentation.interest_expenses import present_interest_expenses
from api.schemas.interest_expenses import InterestExpensesResponse
from services.capital.interest_expenses import InterestExpenses
from services.capital.models import CapitalActor
from services.capital.payout_models import PayoutMonth

router = APIRouter(prefix="/api/v1/expenses", tags=["expenses"])


def get_interest_expenses(request: Request) -> InterestExpenses:
    return request.app.state.interest_expenses


@router.get(
    "/interest",
    response_model=InterestExpensesResponse,
    responses=error_responses(
        status.HTTP_400_BAD_REQUEST,
        status.HTTP_401_UNAUTHORIZED,
        status.HTTP_403_FORBIDDEN,
    ),
)
async def interest_expenses(
    response: Response,
    month: date | None = None,
    user: ApiUser = Depends(require_role(UserRole.manager)),
    service: InterestExpenses = Depends(get_interest_expenses),
) -> InterestExpensesResponse:
    actor = CapitalActor(telegram_user_id=user.tg_user_id, role=user.role)
    report = await service.report(actor, month=PayoutMonth(month) if month is not None else None)
    response.headers["Cache-Control"] = "private, no-store"
    return present_interest_expenses(report)
