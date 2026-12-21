from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext

from aiogram import html
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from domain import CurrencyCode
from services.capital.direct_models import (
    CapitalDirectFact,
    DirectCapitalOperation,
    DirectCapitalState,
)
from services.capital.models import (
    CapitalOwner,
    CapitalOwnerBalances,
    CapitalPayoutStatus,
    CapitalStatement,
    PayoutKind,
)
from services.capital.payout_models import (
    FixedInterestPreview,
    InterestTermsPreview,
    PayoutDestination,
    ProfitSplitPreview,
    ProfitWarning,
    ReportedProfit,
)
from services.capital.payout_posting_models import PayoutCorrectionPreview, ProfitSharePosting
from services.capital.transfer_models import (
    CapitalTransferCommand,
    CapitalTransferKind,
    CapitalTransferPreview,
)
from services.number_formatting import format_amount_core, format_rate

from .capital_forms import CapitalAction, CapitalButton

_PAGE_SIZE = 6
_OWNER_PAGE_SIZE = 12
PAYOUT_LABELS = {
    PayoutKind.FIXED_INTEREST: "Фиксированные проценты",
    PayoutKind.PROFIT_SHARE: "Доля прибыли 50/50",
}
_PAYOUT_STATUS_LABELS = {
    CapitalPayoutStatus.POSTED: "Зачислено",
    CapitalPayoutStatus.PENDING: "К выплате",
    CapitalPayoutStatus.PARTIAL: "Частично зачислено",
    CapitalPayoutStatus.UNKNOWN: "Требуется сверка",
}
_MOVEMENT_LABELS = {"deposit": "Взнос", "withdrawal": "Возврат", "unknown": "Требуется сверка"}


@dataclass(frozen=True, slots=True)
class CapitalCard:
    text: str
    keyboard: InlineKeyboardMarkup | None = None


def button(label: str, action: CapitalAction, key: str = "", *, page: int = 0) -> InlineKeyboardButton:
    return InlineKeyboardButton(text=label, callback_data=CapitalButton(action=action, key=key, page=page).pack())


def keys(*rows: tuple[InlineKeyboardButton, ...]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[list(row) for row in rows])


def confirm_card(
    text: str, action: CapitalAction, key: str, *, label: str = "Подтвердить",
) -> CapitalCard:
    return CapitalCard(text, keys((button(label, action, key),)))


def safe(value: str, limit: int = 240) -> str:
    return html.quote(value if len(value) <= limit else f"{value[:limit - 1]}…")


def money(amount: Decimal, currency: CurrencyCode, precision: int | None = None) -> str:
    if not amount.is_finite():
        return "Требуется сверка"
    with localcontext(prec=max(40, len(amount.as_tuple().digits) + 10)):
        if precision is None:
            exponent = amount.normalize().as_tuple().exponent
            precision = max(0, -exponent) if isinstance(exponent, int) else 0
        formatted = format_amount_core(amount, precision)
    return f"{formatted} {currency.value}"


def _change(before: Decimal, after: Decimal, currency: CurrencyCode, precision: int | None = None) -> str:
    return f"{money(before, currency, precision)} → {money(after, currency, precision)}"


def work_menu_text(owners: tuple[CapitalOwnerBalances, ...]) -> str:
    lines = ["Оборотка", ""]
    for owner in owners:
        name = " ".join(owner.name.split())
        status = " (неактивен)" if not owner.is_active else ""
        amounts = " · ".join(money(balance.amount, balance.currency) for balance in owner.balances)
        lines.append(f"№{owner.owner_id} · {name}{status} — {amounts or '0'}")
    if not owners:
        lines.append("Вкладчиков пока нет.")
    return "\n".join(lines)


def owners_card(owners: tuple[CapitalOwner, ...], page: int) -> CapitalCard:
    if not owners:
        return CapitalCard("Вкладчиков пока нет.")

    last = (len(owners) - 1) // _OWNER_PAGE_SIZE
    page = max(0, min(page, last))
    window = owners[page * _OWNER_PAGE_SIZE : (page + 1) * _OWNER_PAGE_SIZE]
    lines = ["<b>Вкладчики</b>"]
    rows: list[tuple[InlineKeyboardButton, ...]] = [
        (button(f"№{owner.owner_id} · {owner.name[:55]}", CapitalAction.OWNER, str(owner.owner_id)),)
        for owner in window if owner.is_active
    ]
    inactive = [f"№{owner.owner_id} · {safe(owner.name, 55)}" for owner in window if not owner.is_active]
    if inactive:
        lines.extend(("", "<b>Неактивные</b>", *inactive))
    if last:
        lines.append(f"\nСтраница {page + 1} из {last + 1}")
        rows.append(tuple(
            button(label, CapitalAction.OWNERS, page=index)
            for label, index in (("Назад", page - 1), ("Дальше", page + 1)) if 0 <= index <= last
        ))
    return CapitalCard("\n".join(lines), keys(*rows) if rows else None)


