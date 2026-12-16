from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal

import asyncpg
import httpx
import pytest
from aiogram import Bot, Router
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import SendMessage, TelegramMethod
from aiogram.types import Message

from api.app import create_api_app
from api.auth import create_access_token
from app import setup_handlers as handler_setup
from bot_app import BotApp
from config import Config
from services.number_formatting import format_amount_core
from tests.db.test_capital_payout_previews import _approve_rules
from tests.db.test_capital_telegram import ADMIN_ID, MANAGER_ID, WORK, Telegram
from tests.unit.test_application_container import _config

_WALLET_CHAT = -10092001
_STATEMENT_USER = 92001


class _AcceptanceTelegram(Telegram):
    unavailable_chat: int | None = None

    async def request(self, bot: Bot, method: TelegramMethod[object], timeout: int | None = None) -> Message | bool:
        if isinstance(method, SendMessage) and method.chat_id == self.unavailable_chat:
            raise TelegramNetworkError(method=method, message="Synthetic Telegram connection failure")
        return await super().request(bot, method, timeout)


async def _register(bot: Telegram, pool: asyncpg.Pool, work_menu: Message, currency: str, amount: Decimal) -> tuple[int, int]:
    await bot.write("/start", chat=_WALLET_CHAT, user=ADMIN_ID)
    await bot.write(f"/{currency} +{amount}", chat=_WALLET_CHAT, user=ADMIN_ID)
    wallet = await pool.fetchrow(
        """
        SELECT c.id, a.balance FROM clients c JOIN client_accounts a ON c.id=a.client_id
        WHERE c.chat_id=$1 AND a.currency_code=$2
        """,
        _WALLET_CHAT, currency,
    )
    assert wallet is not None and wallet["balance"] == amount

    new_owner = await bot.form(work_menu, "Добавить вкладчика", f"Synthetic acceptance {currency} | проценты")
    owner_card = await bot.click(new_owner, "Создать вкладчика")
    bind = await bot.form(owner_card, "Основной кошелёк", str(wallet["id"]))
    assert str(_WALLET_CHAT) in bind.text
    await bot.click(bind, "Подтвердить")
    access = await bot.form(owner_card, "Доступ к личной выписке", str(_STATEMENT_USER))
    await bot.click(access, "Подтвердить")
    owner_id = await pool.fetchval("SELECT id FROM capital_owners WHERE main_wallet_client_id=$1", wallet["id"])
    assert isinstance(owner_id, int)
    return owner_id, wallet["id"]


async def _add_terms(pool: asyncpg.Pool, owner_id: int, currency: str) -> None:
    await _approve_rules(pool)
    await pool.execute(
        """
        INSERT INTO capital_interest_terms (
            owner_id, principal_currency_code, effective_from, monthly_rate, rate_unit,
            payout_currency_code, approved_by_tg_user_id, approved_at
        ) VALUES ($1, $2, '2024-01-01', 2, 'monthly_percent', $2, $3, '2024-01-01 UTC')
        """,
        owner_id, currency, MANAGER_ID,
    )
    await pool.execute(
        "INSERT INTO deals(deal_type, status, profit, deal_at) VALUES ('profit', 'done', -100, '2024-02-15')",
    )


async def _direct_fact(bot: Telegram, menu: Message, *, income: bool, currency: str, amount: Decimal) -> str:
    if currency == "RUB":
        ref = "acceptance-income" if income else "acceptance-issue"
        source_ref = f"manual_cash:{ref}"
    else:
        ref = ("1" if income else "2") * 64
        source_ref = f"usdt_tx:{ref}"
    direction = "приход" if income else "выдача"
    moved_on = "2024-01-31" if income else "2024-03-02"
    fact = await bot.form(
        menu, "Подтвердить внешний факт",
        f"{direction} | {currency} | {amount} | {moved_on} | {ref} | Synthetic receipt for acceptance",
    )
    recorded = await bot.click(fact, "Подтвердить")
    assert source_ref in recorded.text
    return source_ref


