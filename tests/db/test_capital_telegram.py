from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal
from itertools import count

import asyncpg
import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher, Router
from aiogram.methods import AnswerCallbackQuery, SendMessage, TelegramMethod
from aiogram.types import (
    CallbackQuery,
    Chat,
    InlineKeyboardMarkup,
    Message,
    MessageOriginUser,
    Update,
    User,
)

from app import setup_handlers as handler_setup
from app.container import ApplicationContainer
from db_asyncpg.repositories.clients import ClientsRepo
from db_asyncpg.repositories.managers import ManagersRepo
from services.capital.models import CreateCapitalOwner, PayoutKind
from telegram_adapters.capital_forms import CapitalAction, CapitalButton
from tests.db.test_capital_payout_postings import _approve_split_settings
from tests.db.test_capital_payout_previews import (
    MANAGER,
    _approve_rules,
    _approve_terms,
    _fixed_owner,
)
from tests.fakes import FakeMessenger
from tests.unit.test_application_container import _config

WORK = -100700
OTHER = -100701
MANAGER_ID = 115
ADMIN_ID = 116
MEMBER = 117
BOT = User(id=123456, is_bot=True, first_name="Synthetic bot")
STAMP = datetime(2024, 3, 5, tzinfo=UTC)


def _chat(chat_id: int) -> Chat:
    return Chat(id=chat_id, type="private" if chat_id > 0 else "supergroup", title="Synthetic chat")


def _user(user_id: int) -> User:
    return User(id=user_id, is_bot=False, first_name="Synthetic user")


class Telegram:
    def __init__(self, bot: Bot, dispatcher: Dispatcher, container: ApplicationContainer) -> None:
        self.bot = bot
        self.dispatcher = dispatcher
        self.container = container
        self.ids = count(100)
        self.sent: list[Message] = []
        self.requests: list[SendMessage] = []
        self.answers: list[AnswerCallbackQuery] = []

    async def request(self, bot: Bot, method: TelegramMethod[object], timeout: int | None = None) -> Message | bool:
        if isinstance(method, AnswerCallbackQuery):
            self.answers.append(method)
            return True
        assert isinstance(method, SendMessage)
        assert isinstance(method.chat_id, int)
        message = Message(
            message_id=next(self.ids), date=STAMP, chat=_chat(method.chat_id), from_user=BOT, text=method.text,
            reply_markup=method.reply_markup if isinstance(method.reply_markup, InlineKeyboardMarkup) else None,
        )
        self.requests.append(method)
        self.sent.append(message)
        return message

    async def write(
        self, text: str, *, user: int = MANAGER_ID, chat: int = WORK, reply: Message | None = None,
        anonymous: bool = False,
    ) -> Message | None:
        before = len(self.sent)
        await self.dispatcher.feed_update(self.bot, Update(
            update_id=next(self.ids),
            message=Message(message_id=next(self.ids), date=STAMP, chat=_chat(chat), from_user=_user(user),
                            text=text, reply_to_message=reply, sender_chat=_chat(chat) if anonymous else None),
        ))
        return self.sent[-1] if len(self.sent) > before else None

    async def click(
        self, message: Message, label: str, *, user: int = MANAGER_ID, chat: int | None = None, forwarded: bool = False,
    ) -> Message | None:
        assert message.reply_markup is not None
        data = next(button.callback_data for row in message.reply_markup.inline_keyboard for button in row if button.text == label)
        assert data is not None
        target = message
        if forwarded:
            target = message.model_copy(update={"forward_origin": MessageOriginUser(
                type="user", date=STAMP, sender_user=BOT,
            )})
        if chat is not None:
            target = target.model_copy(update={"chat": _chat(chat)})
        return await self.callback(target, data, user=user)

    async def callback(self, message: Message, data: str, *, user: int) -> Message | None:
        before = len(self.sent)
        await self.dispatcher.feed_update(self.bot, Update(
            update_id=next(self.ids),
            callback_query=CallbackQuery(id=str(next(self.ids)), from_user=_user(user),
                                         chat_instance="synthetic", message=message, data=data),
        ))
        return self.sent[-1] if len(self.sent) > before else None

    async def form(self, menu: Message, label: str, text: str) -> Message:
        prompt = await self.click(menu, label)
        assert prompt is not None
        card = await self.write(text, reply=prompt)
        assert card is not None
        return card


