from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, ForceReply, Message

from db_asyncpg.ports.administration import ManagerRepositoryPort
from domain import DomainStateError, DomainValidationError
from domain.user_role import UserRole
from services.capital.direct_models import CancelDirectWithdrawal, ManualCapitalFact
from services.capital.models import (
    CapitalActor,
    CreateCapitalOwner,
    StatementAccessPreview,
    WalletBindingPreview,
)
from services.capital.payout_models import InterestTermsPreview
from services.capital.payout_posting_models import FixedPayoutPosting
from services.capital.transfer_models import CAPITAL_PREVIEW_LIFETIME, CapitalTransferKind
from telegram_adapters import capital_forms as forms
from telegram_adapters import capital_views as views
from telegram_adapters.auth import (
    require_manager_or_admin_callback,
    require_manager_or_admin_message,
)
from telegram_adapters.capital_forms import CapitalAction as Action
from telegram_adapters.capital_views import CapitalCard, button, confirm_card, keys, money, safe
from telegram_adapters.text_chunks import split_telegram_text

if TYPE_CHECKING:
    from app.container import CapitalServices

_LOCAL_LIMIT = 500
_TRANSFERS = {Action.WALLET_DEPOSIT, Action.WALLET_WITHDRAW, Action.DIRECT_DEPOSIT, Action.DIRECT_WITHDRAW}
_TRANSFER_FIELDS = "ID вкладчика | RUB или USDT | сумма | ГГГГ-ММ-ДД | курс за USDT или - | комментарий или -"
_PROMPTS = {
    Action.SEARCH: "Введите имя или часть имени вкладчика.",
    Action.CREATE: "Имя вкладчика | проценты или 50/50",
    Action.BIND_WALLET: "Введите ID действующего клиента, чей кошелёк нужно привязать.",
    Action.BIND_PERSONAL: "Введите проверенный Telegram user_id вкладчика либо «отозвать».",
    Action.SET_INTEREST: (
        "Процент в месяц | дата начала ГГГГ-ММ-ДД | валюта вклада | валюта выплаты\n"
        "Например, 2,5 | 2027-01-01 | RUB | RUB"
    ),
    Action.WALLET_DEPOSIT: f"Взнос через основной кошелёк\n{_TRANSFER_FIELDS}",
    Action.WALLET_WITHDRAW: f"Возврат через основной кошелёк\n{_TRANSFER_FIELDS}",
    Action.DIRECT_DEPOSIT: f"Прямой взнос\n{_TRANSFER_FIELDS} | ID подтверждённого факта прихода",
    Action.DIRECT_WITHDRAW: f"Прямой вывод с резервированием\n{_TRANSFER_FIELDS}",
    Action.RECORDED_FACT: "Источник (cash_settlement, cash_desk_move или payment_event) | ID записи",
    Action.MANUAL_FACT: "приход или выдача | RUB или USDT | сумма | ГГГГ-ММ-ДД | номер документа или хеш USDT | основание",
    Action.ISSUE: "UUID операции | ID факта выдачи | результат сверки или -",
    Action.CANCEL: "UUID операции | выдачи не было (да/нет) | платежа в исполнении нет (да/нет) | причина",
    Action.FIXED: "ID вкладчика | ГГГГ-ММ | валюта вклада | ручной курс или - | утверждённая сумма или -",
    Action.SPLIT: "ГГГГ-ММ | сумма к распределению\nС отчётом добавьте | валюта отчёта | прибыль | основание отчёта",
    Action.CORRECTION: "Номер исходной проводки кошелька | изменение суммы со знаком | причина",
}

_MENU_KEYBOARD = keys(
    (button("Вкладчики", Action.OWNERS), button("Добавить вкладчика", Action.CREATE)),
    (button("Внести", Action.DEPOSIT), button("Вернуть вклад", Action.WITHDRAW)),
    (button("Начисления", Action.PAYOUTS), button("История", Action.SEARCH)),
    (button("Прямые факты и выдачи", Action.FACTS),),
)


@dataclass(slots=True)
class _Prompt:
    action: Action
    key: str
    actor_id: int
    expires_at: datetime
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    used: bool = False


