from __future__ import annotations

from domain import DomainStateError

from .access import require_capital_reader, require_operator
from .models import CapitalActor, CapitalOwnerBalances, CapitalStatement, CapitalTurnover
from .ports import CapitalStatementRepositoryPort

TURNOVER_ACTIVITY_LIMIT = 50


class CapitalStatements:
    def __init__(self, repository: CapitalStatementRepositoryPort) -> None:
        self._repository = repository

    async def owner_balances(self, actor: CapitalActor) -> tuple[CapitalOwnerBalances, ...]:
        require_operator(actor)
        return await self._repository.get_owner_balances()

    async def turnover(self, actor: CapitalActor) -> CapitalTurnover:
        require_capital_reader(actor)
        return await self._repository.get_turnover(recent_limit=TURNOVER_ACTIVITY_LIMIT)

    async def work(self, actor: CapitalActor, *, owner_id: int) -> CapitalStatement:
        require_operator(actor)
        statement = await self._repository.get_work_statement(owner_id)
        if statement is None:
            raise DomainStateError("Действующий вкладчик не найден.")
        return statement

    async def personal(self, telegram_user_id: int | None, *, owner_id: int | None = None) -> CapitalStatement:
        if telegram_user_id is not None and telegram_user_id > 0:
            statement = await self._repository.get_personal_statement(telegram_user_id, owner_id=owner_id)
            if statement is not None:
                return statement
        raise DomainStateError("Личная выписка недоступна.")