@pytest_asyncio.fixture
async def telegram(pool: asyncpg.Pool, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest):
    chat_id = getattr(request, "param", WORK)
    config = replace(_config(), capital_chat_id=chat_id, admin_chat_id=WORK, admin_ids=[ADMIN_ID])
    container = ApplicationContainer.build(config, pool, messenger=FakeMessenger())
    dispatcher = Dispatcher()
    async with Bot(config.bot_token).context() as bot:
        telegram = Telegram(bot, dispatcher, container)
        monkeypatch.setattr(bot.session, "make_request", telegram.request)
        monkeypatch.setattr(handler_setup, "debug_router", Router(name="test-debug"))
        handler_setup.setup_handlers(dp=dispatcher, bot=bot, container=container)
        await ManagersRepo(pool).add_manager(MANAGER_ID)
        yield telegram


async def test_work_room_requires_named_staff_and_does_not_run_onboarding_or_wallet_commands(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    manager = await telegram.write("/оборотка")
    admin = await telegram.write("/оборотка", user=ADMIN_ID)
    assert manager.text == admin.text == "Оборотка\n\nВкладчиков пока нет."
    assert (await telegram.write("/оборотка", user=MEMBER)).text.endswith("админов.")
    assert (await telegram.write("/оборотка", chat=OTHER, user=ADMIN_ID)).text.endswith("чате оборотки.")
    assert (await telegram.write("/оборотка", chat=ADMIN_ID, user=ADMIN_ID)).text.endswith("чате оборотки.")
    assert (await telegram.write("/оборотка", anonymous=True)).text.endswith("своего имени.")
    assert await telegram.click(manager, "Вкладчики", user=MEMBER) is None
    assert telegram.answers[-1].show_alert is True
    assert await telegram.click(manager, "Вкладчики", user=ADMIN_ID, chat=OTHER) is None
    assert await telegram.click(manager, "Вкладчики", forwarded=True) is None
    await ManagersRepo(pool).remove_manager(MANAGER_ID)
    assert await telegram.click(manager, "Вкладчики") is None
    for command in ("/start", "/дай", "/руб 100", "/юсдт 100", "/перевод 10 RUB"):
        assert await telegram.write(command, user=ADMIN_ID) is None
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM clients WHERE chat_id=$1", WORK) == 0
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 0


async def test_work_menu_shows_current_capital_by_owner_and_currency(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    async with pool.acquire() as con:
        primary = await con.fetchval("INSERT INTO capital_owners (name) VALUES ('Бета <&>') RETURNING id")
        empty = await con.fetchval("INSERT INTO capital_owners (name) VALUES ('Альфа') RETURNING id")
        archive = await con.fetchval(
            "INSERT INTO capital_owners (name, is_active) VALUES ('Архив', FALSE) RETURNING id"
        )
        await con.execute(
            "INSERT INTO capital_moves (owner_id, amount) VALUES ($1, 1500.25), ($1, -500), ($2, 20)",
            primary, archive,
        )
        await con.execute(
            """
            INSERT INTO capital_moves
                (owner_id, amount, currency_code, kind, manual_rub_rate, source_ref, idempotency_key)
            VALUES ($1, 12.123456, 'USDT', 'deposit', 85, 'test:menu:usdt', 'test:menu:usdt')
            """,
            primary,
        )

    menu = await telegram.write("/оборотка")
    assert menu is not None
    assert menu.text == (
        f"Оборотка\n\n№{empty} · Альфа — 0\n"
        f"№{primary} · Бета <&> — 1’000.25 RUB · 12.123456 USDT\n"
        f"№{archive} · Архив (неактивен) — 20 RUB"
    )
    assert telegram.requests[-1].parse_mode is None
    assert telegram.requests[-1].protect_content is True
    directory = await telegram.click(menu, "Вкладчики")
    assert directory is not None and "Вкладчики" in directory.text

    async with pool.acquire() as con:
        await con.execute("INSERT INTO capital_moves (owner_id, amount) VALUES ($1, 50)", primary)
    refreshed = await telegram.write("/оборотка")
    assert refreshed is not None and "1’050.25 RUB · 12.123456 USDT" in refreshed.text


async def test_work_menu_splits_long_lists_and_puts_buttons_after_the_last_owner(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO capital_owners (name)
            SELECT 'Вкладчик ' || LPAD(n::text, 2, '0') || ' ' || REPEAT('💠', 120)
            FROM generate_series(1, 24) AS n
            """
        )
    menu = await telegram.write("/оборотка")
    assert menu is not None and menu.reply_markup is not None
    assert len(telegram.requests) == 2
    assert telegram.requests[0].reply_markup is None
    assert all(request.protect_content and request.parse_mode is None for request in telegram.requests)
    assert all(len(request.text.encode("utf-16-le")) // 2 <= 4096 for request in telegram.requests)
    text = "".join(request.text for request in telegram.requests)
    assert all(f"Вкладчик {number:02d}" in text for number in range(1, 25))
    assert menu.text.endswith(" — 0")


async def test_owners_button_lists_all_owners_and_opens_active_cards(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    menu = await telegram.write("/оборотка")
    assert menu is not None
    empty = await telegram.click(menu, "Вкладчики")
    assert empty is not None and empty.text == "Вкладчиков пока нет."

    async with pool.acquire() as con:
        await con.execute(
            """
            INSERT INTO capital_owners (name)
            SELECT 'Вкладчик ' || LPAD(n::text, 2, '0') FROM generate_series(13, 1, -1) AS n
            """
        )
        await con.execute(
            "INSERT INTO capital_owners (name, is_active) VALUES ('Архив <&>', FALSE)"
        )

    first = await telegram.click(menu, "Вкладчики")
    assert first is not None and first.reply_markup is not None
    assert "Страница 1 из 2" in first.text
    assert telegram.requests[-1].protect_content is True
    labels = [row[0].text for row in first.reply_markup.inline_keyboard]
    assert [label.split(" · ")[-1] for label in labels[:-1]] == [
        f"Вкладчик {number:02d}" for number in range(1, 13)
    ]
    assert labels[-1] == "Дальше"
    assert await telegram.click(first, "Дальше", user=MEMBER) is None

    second = await telegram.click(first, "Дальше")
    assert second is not None and second.reply_markup is not None
    assert "Страница 2 из 2" in second.text
    assert "<b>Неактивные</b>" in second.text and "Архив &lt;&amp;&gt;" in second.text
    label = second.reply_markup.inline_keyboard[0][0].text
    assert label.endswith(" · Вкладчик 13")
    card = await telegram.click(second, label)
    assert card is not None and "<b>Вкладчик 13</b>" in card.text
    assert any(
        button.text == "Основной кошелёк"
        for row in card.reply_markup.inline_keyboard for button in row
    )
    previous = await telegram.click(second, "Назад")
    assert previous is not None and previous.reply_markup == first.reply_markup

    history = await telegram.form(menu, "История", "Вкладчик 13")
    assert history.text == "Выберите вкладчика."


@pytest.mark.parametrize("telegram", [None], indirect=True)
async def test_missing_work_chat_disables_capital_without_intercepting_other_commands(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    result = await telegram.write("/оборотка", chat=OTHER)
    assert result is not None and result.text == "Рабочее меню доступно в чате оборотки."
    assert (await telegram.write("/start", chat=OTHER)).text.startswith("👋")
    assert "Клавиатура включена" in (await telegram.write("/кнопки", chat=OTHER)).text
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM clients WHERE chat_id=$1", OTHER) == 1


async def test_wallet_preview_enforces_expiry_actor_and_idempotency_through_callbacks(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    owner, client = await _fixed_owner(pool)
    async with pool.acquire() as con:
        await con.execute("UPDATE client_accounts SET balance=100 WHERE client_id=$1 AND currency_code='RUB'", client)
    menu = await telegram.write("/оборотка")
    routes = await telegram.click(menu, "Внести")
    terms = f"{owner} | RUB | 30 | 2024-02-01 | - | <b>synthetic</b>"
    expired = await telegram.form(routes, "Через основной кошелёк", terms)
    assert "100.00 RUB → 70.00 RUB" in expired.text
    assert "&lt;b&gt;synthetic&lt;/b&gt;" in expired.text
    async with pool.acquire() as con:
        await con.execute("UPDATE capital_wallet_transfer_previews SET expires_at=now()-INTERVAL '1 second'")
    assert "истёк" in (await telegram.click(expired, "Подтвердить")).text

    fresh = await telegram.form(routes, "Через основной кошелёк", terms)
    denied = await telegram.click(fresh, "Подтвердить", user=ADMIN_ID)
    assert "другим сотрудником" in denied.text
    assert await telegram.click(fresh, "Подтвердить", chat=OTHER, forwarded=True) is None
    result = await telegram.click(fresh, "Подтвердить")
    replay = await telegram.click(fresh, "Подтвердить")
    assert "Движение капитала №" in result.text and result.text == replay.text
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM capital_moves WHERE owner_id=$1", owner) == 1
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 1


async def test_owner_bindings_and_private_statement_use_only_the_confirmed_user(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    menu = await telegram.write("/оборотка")
    create = await telegram.form(menu, "Добавить вкладчика", "Synthetic <&> | проценты")
    card = await telegram.click(create, "Создать вкладчика")
    assert "Synthetic &lt;&amp;&gt;" in card.text
    client = await ClientsRepo(pool).ensure_client(-72001, "Synthetic <wallet>")
    binding = await telegram.form(card, "Основной кошелёк", str(client))
    assert "Synthetic &lt;wallet&gt;" in binding.text and "-72001" in binding.text
    await telegram.click(binding, "Подтвердить")
    personal = await telegram.form(card, "Доступ к личной выписке", "9001")
    await telegram.click(personal, "Подтвердить")
    other_owner, _ = await _fixed_owner(pool)
    async with pool.acquire() as con:
        owner_id = await con.fetchval("SELECT id FROM capital_owners WHERE main_wallet_client_id=$1", client)
        await con.execute(
            "INSERT INTO capital_moves(owner_id, amount, move_at) "
            "SELECT $1::bigint, 10, DATE '2024-02-01' FROM generate_series(1,9) "
            "UNION ALL SELECT $2::bigint, 76543, DATE '2024-02-01'",
            owner_id, other_owner,
        )

    result = await telegram.write("/выписка", user=9001, chat=9001)
    assert "Личная выписка" in result.text and "90 RUB" in result.text
    assert "76543" not in result.text and "Synthetic &lt;wallet&gt;" not in result.text
    assert telegram.requests[-1].protect_content is True
    assert "Страница 2 из 2" in (await telegram.click(result, "Дальше", user=9001)).text
    assert await telegram.click(result, "Дальше", user=9002, chat=9002, forwarded=True) is None
    forged = CapitalButton(action=CapitalAction.PERSONAL, key=str(other_owner), page=0).pack()
    result = await telegram.callback(result, forged, user=9001)
    assert "90 RUB" in result.text and "76’543" not in result.text
    assert (await telegram.write("/выписка", user=9002, chat=9002)).text == "Личная выписка недоступна."
    assert "Откройте личный чат" in (await telegram.write("/выписка", user=9001)).text
    revoked = await telegram.form(card, "Доступ к личной выписке", "отозвать")
    await telegram.click(revoked, "Подтвердить")
    assert await telegram.click(result, "Дальше", user=9001) is None
    assert telegram.answers[-1].text == "Личная выписка недоступна."


async def test_configure_interest_from_existing_owner_card_without_paying(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    async with pool.acquire() as con:
        owner_id = await con.fetchval(
            "INSERT INTO capital_owners (name, monthly_rate) VALUES ('Вкладчик <&>', 0.02) RETURNING id"
        )
    menu = await telegram.write("/оборотка")
    directory = await telegram.click(menu, "Вкладчики")
    card = await telegram.click(directory, f"№{owner_id} · Вкладчик <&>")
    preview = await telegram.form(card, "Настроить процент", "2,5% | 2027-01-01 | RUB | USDT")
    assert "Вкладчик &lt;&amp;&gt;" in preview.text
    assert "2.5% в месяц" in preview.text and "01.01.2027" in preview.text
    assert "Валюта вклада: RUB" in preview.text and "Валюта выплаты: USDT" in preview.text
    assert (await telegram.click(preview, "Сохранить ставку", user=ADMIN_ID)).text.endswith("сотрудником.")
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT COUNT(*) FROM capital_interest_terms") == 0
        assert await con.fetchval("SELECT payout_kind FROM capital_owners WHERE id=$1", owner_id) is None

    saved = await telegram.click(preview, "Сохранить ставку")
    replay = await telegram.click(preview, "Сохранить ставку")
    assert saved.text == replay.text and "сохранены" in saved.text

    amendment = await telegram.form(card, "Настроить процент", "3 | 2027-01-15 | RUB | USDT")
    assert "Условия на эту дату до изменения: 2.5% в месяц · выплата USDT" in amendment.text
    assert "сохранены" in (await telegram.click(amendment, "Сохранить ставку")).text
    async with pool.acquire() as con:
        records = await con.fetch(
            """
            SELECT owner_id, principal_currency_code, effective_from, monthly_rate,
                   rate_unit, payout_currency_code, approved_by_tg_user_id
            FROM capital_interest_terms ORDER BY id
            """
        )
        assert [tuple(row) for row in records] == [
            (owner_id, "RUB", date(2027, 1, 1), Decimal("2.5"), "monthly_percent", "USDT", MANAGER_ID),
            (owner_id, "RUB", date(2027, 1, 15), Decimal("3"), "monthly_percent", "USDT", MANAGER_ID),
        ]
        owner = await con.fetchrow("SELECT payout_kind, monthly_rate FROM capital_owners WHERE id=$1", owner_id)
        assert tuple(owner) == ("fixed_interest", Decimal("0.02"))
        for table in ("transactions", "capital_moves", "capital_payouts", "tg_outbox"):
            assert await con.fetchval(f"SELECT COUNT(*) FROM {table}") == 0


async def test_direct_deposit_reservation_and_issue_use_existing_capital_facts(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    owner, _ = await _fixed_owner(pool)
    menu = await telegram.write("/оборотка")
    facts = await telegram.click(menu, "Прямые факты и выдачи")
    external = await telegram.form(facts, "Подтвердить внешний факт", "приход | RUB | 100 | 2024-02-01 | receipt-70 | <receipt>")
    assert "&lt;receipt&gt;" in external.text
    assert "manual_cash:receipt-70" in (await telegram.click(external, "Подтвердить")).text
    routes = await telegram.click(menu, "Внести")
    deposit = await telegram.form(routes, "Прямой приход", f"{owner} | RUB | 100 | 2024-02-01 | - | - | manual_cash:receipt-70")
    assert "0 RUB → 100 RUB" in deposit.text
    assert "проведено" in (await telegram.click(deposit, "Подтвердить взнос")).text
    routes = await telegram.click(menu, "Вернуть вклад")
    withdrawal = await telegram.form(routes, "Прямая выдача", f"{owner} | RUB | 40 | 2024-02-02 | - | -")
    assert "Резерв: 0 RUB → 40 RUB" in withdrawal.text
    reserved = await telegram.click(withdrawal, "Зарезервировать")
    assert "зарезервирован" in reserved.text
    external = await telegram.form(facts, "Подтвердить внешний факт", "выдача | RUB | 40 | 2024-02-02 | issue-70 | test receipt")
    await telegram.click(external, "Подтвердить")
    issue = await telegram.form(reserved, "Подтвердить выдачу", "manual_cash:issue-70 | -")
    assert "Доступно: 60 RUB" in issue.text
    first = await telegram.click(issue, "Подтвердить факт выдачи")
    assert "проведено" in first.text
    assert (await telegram.click(issue, "Подтвердить факт выдачи")).text == first.text
    async with pool.acquire() as con:
        assert await con.fetchval("SELECT SUM(amount) FROM capital_moves WHERE owner_id=$1", owner) == Decimal(60)
        assert await con.fetchval("SELECT COUNT(*) FROM transactions") == 0


async def test_payouts_and_corrections_are_visible_only_in_the_right_statement(
    pool: asyncpg.Pool, telegram: Telegram,
) -> None:
    fixed_owner, client = await _fixed_owner(pool)
    owners = telegram.container.capital.owners
    odd = await owners.create(MANAGER, CreateCapitalOwner(name="Synthetic odd", payout_kind=PayoutKind.PROFIT_SHARE))
    other = await owners.create(MANAGER, CreateCapitalOwner(name="Synthetic other", payout_kind=PayoutKind.PROFIT_SHARE))
    await _approve_rules(pool)
    await _approve_terms(pool, fixed_owner)
    await _approve_split_settings(pool, odd.owner_id, other.owner_id)
    for owner, user in ((fixed_owner, 9001), (odd.owner_id, 9003)):
        binding = await telegram.container.capital.statement_access.preview(MANAGER, owner_id=owner, telegram_user_id=user)
        await telegram.container.capital.statement_access.confirm(MANAGER, binding)
    async with pool.acquire() as con:
        await con.execute("INSERT INTO capital_moves(owner_id, amount, move_at) VALUES ($1, 1000, '2024-01-31')", fixed_owner)
    menu = await telegram.write("/оборотка")
    payouts = await telegram.click(menu, "Начисления")
    fixed = await telegram.form(payouts, "Фиксированные проценты", f"{fixed_owner} | 2024-02 | RUB | 100 | 0.40")
    assert "0.00 USDT → 0.40 USDT" in fixed.text
    approval = await telegram.click(fixed, "Согласовать")
    assert "0.4 USDT" in approval.text
    paid = await telegram.click(approval, "Провести зачисление")
    assert "Выплата №" in paid.text
    assert (await telegram.click(approval, "Провести зачисление")).text == paid.text
    async with pool.acquire() as con:
        payout_tx = await con.fetchval("SELECT wallet_transaction_id FROM capital_payouts WHERE owner_id=$1", fixed_owner)
        payload = await con.fetchval("SELECT payload::text FROM tg_outbox")
        original_chat = await con.fetchval("SELECT chat_id FROM clients WHERE id=$1", client)
        assert str(original_chat) in payload
        assert "balance" not in payload and "owner" not in payload
    adjust = await telegram.form(payouts, "Корректировка выплаты", f"{payout_tx} | -0.5 | Synthetic <reason>")
    assert "отрицательным" in adjust.text and "0.40 USDT → -0.10 USDT" in adjust.text
    assert "&lt;reason&gt;" in adjust.text
    confirm = await telegram.click(adjust, "Подтвердить")
    assert "Корректировка проведена" in confirm.text
    split = await telegram.form(payouts, "Доли 50/50", "2024-02 | 120.01 | RUB | 0 | Synthetic report")
    assert "выше прибыли" in split.text and "60.01 RUB" in split.text
    approval = await telegram.click(split, "Согласовать")
    assert "К выплате" in (await telegram.click(approval, "Провести зачисление")).text

    fixed_statement = await telegram.write("/выписка", user=9001, chat=9001)
    assert "Корректировка" in fixed_statement.text and "0.4 USDT" in fixed_statement.text
    assert "60.01 RUB" not in fixed_statement.text and "<reason>" not in fixed_statement.text
    odd_statement = await telegram.write("/выписка", user=9003, chat=9003)
    assert "К выплате: 60.01 RUB" in odd_statement.text
    assert "USDT" not in odd_statement.text and "Корректировка" not in odd_statement.text