async def _move_capital(
    bot: Telegram, pool: asyncpg.Pool, menu: Message, owner_id: int, currency: str, wallet_amount: Decimal, direct_amount: Decimal,
) -> None:
    deposit_routes = await bot.click(menu, "Внести")
    withdrawal_routes = await bot.click(menu, "Вернуть вклад")
    direct_facts = await bot.click(menu, "Прямые факты и выдачи")
    deposit_rate, return_rate = ("-", "-") if currency == "RUB" else ("90", "95")
    deposit = await bot.form(
        deposit_routes, "Через основной кошелёк",
        f"{owner_id} | {currency} | {wallet_amount} | 2024-01-31 | {deposit_rate} | Synthetic wallet deposit",
    )
    first = await bot.click(deposit, "Подтвердить")
    assert (await bot.click(deposit, "Подтвердить")).text == first.text

    income = await _direct_fact(bot, direct_facts, income=True, currency=currency, amount=direct_amount)
    direct_deposit = await bot.form(
        deposit_routes, "Прямой приход",
        f"{owner_id} | {currency} | {direct_amount} | 2024-01-31 | {deposit_rate} | Synthetic direct deposit | {income}",
    )
    assert "проведено" in (await bot.click(direct_deposit, "Подтвердить взнос")).text

    wallet_return = await bot.form(
        withdrawal_routes, "Через основной кошелёк",
        f"{owner_id} | {currency} | {wallet_amount} | 2024-03-01 | {return_rate} | Synthetic wallet return",
    )
    first = await bot.click(wallet_return, "Подтвердить")
    assert (await bot.click(wallet_return, "Подтвердить")).text == first.text

    direct_form = f"{owner_id} | {currency} | {direct_amount} | 2024-03-02 | {return_rate} | Synthetic direct issue"
    left = await bot.form(withdrawal_routes, "Прямая выдача", direct_form)
    right = await bot.form(withdrawal_routes, "Прямая выдача", direct_form)
    start = len(bot.sent)
    await asyncio.gather(bot.click(left, "Зарезервировать"), bot.click(right, "Зарезервировать"))
    answers = bot.sent[start:]
    reservation = next(message for message in answers if "Вывод зарезервирован" in (message.text or ""))
    assert len(answers) == 2
    assert sum("Вывод зарезервирован" in (message.text or "") for message in answers) == 1
    assert await pool.fetchval("SELECT COUNT(*) FROM capital_direct_operations WHERE state='reserved'") == 1
    issue = await _direct_fact(bot, direct_facts, income=False, currency=currency, amount=direct_amount)
    card = await bot.form(reservation, "Подтвердить выдачу", f"{issue} | -")
    posted = await bot.click(card, "Подтвердить факт выдачи")
    assert "проведено" in posted.text
    assert (await bot.click(card, "Подтвердить факт выдачи")).text == posted.text

    moves = await pool.fetch(
        "SELECT amount, rub_rate FROM capital_moves WHERE owner_id=$1 AND currency_code=$2 ORDER BY id", owner_id, currency,
    )
    assert [row["amount"] for row in moves] == [wallet_amount, direct_amount, -wallet_amount, -direct_amount]
    assert [row["rub_rate"] for row in moves] == ([1, 1, 1, 1] if currency == "RUB" else [90, 90, 95, 95])
    assert await pool.fetchval("SELECT COUNT(*) FROM capital_direct_operations WHERE state='reserved'") == 0


async def _verify_reports(bot: Telegram, config: Config, pool: asyncpg.Pool, owner_id: int, currency: str, interest: Decimal) -> None:
    statement = await bot.write("/выписка", user=_STATEMENT_USER, chat=_STATEMENT_USER)
    assert statement is not None and statement.text is not None
    assert f"0 {currency}" in statement.text
    assert f"Зачислено: {interest.normalize():f} {currency}" in statement.text

    await pool.execute(
        "INSERT INTO users (tg_user_id, display_name, role) VALUES ($1, 'Synthetic release reader', 'manager') "
        "ON CONFLICT (tg_user_id) DO UPDATE SET role='manager', is_active=TRUE",
        MANAGER_ID,
    )
    token = create_access_token(tg_user_id=MANAGER_ID, secret=config.crm_jwt_secret, ttl_seconds=60)
    app = create_api_app(config, container=bot.container)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://isolated.test", headers={"Authorization": f"Bearer {token}"},
    ) as http:
        turnover = (await http.get("/api/v1/turnover")).json()
        owner = next(row for row in turnover["owners"] if row["id"] == str(owner_id))
        assert [(row["currency"], Decimal(row["amount"])) for row in owner["balances"]] == [(currency, Decimal(0))]
        assert {row["currency"] for row in turnover["recentMovements"]} == {currency}
        assert len(turnover["recentMovements"]) == 4
        expense = (await http.get("/api/v1/expenses/interest")).json()
        assert [(row["currency"], Decimal(row["amount"])) for row in expense["entries"]] == [(currency, interest)]
        assert Decimal(expense["rubTotal"]) == (interest if currency == "RUB" else Decimal(0))
        assert expense["unvaluedUsdtCount"] == (1 if currency == "USDT" else 0)