def owner_card(owner: CapitalOwner) -> CapitalCard:
    key = str(owner.owner_id)
    wallet = f"клиент №{owner.wallet_binding.client_id}" if owner.wallet_binding.client_id else "ожидает привязки"
    payout = PAYOUT_LABELS[owner.payout_kind] if owner.payout_kind is not None else "Вид выплат не утверждён"
    rows: list[tuple[InlineKeyboardButton, ...]] = [
        (button("Выписка", CapitalAction.HISTORY, key),),
        (button("Основной кошелёк", CapitalAction.BIND_WALLET, key),
         button("Доступ к личной выписке", CapitalAction.BIND_PERSONAL, key)),
    ]
    if owner.payout_kind is not PayoutKind.PROFIT_SHARE:
        rows.append((button("Настроить процент", CapitalAction.SET_INTEREST, key),))
    return CapitalCard(
        f"<b>{safe(owner.name)}</b> · вкладчик №{key}\n"
        f"{payout}\nОсновной кошелёк: {wallet}",
        keys(*rows),
    )


def interest_terms_preview(preview: InterestTermsPreview) -> str:
    command = preview.command
    current = next((term for term in reversed(preview.versions) if term.effective_from <= command.effective_from), None)
    previous = (
        f"{format_rate(current.monthly_fraction.scaleb(2))}% в месяц · выплата {current.payout_currency.value}"
        if current is not None else "—"
    )
    return (
        f"<b>Фиксированные проценты</b>\n{safe(preview.owner.name)} · вкладчик №{command.owner_id}\n"
        f"Валюта вклада: {command.principal_currency.value}\n"
        f"Условия на эту дату до изменения: {previous}\n"
        f"Новая ставка: <b>{format_rate(command.monthly_percent)}% в месяц</b>\n"
        f"Дата начала: {command.effective_from:%d.%m.%Y}\n"
        f"Валюта выплаты: {command.payout_currency.value}"
    )


