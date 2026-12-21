from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from uuid import UUID

from aiogram.filters.callback_data import CallbackData

from domain import CurrencyCode, DomainValidationError
from services.capital.direct_models import (
    CancelDirectWithdrawal,
    CapitalFactTerms,
    ManualCapitalFact,
    RecordedFactKind,
    RecordedFactRef,
)
from services.capital.models import CreateCapitalOwner, PayoutKind
from services.capital.payout_models import (
    FixedInterestCommand,
    PayoutMonth,
    ProfitSplitCommand,
    ReportedProfit,
    SetInterestTerms,
)
from services.capital.payout_posting_models import PayoutCorrectionCommand
from services.capital.transfer_models import CapitalTransferCommand, CapitalTransferKind
from services.expression_calculator import parse_amount_literal


class CapitalAction(StrEnum):
    OWNERS = "owners"
    SEARCH = "search"
    CREATE = "new"
    OWNER = "owner"
    HISTORY = "history"
    PERSONAL = "personal"
    BIND_WALLET = "wallet"
    BIND_PERSONAL = "access"
    SET_INTEREST = "set_interest"
    DEPOSIT = "deposit"
    WITHDRAW = "withdraw"
    WALLET_DEPOSIT = "wd"
    WALLET_WITHDRAW = "ww"
    DIRECT_DEPOSIT = "dd"
    DIRECT_WITHDRAW = "dw"
    FACTS = "facts"
    RECORDED_FACT = "fact"
    MANUAL_FACT = "manual"
    ISSUE = "issue"
    CANCEL = "cancel"
    PAYOUTS = "payouts"
    FIXED = "fixed"
    SPLIT = "split"
    CORRECTION = "correct"
    LOCAL_CONFIRM = "ok"
    WALLET_CONFIRM = "wallet_ok"
    DIRECT_CONFIRM = "direct_ok"
    FIXED_APPROVE = "fixed_ok"
    SPLIT_APPROVE = "split_ok"
    PAYOUT_CONFIRM = "pay"
    CORRECTION_CONFIRM = "corr_ok"


class CapitalButton(CallbackData, prefix="capital"):
    action: CapitalAction
    key: str = ""
    page: int = 0


@dataclass(frozen=True, slots=True)
class DirectIssue:
    operation_id: UUID
    source_ref: str
    review_note: str | None


def _parts(text: str, *counts: int) -> list[str]:
    fields = [part.strip() for part in text.split("|")]
    if len(fields) not in counts or not all(fields):
        raise DomainValidationError("Заполните поля из подсказки через |. Для пустого поля используйте -.")
    return fields