_LocalPayload = (
    CreateCapitalOwner | WalletBindingPreview | StatementAccessPreview | InterestTermsPreview | ManualCapitalFact
    | forms.DirectIssue | CancelDirectWithdrawal
)


@dataclass(slots=True)
class _LocalPreview:
    command: _LocalPayload
    actor_id: int
    expires_at: datetime
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    result: CapitalCard | None = None


class CapitalHandler:
    def __init__(
        self, capital: CapitalServices, managers: ManagerRepositoryPort, *, chat_id: int | None,
        admin_user_ids: Iterable[int], clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._capital = capital
        self._managers = managers
        self._chat_id = chat_id if chat_id and chat_id < 0 else None
        self._admins = frozenset(admin_user_ids)
        self._clock = clock or (lambda: datetime.now(UTC))
        self._prompts: OrderedDict[int, _Prompt] = OrderedDict()
        self._previews: OrderedDict[str, _LocalPreview] = OrderedDict()
        self.router = Router(name="capital")
        self.router.message.register(self._menu, Command("оборотка", ignore_case=True))
        self.router.message.register(self._personal, Command("выписка", ignore_case=True))
        self.router.callback_query.register(self._callback, forms.CapitalButton.filter())
        self.router.callback_query.register(self._unknown, F.data.startswith("capital:"))
        if self._chat_id is not None:
            self.router.message.register(self._reply, F.chat.id == self._chat_id, F.text, F.reply_to_message)
            self.router.message.register(self._ignore_message, F.chat.id == self._chat_id)
            self.router.callback_query.register(self._unknown, F.message.chat.id == self._chat_id)

    def _work_chat(self, message: Message) -> bool:
        return message.chat.id == self._chat_id and message.chat.type in ("group", "supergroup")

    def _actor(self, user_id: int) -> CapitalActor:
        return CapitalActor(telegram_user_id=user_id, role=UserRole.admin if user_id in self._admins else UserRole.manager)

    async def _message_actor(self, message: Message) -> CapitalActor | None:
        if not self._work_chat(message):
            await message.answer("Рабочее меню доступно в чате оборотки.")
            return None
        sender = message.from_user
        if sender is None or sender.is_bot or message.sender_chat is not None:
            await message.answer("Для действий в оборотке отправьте сообщение от своего имени.")
            return None
        if await require_manager_or_admin_message(
            self._managers, message, admin_chat_ids=(), admin_user_ids=self._admins,
        ):
            return self._actor(sender.id)
        return None

    async def _callback_actor(self, callback: CallbackQuery) -> CapitalActor | None:
        message = callback.message
        if not isinstance(message, Message) or not self._work_chat(message) or not _own_card(callback, message):
            await callback.answer("Откройте рабочее меню в чате оборотки.", show_alert=True)
            return None
        if callback.from_user.is_bot:
            await callback.answer("Нужен личный аккаунт сотрудника.", show_alert=True)
            return None
        if await require_manager_or_admin_callback(
            self._managers, callback, admin_chat_ids=(), admin_user_ids=self._admins,
        ):
            return self._actor(callback.from_user.id)
        return None

    async def _menu(self, message: Message) -> None:
        actor = await self._message_actor(message)
        if actor is None:
            return
        owners = await self._capital.statements.owner_balances(actor)
        chunks = split_telegram_text(views.work_menu_text(owners))
        for index, chunk in enumerate(chunks):
            await message.answer(
                chunk, parse_mode=None, protect_content=True,
                reply_markup=_MENU_KEYBOARD if index == len(chunks) - 1 else None,
            )

    async def _personal(self, message: Message) -> None:
        user = message.from_user
        if (user is None or user.is_bot or message.sender_chat is not None
                or message.chat.type != "private" or message.chat.id != user.id):
            await message.answer("Откройте личный чат с ботом и отправьте /выписка.")
            return
        try:
            statement = await self._capital.statements.personal(user.id)
        except DomainStateError as exc:
            await _send(message, CapitalCard(safe(str(exc))))
            return
        await _send(message, views.statement_card(statement, 0, personal=True))

    async def _personal_page(self, callback: CallbackQuery, page: int) -> None:
        message, user = callback.message, callback.from_user
        if (not isinstance(message, Message) or message.chat.type != "private"
                or message.chat.id != user.id or user.is_bot or not _own_card(callback, message)):
            await callback.answer("Выписка доступна только в личном чате с ботом.", show_alert=True)
            return
        try:
            statement = await self._capital.statements.personal(user.id)
        except DomainStateError as exc:
            await callback.answer(str(exc), show_alert=True)
            return
        await callback.answer()
        await _send(message, views.statement_card(statement, page, personal=True))

    async def _callback(self, callback: CallbackQuery, callback_data: forms.CapitalButton) -> None:
        action, key = callback_data.action, callback_data.key
        if action is Action.PERSONAL:
            await self._personal_page(callback, callback_data.page)
            return
        actor = await self._callback_actor(callback)
        message = callback.message
        if actor is None or not isinstance(message, Message):
            return
        await callback.answer()
        try:
            if action in _PROMPTS:
                await self._open_prompt(message, callback.from_user.id, action, key)
                return
            result = await self._work_action(actor, callback.from_user.id, callback_data)
        except (DomainStateError, DomainValidationError) as exc:
            result = CapitalCard(safe(str(exc), 500))
        await _send(message, result)

    async def _work_action(
        self, actor: CapitalActor, actor_id: int, data: forms.CapitalButton,
    ) -> CapitalCard:
        action, key = data.action, data.key
        if action in (Action.DEPOSIT, Action.WITHDRAW):
            deposit = action is Action.DEPOSIT
            return CapitalCard("Выберите маршрут.", keys(
                (button("Через основной кошелёк", Action.WALLET_DEPOSIT if deposit else Action.WALLET_WITHDRAW),),
                (button("Прямой приход" if deposit else "Прямая выдача",
                        Action.DIRECT_DEPOSIT if deposit else Action.DIRECT_WITHDRAW),),
            ))
        if action is Action.PAYOUTS:
            return CapitalCard("Выберите начисление.", keys(
                (button("Фиксированные проценты", Action.FIXED), button("Доли 50/50", Action.SPLIT)),
                (button("Корректировка выплаты", Action.CORRECTION),),
            ))
        if action is Action.FACTS:
            return CapitalCard("Прямые факты и выдачи", keys(
                (button("Факт из журнала", Action.RECORDED_FACT), button("Подтвердить внешний факт", Action.MANUAL_FACT)),
                (button("Подтвердить выдачу", Action.ISSUE), button("Отмена или сверка", Action.CANCEL)),
            ))
        if action is Action.OWNERS:
            return views.owners_card(await self._capital.owners.list_owners(actor), data.page)
        if action is Action.OWNER:
            return views.owner_card(await self._capital.owners.get(actor, owner_id=forms.record_id(key)))
        if action is Action.HISTORY:
            statement = await self._capital.statements.work(actor, owner_id=forms.record_id(key))
            return views.statement_card(statement, data.page, personal=False)
        if action is Action.LOCAL_CONFIRM:
            return await self._local_result(actor, actor_id, key)
        if action is Action.WALLET_CONFIRM:
            result = await self._capital.transfers.confirm(actor, preview_id=forms.operation_id(key))
            return CapitalCard(f"Движение капитала №{result.posting.movement_id} · проводка кошелька №{result.posting.wallet_transaction_id}")
        if action is Action.DIRECT_CONFIRM:
            result_direct = await self._capital.direct_transfers.confirm(actor, operation_id=forms.operation_id(key))
            return views.direct_result(result_direct)
        if action in (Action.FIXED_APPROVE, Action.SPLIT_APPROVE):
            service = self._capital.fixed_interest if action is Action.FIXED_APPROVE else self._capital.profit_split
            approved = await service.approve(actor, preview_id=forms.operation_id(key))
            return confirm_card(
                f"Согласовано за {approved.month.start:%m.%Y}: {money(approved.approved_amount, approved.payout_currency)}",
                Action.PAYOUT_CONFIRM, approved.id.hex, label="Провести зачисление",
            )
        if action is Action.PAYOUT_CONFIRM:
            posted = await self._capital.payout_posting.confirm(actor, preview_id=forms.operation_id(key))
            if isinstance(posted, FixedPayoutPosting):
                tx = f" · проводка №{posted.wallet_transaction_id}" if posted.wallet_transaction_id is not None else ""
                return CapitalCard(f"Выплата №{posted.payout_id}: {money(posted.amount, posted.currency)}{tx}")
            text = (f"Распределение за {posted.month.start:%m.%Y}\n{views.share_result(posted.odd, posted.currency)}"
                    f"\n{views.share_result(posted.other, posted.currency)}")
            if posted.odd.posted_at is None or posted.other.posted_at is None:
                return confirm_card(text, Action.PAYOUT_CONFIRM, key, label="Повторить проведение доли")
            return CapitalCard(text)
        if action is Action.CORRECTION_CONFIRM:
            correction = await self._capital.payout_corrections.confirm(actor, preview_id=forms.operation_id(key))
            return CapitalCard(f"Корректировка проведена · проводка №{correction.wallet_transaction_id}")
        raise DomainValidationError("Откройте актуальное меню командой /оборотка.")

    async def _open_prompt(self, message: Message, actor_id: int, action: Action, key: str) -> None:
        prompt = _PROMPTS[action]
        if key and action in (Action.ISSUE, Action.CANCEL):
            prompt = prompt.split(" | ", 1)[1]
        sent = await message.answer(
            f"{safe(prompt, 500)}\n\nОтветьте на это сообщение.",
            parse_mode="HTML", protect_content=True, reply_markup=ForceReply(),
        )
        self._prompts[sent.message_id] = _Prompt(action, key, actor_id, self._clock() + CAPITAL_PREVIEW_LIFETIME)
        while len(self._prompts) > _LOCAL_LIMIT:
            self._prompts.popitem(last=False)

    async def _reply(self, message: Message) -> None:
        reply = message.reply_to_message
        if (reply is None or reply.from_user is None or message.bot is None
                or reply.from_user.id != message.bot.id or reply.forward_origin is not None
                or not message.text or message.text.startswith("/")):
            return
        prompt = self._prompts.get(reply.message_id)
        if prompt is None:
            return
        actor = await self._message_actor(message)
        if actor is None:
            return
        if actor.telegram_user_id != prompt.actor_id:
            await _send(message, CapitalCard("Этот запрос открыл другой сотрудник. Откройте своё меню."))
            return
        async with prompt.lock:
            if prompt.used or self._clock() >= prompt.expires_at:
                await _send(message, CapitalCard("Запрос завершён или истёк. Откройте новый в /оборотка."))
                return
            try:
                card = await self._form(actor, prompt, message.text.strip())
            except (DomainStateError, DomainValidationError) as exc:
                await _send(message, CapitalCard(f"{safe(str(exc), 500)}\nОтветьте на исходную подсказку ещё раз."))
                return
            prompt.used = True
        await _send(message, card)

    async def _form(self, actor: CapitalActor, prompt: _Prompt, text: str) -> CapitalCard:
        action, key = prompt.action, prompt.key
        if action is Action.SEARCH:
            matches = await self._capital.owners.search(actor, text)
            active = [owner for owner in matches if owner.is_active]
            if not active:
                return CapitalCard("Действующие вкладчики по этому имени не найдены.")
            markup = keys(*[(button(f"№{owner.owner_id} · {owner.name[:55]}", Action.OWNER, str(owner.owner_id)),)
                            for owner in active[:12]])
            return CapitalCard("Выберите вкладчика." if len(active) <= 12 else "Первые 12 совпадений. Уточните имя для поиска.", markup)
        if action is Action.CREATE:
            create = forms.new_owner(text)
            matches = await self._capital.owners.search(actor, create.name)
            similar = "\n".join(f"№{owner.owner_id} · {safe(owner.name, 80)}" for owner in matches[:5])
            body = f"Новый вкладчик: <b>{safe(create.name)}</b>\n{views.PAYOUT_LABELS[create.payout_kind]}"
            if similar:
                body += f"\n\nПохожие карточки:\n{similar}"
            return self._prepare_local(prompt.actor_id, create, body, label="Создать вкладчика")
        if action is Action.BIND_WALLET:
            binding = await self._capital.wallets.preview(actor, owner_id=forms.record_id(key), client_id=forms.record_id(text))
            target = binding.target
            previous = binding.current.client_id or "—"
            body = (f"Основной кошелёк вкладчика №{binding.current.owner_id}\nБыло: {previous}\n"
                    f"Получатель: {safe(target.name)} · клиент №{target.client_id} · чат <code>{target.chat_id}</code>")
            return self._prepare_local(prompt.actor_id, binding, body)
        if action is Action.BIND_PERSONAL:
            user_id = None if text.lower() == "отозвать" else forms.record_id(text)
            access = await self._capital.statement_access.preview(actor, owner_id=forms.record_id(key), telegram_user_id=user_id)
            body = (f"Личная выписка вкладчика №{access.current.owner_id}\n"
                    f"Было: {access.current.telegram_user_id or '—'}\nTelegram user_id: {user_id or 'отозвать доступ'}")
            return self._prepare_local(prompt.actor_id, access, body)
        if action is Action.SET_INTEREST:
            terms = await self._capital.interest_settings.preview(actor, forms.interest_settings(forms.record_id(key), text))
            return self._prepare_local(prompt.actor_id, terms, views.interest_terms_preview(terms), label="Сохранить ставку")
        if action in _TRANSFERS:
            return await self._transfer_form(actor, action, text)
        if action is Action.FIXED:
            fixed = await self._capital.fixed_interest.preview(actor, forms.fixed_interest(text))
            return confirm_card(views.fixed_preview(fixed), Action.FIXED_APPROVE, fixed.draft.id.hex, label="Согласовать")
        if action is Action.SPLIT:
            command = forms.split(text)
            split = await self._capital.profit_split.preview(actor, command)
            return confirm_card(
                views.split_preview(split, command.report), Action.SPLIT_APPROVE, split.draft.id.hex, label="Согласовать",
            )
        if action is Action.CORRECTION:
            correction = await self._capital.payout_corrections.preview(actor, forms.correction(text))
            return confirm_card(views.correction_preview(correction), Action.CORRECTION_CONFIRM, correction.id.hex)
        return await self._direct_form(actor, prompt, f"{key} | {text}" if key else text)

    async def _transfer_form(self, actor: CapitalActor, action: Action, text: str) -> CapitalCard:
        kind = (CapitalTransferKind.DEPOSIT if action in (Action.WALLET_DEPOSIT, Action.DIRECT_DEPOSIT)
                else CapitalTransferKind.WITHDRAWAL)
        command, fact = forms.transfer(text, kind, direct_fact=action is Action.DIRECT_DEPOSIT)
        owner = await self._capital.owners.get(actor, owner_id=command.owner_id)
        if action in (Action.WALLET_DEPOSIT, Action.WALLET_WITHDRAW):
            wallet = await self._capital.transfers.preview(actor, command)
            return confirm_card(views.wallet_transfer(wallet, owner), Action.WALLET_CONFIRM, wallet.id.hex)
        direct = await self._capital.direct_transfers.preview(actor, command, fact_ref=fact)
        label = "Зарезервировать" if action is Action.DIRECT_WITHDRAW else "Подтвердить взнос"
        return confirm_card(views.direct_transfer(direct, owner), Action.DIRECT_CONFIRM, direct.id.hex, label=label)

    async def _direct_form(self, actor: CapitalActor, prompt: _Prompt, text: str) -> CapitalCard:
        action = prompt.action
        if action is Action.RECORDED_FACT:
            fact = await self._capital.direct_facts.register_recorded(actor, forms.recorded_fact(text))
            return CapitalCard(views.fact_text(fact))
        if action is Action.MANUAL_FACT:
            external = forms.manual_fact(text)
            observation = external.observation()
            body = (f"<b>Внешний факт</b> · {money(external.terms.amount, external.terms.currency)}\n"
                    f"Дата: {external.terms.occurred_on:%d.%m.%Y}\nФакт <code>{safe(observation.source_ref)}</code>\n"
                    f"Основание: {safe(external.evidence, 500)}\n"
                    "Подтвердите, что факт произошёл и ещё не учтён в кошельке или в журнале.")
            return self._prepare_local(prompt.actor_id, external, body)

        if action is Action.ISSUE:
            issue = forms.issue(text)
            operation = await self._capital.direct_transfers.get(actor, operation_id=issue.operation_id)
            fact = await self._capital.direct_facts.get(actor, source_ref=issue.source_ref)
            return self._prepare_local(
                prompt.actor_id, issue, views.issue_preview(operation, fact, issue.review_note), label="Подтвердить факт выдачи",
            )
        cancellation = forms.cancel(text)
        operation = await self._capital.direct_transfers.get(actor, operation_id=cancellation.operation_id)
        effect = ("Резерв будет снят." if cancellation.no_issuance_confirmed and cancellation.no_payment_in_progress_confirmed
                  else "Резерв сохранится до ручной сверки.")
        reserved = money(operation.funds.reserved, operation.command.currency)
        return self._prepare_local(
            prompt.actor_id, cancellation,
            f"{views.direct_result(operation).text}\nТекущий резерв: {reserved}\n{effect}\nПричина: {safe(cancellation.reason, 500)}",
        )

    def _prepare_local(self, actor_id: int, command: _LocalPayload, text: str, *, label: str = "Подтвердить") -> CapitalCard:
        key = uuid4().hex
        self._previews[key] = _LocalPreview(command, actor_id, self._clock() + CAPITAL_PREVIEW_LIFETIME)
        while len(self._previews) > _LOCAL_LIMIT:
            self._previews.popitem(last=False)
        return confirm_card(text, Action.LOCAL_CONFIRM, key, label=label)

    async def _local_result(self, actor: CapitalActor, actor_id: int, key: str) -> CapitalCard:
        draft = self._previews.get(key)
        if draft is None:
            raise DomainStateError("Предпросмотр недоступен. Создайте новый.")
        if actor_id != draft.actor_id:
            raise DomainStateError("Предпросмотр создан другим сотрудником.")
        async with draft.lock:
            if draft.result is not None:
                return draft.result
            if self._clock() >= draft.expires_at:
                raise DomainStateError("Срок предпросмотра истёк. Создайте новый.")
            command = draft.command
            if isinstance(command, CreateCapitalOwner):
                result = views.owner_card(await self._capital.owners.create(actor, command))
            elif isinstance(command, WalletBindingPreview):
                binding = await self._capital.wallets.confirm(actor, command)
                result = CapitalCard(f"Основной кошелёк вкладчика №{binding.owner_id} привязан · клиент №{binding.client_id}")
            elif isinstance(command, StatementAccessPreview):
                access = await self._capital.statement_access.confirm(actor, command)
                status = "подтверждён" if access.telegram_user_id is not None else "отозван"
                result = CapitalCard(f"Доступ к личной выписке вкладчика №{access.owner_id} {status}.")
            elif isinstance(command, InterestTermsPreview):
                terms = await self._capital.interest_settings.confirm(actor, command)
                result = CapitalCard(f"Условия фиксированных процентов для вкладчика №{command.owner.owner_id} сохранены · версия №{terms.id}.")
            elif isinstance(command, ManualCapitalFact):
                result = CapitalCard(views.fact_text(await self._capital.direct_facts.register_manual(actor, command)))
            elif isinstance(command, forms.DirectIssue):
                operation = await self._capital.direct_transfers.confirm_issue(
                    actor, operation_id=command.operation_id, fact_ref=command.source_ref, review_note=command.review_note,
                )
                result = views.direct_result(operation)
            else:
                result = views.direct_result(await self._capital.direct_transfers.cancel(actor, command))
            draft.result = result
            return result

    @staticmethod
    async def _unknown(callback: CallbackQuery) -> None:
        await callback.answer("Кнопка недоступна в этом чате.", show_alert=True)

    @staticmethod
    async def _ignore_message(message: Message) -> None:
        pass


def _own_card(callback: CallbackQuery, message: Message) -> bool:
    return (callback.bot is not None and message.from_user is not None
            and message.from_user.id == callback.bot.id and message.forward_origin is None)


async def _send(message: Message, card: CapitalCard) -> None:
    await message.answer(card.text, parse_mode="HTML", protect_content=True, reply_markup=card.keyboard)