def statement_card(statement: CapitalStatement, page: int, *, personal: bool) -> CapitalCard:
    history = statement.movements
    count = max(len(history), len(statement.payouts), len(statement.profit_shares), len(statement.adjustments))
    last = max(0, (count - 1) // _PAGE_SIZE)
    page = max(0, min(page, last))
    window = slice(page * _PAGE_SIZE, (page + 1) * _PAGE_SIZE)
    title = "Личная выписка" if personal else f"Выписка · вкладчик №{statement.owner_id}"
    lines = [f"<b>{title}</b>", safe(statement.name), "", "<b>Инвестиционный остаток</b>"]
    lines.extend(money(balance.amount, balance.currency) for balance in statement.balances)
    if not statement.balances:
        lines.append("Движений пока нет.")
    if history[window]:
        lines.extend(("", "<b>Движения капитала</b>"))
        for item in history[window]:
            label = _MOVEMENT_LABELS[item.direction]
            lines.append(f"{item.move_at:%d.%m.%Y} · {label} · {money(item.amount, item.currency)} · №{item.movement_id}")
    if statement.payouts[window] or statement.profit_shares[window] or statement.adjustments[window]:
        lines.extend(("", "<b>Выплаты на основной кошелёк</b>"))
        for payout in statement.payouts[window]:
            fixed = payout.kind == PayoutKind.FIXED_INTEREST
            label = "Проценты" if fixed else "Историческая выплата"
            status = _PAYOUT_STATUS_LABELS[payout.status]
            amount = payout.accrued if payout.status is CapitalPayoutStatus.PENDING else payout.paid
            tx = _transaction_label(payout.wallet_transaction_id, personal=personal)
            lines.append(f"{payout.period:%m.%Y} · {label} · {status}: {money(amount, payout.payout_currency)}{tx}")
        for share in statement.profit_shares[window]:
            tx = _transaction_label(share.wallet_transaction_id, personal=personal)
            status = _PAYOUT_STATUS_LABELS[share.status]
            lines.append(f"{share.period:%m.%Y} · Доля 50/50 · {status}: {money(share.amount, share.currency)}{tx}")
        for adjustment in statement.adjustments[window]:
            tx = _transaction_label(adjustment.wallet_transaction_id, personal=personal)
            lines.append(f"{adjustment.posted_on:%d.%m.%Y} · Корректировка · {money(adjustment.amount, adjustment.currency)}{tx}")
    if last == 0:
        return CapitalCard("\n".join(lines))
    lines.append(f"\nСтраница {page + 1} из {last + 1}")
    action = CapitalAction.PERSONAL if personal else CapitalAction.HISTORY
    key = "" if personal else str(statement.owner_id)
    navigation = tuple(
        button(label, action, key, page=index)
        for label, index in (("Назад", page - 1), ("Дальше", page + 1)) if 0 <= index <= last
    )
    return CapitalCard("\n".join(lines), keys(navigation))


def _transaction_label(tx_id: int | None, *, personal: bool) -> str:
    return f" · проводка №{tx_id}" if tx_id is not None and not personal else ""


def transfer_terms(command: CapitalTransferCommand, owner: CapitalOwner, route: str) -> str:
    title = "Взнос" if command.kind is CapitalTransferKind.DEPOSIT else "Возврат вклада"
    rows = [
        f"<b>{title} · {route}</b>",
        f"Вкладчик №{owner.owner_id} · {safe(owner.name)}",
        f"Сумма: {money(command.amount, command.currency)}",
        f"Дата операции: {command.move_at:%d.%m.%Y}",
    ]
    if command.manual_rub_rate is not None:
        rows.append(f"Курс за 1 USDT: {money(command.manual_rub_rate, CurrencyCode('RUB'))}")
    if command.comment:
        rows.append(f"Комментарий: {safe(command.comment, 500)}")
    return "\n".join(rows)


def wallet_transfer(preview: CapitalTransferPreview, owner: CapitalOwner) -> str:
    command = preview.command
    return "\n".join((
        transfer_terms(command, owner, "через основной кошелёк"),
        f"Кошелёк: {safe(preview.wallet.name)} · чат <code>{preview.wallet.chat_id}</code>",
        f"Кошелёк: {_change(preview.account.balance, preview.wallet_after, command.currency, preview.account.precision)}",
        f"Инвестсчёт: {_change(preview.capital_before, preview.capital_after, command.currency)}",
        f"Зарезервировано: {money(preview.capital_reserved_before, command.currency)}",
    ))


def direct_transfer(operation: DirectCapitalOperation, owner: CapitalOwner) -> str:
    command, funds = operation.command, operation.funds
    currency = command.currency
    reserved = operation.fact_ref is None
    lines = [transfer_terms(command, owner, "прямой приход или выдача")]
    if reserved:
        lines.append(f"Тело вклада при резервировании: {money(funds.balance, currency)}")
        lines.append(f"Резерв: {_change(funds.reserved, funds.reserved + command.amount, currency)}")
        lines.append(f"Доступно: {_change(funds.available, funds.available - command.amount, currency)}")
        lines.append("Списание произойдёт после подтверждения фактической выдачи.")
    else:
        lines.append(f"Факт прихода: <code>{safe(operation.fact_ref or '')}</code>")
        lines.append(f"Инвестсчёт: {_change(funds.balance, funds.balance + command.amount, currency)}")
    return "\n".join(lines)


def fact_text(fact: CapitalDirectFact) -> str:
    observation = fact.observation
    terms = observation.terms
    direction = "Приход" if terms.kind is CapitalTransferKind.DEPOSIT else "Выдача"
    return (f"{direction}: {money(terms.amount, terms.currency)} · {terms.occurred_on:%d.%m.%Y}\n"
            f"Факт <code>{safe(observation.source_ref)}</code>")


def direct_result(operation: DirectCapitalOperation) -> CapitalCard:
    status = {
        DirectCapitalState.PREVIEW: "Нужен предпросмотр",
        DirectCapitalState.RESERVED: "Вывод зарезервирован",
        DirectCapitalState.REVIEW: "Нужна ручная сверка. Резерв сохранён",
        DirectCapitalState.POSTED: f"Движение капитала №{operation.movement_id} проведено",
        DirectCapitalState.CANCELLED: "Резерв отменён",
    }[operation.state]
    key = operation.id.hex
    keyboard = None
    if operation.state in (DirectCapitalState.RESERVED, DirectCapitalState.REVIEW):
        keyboard = keys((button("Подтвердить выдачу", CapitalAction.ISSUE, key),
                         button("Отмена или сверка", CapitalAction.CANCEL, key)))
    reason = f"\n{safe(operation.reason, 500)}" if operation.reason else ""
    command = operation.command
    text = (f"{status}\nОперация <code>{operation.id}</code>\n"
            f"{money(command.amount, command.currency)} · вкладчик №{command.owner_id}{reason}")
    return CapitalCard(text, keyboard)


def issue_preview(operation: DirectCapitalOperation, fact: CapitalDirectFact, note: str | None) -> str:
    command, funds = operation.command, operation.funds
    warning = fact.review_reason
    if not fact.observation.terms.matches(command):
        warning = "Факт отличается от заявки. Операция потребует сверки."
    lines = [direct_result(operation).text, fact_text(fact)]
    if warning or operation.state not in (DirectCapitalState.RESERVED, DirectCapitalState.REVIEW):
        lines.extend((
            f"Инвестсчёт: {money(funds.balance, command.currency)}",
            f"Резерв: {money(funds.reserved, command.currency)}",
        ))
    else:
        lines.extend((
            f"Инвестсчёт после подтверждённой выдачи: {_change(funds.balance, funds.balance - command.amount, command.currency)}",
            f"Резерв после выдачи: {_change(funds.reserved, funds.reserved - command.amount, command.currency)}",
        ))
    lines.append(f"Доступно: {money(funds.available, command.currency)}")
    if note:
        lines.append(f"Сверка: {safe(note, 500)}")
    if warning:
        lines.append(f"⚠️ {safe(warning, 500)}")
    return "\n".join(lines)


def _destination(destination: PayoutDestination, amount: Decimal, currency: CurrencyCode) -> str:
    binding, wallet = destination.binding, destination.wallet
    label = f"Вкладчик №{binding.owner_id}"
    if wallet is None:
        return f"{label} · {money(amount, currency)} · кошелёк недоступен"
    recipient = f"{label} · {safe(wallet.name)} · чат <code>{wallet.chat_id}</code>"
    if destination.account_id is None:
        return f"{recipient}\n{money(amount, currency)} · счёт недоступен"
    line = f"{recipient}\n{money(amount, currency, destination.precision)}"
    if destination.balance is not None:
        with localcontext(prec=40):
            after = destination.balance + amount
        line += f" · кошелёк: {_change(destination.balance, after, currency, destination.precision)}"
    return line


def fixed_preview(preview: FixedInterestPreview) -> str:
    draft = preview.draft
    currency = draft.payout_currency
    rate = (f"\nКурс за 1 USDT: {money(draft.manual_rub_rate, CurrencyCode('RUB'))}"
            if draft.manual_rub_rate is not None else "")
    return (
        f"<b>Фиксированные проценты · {draft.month.start:%m.%Y}</b>\n"
        f"Расчёт по {len(preview.basis.intervals)} интервалам за {draft.month.days} дн. · вклад в {draft.principal_currency}\n"
        f"По расчёту: {money(draft.calculated_amount, currency)}{rate}\n"
        f"На основной кошелёк:\n{_destination(preview.destination, draft.approved_amount, currency)}"
    )


def split_preview(preview: ProfitSplitPreview, report: ReportedProfit | None) -> str:
    draft, shares = preview.draft, preview.shares
    currency = draft.payout_currency
    warnings = {
        ProfitWarning.EXCEEDS_PROFIT: "Сумма распределения выше прибыли из отчёта.",
        ProfitWarning.REPORT_UNAVAILABLE: "Отчёт о прибыли не приложен.",
        ProfitWarning.REPORT_CURRENCY_MISMATCH: "Отчёт указан в другой валюте.",
    }
    warning = f"\n\n⚠️ {warnings[shares.warning]}" if shares.warning else ""
    source = f"\nОтчёт: {safe(report.reference, 300)} · {money(report.amount, report.currency)}" if report else ""
    odd_status = " · уже проведена" if preview.odd_posted else ""
    other_status = " · уже проведена" if preview.other_posted else ""
    return (
        f"<b>Доли 50/50 · {draft.month.start:%m.%Y}</b>\n"
        f"Всего на основные кошельки: {money(draft.approved_amount, currency)}{source}\n\n"
        f"{_destination(preview.odd_share_destination, shares.odd_share, currency)}{odd_status}\n\n"
        f"{_destination(preview.other_destination, shares.other_share, currency)}{other_status}{warning}"
    )


def correction_preview(preview: PayoutCorrectionPreview) -> str:
    wallet, command = preview.wallet, preview.command
    return (
        f"<b>Корректировка зачисления №{wallet.transaction_id}</b>\n"
        f"Основной кошелёк клиента №{wallet.client_id} · чат <code>{preview.chat_id}</code>\n"
        f"Изменение: {money(command.amount_delta, wallet.currency, preview.precision)}\n"
        f"Кошелёк: {_change(preview.balance_before, preview.balance_after, wallet.currency, preview.precision)}\n"
        f"Причина: {safe(command.reason, 500)}\n⚠️ {safe(preview.warning)}"
    )


def share_result(share: ProfitSharePosting, currency: CurrencyCode) -> str:
    status = "К выплате" if share.posted_at is None else "Проведено"
    tx = _transaction_label(share.wallet_transaction_id, personal=False)
    return f"Вкладчик №{share.owner_id} · {money(share.amount, currency)} · {status}{tx}"