def record_id(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        value = 0
    if not 0 < value < 2**63:
        raise DomainValidationError("Укажите положительный числовой ID.")
    return value


def operation_id(text: str) -> UUID:
    try:
        return UUID(text)
    except ValueError as exc:
        raise DomainValidationError("Укажите UUID операции из её карточки.") from exc


def _optional(text: str) -> str | None:
    return None if text == "-" else text


def _decimal(text: str, *, allow_k_suffix: bool = False) -> Decimal:
    try:
        value = parse_amount_literal(text) if allow_k_suffix else Decimal(text.replace(",", "."))
    except InvalidOperation as exc:
        raise DomainValidationError("Укажите сумму или курс числом.") from exc
    if not value.is_finite():
        raise DomainValidationError("Укажите конечную сумму или курс.")
    return value


def _optional_decimal(text: str, *, allow_k_suffix: bool = False) -> Decimal | None:
    return None if text == "-" else _decimal(text, allow_k_suffix=allow_k_suffix)


def _date(text: str) -> date:
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise DomainValidationError("Укажите дату в формате ГГГГ-ММ-ДД.") from exc


def _month(text: str) -> PayoutMonth:
    return PayoutMonth(_date(f"{text}-01"))


def new_owner(text: str) -> CreateCapitalOwner:
    name, kind = _parts(text, 2)
    payout_kind = {"проценты": PayoutKind.FIXED_INTEREST, "50/50": PayoutKind.PROFIT_SHARE}.get(kind.lower())
    if payout_kind is None or len(name) > 160:
        raise DomainValidationError("Укажите имя до 160 символов и вид выплат «проценты» или «50/50».")
    return CreateCapitalOwner(name=name, payout_kind=payout_kind)


def transfer(text: str, kind: CapitalTransferKind, *, direct_fact: bool) -> tuple[CapitalTransferCommand, str | None]:
    fields = _parts(text, 7 if direct_fact else 6)
    owner, currency, amount, moved_on, rate, comment = fields[:6]
    return CapitalTransferCommand(
        owner_id=record_id(owner), kind=kind, currency=CurrencyCode(currency),
        amount=_decimal(amount, allow_k_suffix=True),
        move_at=_date(moved_on), manual_rub_rate=_optional_decimal(rate), comment=_optional(comment),
    ), fields[6] if direct_fact else None


def fixed_interest(text: str) -> FixedInterestCommand:
    owner, period, principal, rate, approved = _parts(text, 5)
    return FixedInterestCommand(
        record_id(owner), _month(period), CurrencyCode(principal), _optional_decimal(rate),
        _optional_decimal(approved, allow_k_suffix=True),
    )


def interest_settings(owner_id: int, text: str) -> SetInterestTerms:
    rate, effective_from, principal, payout = _parts(text, 4)
    return SetInterestTerms(
        owner_id=owner_id,
        monthly_percent=_decimal(rate.removesuffix("%").strip()),
        effective_from=_date(effective_from),
        principal_currency=CurrencyCode(principal),
        payout_currency=CurrencyCode(payout),
    )


def split(text: str) -> ProfitSplitCommand:
    period, amount, *report = _parts(text, 2, 5)
    month = _month(period)
    reported = (
        ReportedProfit(month, CurrencyCode(report[0]), _decimal(report[1], allow_k_suffix=True), report[2])
        if report else None
    )
    return ProfitSplitCommand(month, _decimal(amount, allow_k_suffix=True), reported)


def correction(text: str) -> PayoutCorrectionCommand:
    original, amount, reason = _parts(text, 3)
    return PayoutCorrectionCommand(
        original_transaction_id=record_id(original), amount_delta=_decimal(amount, allow_k_suffix=True), reason=reason,
    )


def recorded_fact(text: str) -> RecordedFactRef:
    kind, ref = _parts(text, 2)
    try:
        source = RecordedFactKind(kind)
    except ValueError as exc:
        raise DomainValidationError("Укажите кассовый расчёт, кассовую проводку или USDT-факт из списка в подсказке.") from exc
    return RecordedFactRef(source, record_id(ref))


def manual_fact(text: str) -> ManualCapitalFact:
    direction, currency, amount, occurred_on, ref, evidence = _parts(text, 6)
    kind = {"приход": CapitalTransferKind.DEPOSIT, "выдача": CapitalTransferKind.WITHDRAWAL}.get(direction.lower())
    if kind is None:
        raise DomainValidationError("Укажите направление «приход» или «выдача».")
    return ManualCapitalFact(
        reference=ref, evidence=evidence, external_unposted_confirmed=True,
        terms=CapitalFactTerms(
            kind, CurrencyCode(currency), _decimal(amount, allow_k_suffix=True), _date(occurred_on),
        ),
    )


def issue(text: str) -> DirectIssue:
    operation, fact, note = _parts(text, 3)
    return DirectIssue(operation_id(operation), fact, _optional(note))


def cancel(text: str) -> CancelDirectWithdrawal:
    operation, no_issuance, no_payment, reason = _parts(text, 4)
    evidence = {no_issuance.lower(), no_payment.lower()}
    if not evidence <= {"да", "нет"}:
        raise DomainValidationError("Ответьте «да» или «нет» на оба вопроса о выдаче.")
    return CancelDirectWithdrawal(
        operation_id=operation_id(operation), no_issuance_confirmed=no_issuance.lower() == "да",
        no_payment_in_progress_confirmed=no_payment.lower() == "да", reason=reason,
    )
