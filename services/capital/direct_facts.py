from __future__ import annotations

from domain import DomainStateError, DomainValidationError
from services.unit_of_work import UnitOfWorkFactory

from .access import require_operator
from .direct_models import CapitalDirectFact, ManualCapitalFact, RecordedFactRef
from .models import CapitalActor
from .ports import CapitalDirectFactRepositoryPort


async def require_fact(repository: CapitalDirectFactRepositoryPort, source_ref: str) -> CapitalDirectFact:
    fact = await repository.lock_fact(source_ref)
    if fact is None:
        raise DomainStateError("Подтверждённый факт не найден.")
    return fact


async def fact_issue(repository: CapitalDirectFactRepositoryPort, fact: CapitalDirectFact) -> str | None:
    if fact.review_reason is not None:
        return fact.review_reason
    observation = fact.observation
    try:
        if observation.recorded is None:
            if await repository.find_recorded_fact(observation.source_ref) is not None:
                return "Для ручного подтверждения найдена запись в журнале. Нужна ручная сверка."
        else:
            current = await repository.read_recorded(observation.recorded)
            if (current.source_ref, current.terms) != (observation.source_ref, observation.terms):
                return "Данные источника изменились. Нужна ручная сверка."
    except DomainStateError as exc:
        return str(exc)
    return None


class CapitalDirectFacts:
    def __init__(self, unit_of_work_factory: UnitOfWorkFactory) -> None:
        self._unit_of_work = unit_of_work_factory

    async def get(self, actor: CapitalActor, *, source_ref: str) -> CapitalDirectFact:
        require_operator(actor)
        async with self._unit_of_work() as unit:
            return await require_fact(unit.capital_direct_facts, source_ref)

    async def register_recorded(self, actor: CapitalActor, reference: RecordedFactRef) -> CapitalDirectFact:
        actor_id = require_operator(actor)
        async with self._unit_of_work() as unit:
            repository = unit.capital_direct_facts
            observation = await repository.read_recorded(reference)
            fact = await repository.save(observation, actor_id=actor_id)
            await unit.commit()
            return fact

    async def register_manual(self, actor: CapitalActor, command: ManualCapitalFact) -> CapitalDirectFact:
        actor_id = require_operator(actor)
        observation = command.observation()
        async with self._unit_of_work() as unit:
            repository = unit.capital_direct_facts
            if await repository.find_recorded_fact(observation.source_ref) is not None:
                raise DomainStateError("Факт уже есть в журнале. Выберите существующую запись.")
            fact = await repository.save(observation, actor_id=actor_id)
            await unit.commit()
            return fact

    async def review(self, actor: CapitalActor, *, source_ref: str, reason: str | None = None) -> CapitalDirectFact:
        actor_id = require_operator(actor)
        if reason is not None and not reason.strip():
            raise DomainValidationError("Укажите основание для ручной сверки.")
        async with self._unit_of_work() as unit:
            repository = unit.capital_direct_facts
            fact = await require_fact(repository, source_ref)
            issue = (reason.strip() if reason is not None else None) or await fact_issue(repository, fact)
            if issue is not None:
                fact = await repository.mark_review(fact, actor_id=actor_id, reason=issue)
                await unit.commit()
            return fact
