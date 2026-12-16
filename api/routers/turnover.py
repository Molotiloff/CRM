from fastapi import APIRouter, Depends, Request, Response, status

from api.dependencies import require_role
from api.models import ApiUser, UserRole
from api.openapi import error_responses
from api.presentation.turnover import present_turnover
from api.schemas.turnover import TurnoverResponse
from services.capital.models import CapitalActor
from services.capital.statements import CapitalStatements

router = APIRouter(prefix="/api/v1", tags=["turnover"])


def get_capital_statements(request: Request) -> CapitalStatements:
    return request.app.state.capital_statements


@router.get(
    "/turnover",
    response_model=TurnoverResponse,
    responses=error_responses(status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN),
)
async def turnover(
    response: Response,
    user: ApiUser = Depends(require_role(UserRole.manager)),
    statements: CapitalStatements = Depends(get_capital_statements),
) -> TurnoverResponse:
    snapshot = await statements.turnover(CapitalActor(telegram_user_id=user.tg_user_id, role=user.role))
    response.headers["Cache-Control"] = "private, no-store"
    return present_turnover(snapshot)