@pytest.mark.parametrize(("currency", "wallet_amount", "direct_amount"), [
    ("RUB", Decimal(1000), Decimal(200)),
    ("USDT", Decimal(100), Decimal(20)),
])
async def test_bot_release_cycle_from_registration_to_reports_and_outbox_retry(
    pool: asyncpg.Pool, test_database_url: str, monkeypatch: pytest.MonkeyPatch,
    currency: str, wallet_amount: Decimal, direct_amount: Decimal,
) -> None:
    config = replace(_config(), database_url=test_database_url, capital_chat_id=WORK, admin_ids=[ADMIN_ID, MANAGER_ID])
    app = BotApp(config)
    monkeypatch.setattr(handler_setup, "debug_router", Router(name="acceptance-debug"))
    app._bootstrap(pool)
    assert app.container is not None and app.services is not None
    worker = app.services.tg_outbox_worker
    assert worker is not None
    bot = _AcceptanceTelegram(app.bot, app.dp, app.container)
    monkeypatch.setattr(app.bot.session, "make_request", bot.request)

    async with app.bot.context():
        menu = await bot.write("/оборотка")
        assert menu is not None
        owner_id, client_id = await _register(bot, pool, menu, currency, wallet_amount)
        await _add_terms(pool, owner_id, currency)
        await _move_capital(bot, pool, menu, owner_id, currency, wallet_amount, direct_amount)

        interest = (wallet_amount + direct_amount) * Decimal("0.02")
        payouts = await bot.click(menu, "Начисления")
        preview = await bot.form(payouts, "Фиксированные проценты", f"{owner_id} | 2024-02 | {currency} | - | -")
        assert f"По расчёту: {interest.normalize():f} {currency}" in preview.text
        approved = await bot.click(preview, "Согласовать")
        assert await worker.process_once() == 0
        posted = await bot.click(approved, "Провести зачисление")
        assert (await bot.click(approved, "Провести зачисление")).text == posted.text

        bot.unavailable_chat = _WALLET_CHAT
        assert await worker.process_once() == 1
        assert await pool.fetchval("SELECT status FROM tg_outbox") == "pending"
        assert await pool.fetchval("SELECT attempts FROM tg_outbox") == 1
        assert not any("Зачисление процентов" in (message.text or "") for message in bot.sent)
        bot.unavailable_chat = None
        await pool.execute("UPDATE tg_outbox SET available_at=NOW()")
        assert await worker.process_once() == 1
        assert await worker.process_once() == 0
        notice, = [message for message in bot.sent if "Зачисление процентов" in (message.text or "")]
        assert notice.chat.id == _WALLET_CHAT
        assert f"{format_amount_core(interest, 2)} {currency}" in notice.text
        assert "Остаток" not in notice.text
        assert await pool.fetchval("SELECT status FROM tg_outbox") == "sent"
        assert await pool.fetchval("SELECT COUNT(*) FROM capital_payouts WHERE owner_id=$1", owner_id) == 1
        assert await pool.fetchval(
            "SELECT balance FROM client_accounts WHERE client_id=$1 AND currency_code=$2", client_id, currency,
        ) == wallet_amount + interest
        assert (await bot.write("/дай", chat=_WALLET_CHAT)).text
        await _verify_reports(bot, config, pool, owner_id, currency, interest)
