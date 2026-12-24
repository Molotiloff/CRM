from __future__ import annotations

import re
from collections.abc import Callable
from decimal import Decimal

from db_asyncpg.ports.workflows import ClientWalletTransactionRepositoryPort
from services.number_formatting import format_amount_core
from services.rate_order.models import TopOfBook
from services.wallets.compact_formatter import format_wallet_compact, format_wallet_message

_DISPLAY_NAMES_RU = {
    "USD": "дол",
    "USDT": "юсдт",
    "EUR": "евро",
    "RUB": "руб",
    "USDW": "долб",
}

_CURRENCY_ALIASES = {
    "usd": "USD",
    "дол": "USD",
    "долл": "USD",
    "доллар": "USD",
    "доллары": "USD",
    "usdt": "USDT",
    "юсдт": "USDT",
    "eur": "EUR",
    "евро": "EUR",
    "rub": "RUB",
    "руб": "RUB",
    "рубль": "RUB",
    "рубли": "RUB",
    "рублей": "RUB",
    "руб.": "RUB",
    "usdw": "USDW",
    "долб": "USDW",
    "доллбел": "USDW",
    "долбел": "USDW",
}


class NonZeroWalletQueryService:
    def __init__(self, repo: ClientWalletTransactionRepositoryPort, quotes: Callable[[], TopOfBook]) -> None:
        self.repo = repo
        self._quotes = quotes

    @staticmethod
    def _display_code_ru(code: str) -> str:
        return _DISPLAY_NAMES_RU.get(code.upper(), code).lower()

    @staticmethod
    def _normalize_code_alias(raw: str) -> str:
        key = (raw or "").strip().lower()
        return _CURRENCY_ALIASES.get(key, (raw or "").strip().upper())

    async def build_wallet_message(self, *, command_text: str, chat_id: int, chat_name: str) -> str:
        match = re.match(r"(?iu)^/дай(?:@\w+)?(?:\s+(\S+))?\s*$", (command_text or "").strip())
        arg_code = match.group(1) if match else None

        client_id = await self.repo.ensure_client(chat_id, chat_name)
        rows = await self.repo.snapshot_wallet(client_id)
        if not rows:
            return "Нет счетов. Добавьте валюту: /добавь USD 2"

        if arg_code:
            code = self._normalize_code_alias(arg_code)
            acc = next((row for row in rows if str(row["currency_code"]).upper() == code), None)
            if not acc:
                return f"Счёт {code} не найден. Добавьте валюту: /добавь {code} [точность]"

            single_row = [{
                "currency_code": self._display_code_ru(code),
                "balance": acc.get("balance"),
                "precision": int(acc.get("precision", 2)),
            }]
            compact_one = format_wallet_compact(single_row, only_nonzero=False)
            return format_wallet_message(f"Средств у {chat_name}:", compact_one)

        renamed = []
        for row in rows:
            item = dict(row)
            item["currency_code"] = self._display_code_ru(str(row["currency_code"]))
            renamed.append(item)

        compact = format_wallet_compact(renamed, only_nonzero=True)
        summary = self._balance_summary(rows)
        if compact == "Пусто":
            return f"Все счета нулевые. Посмотреть всё: /кошелек\n\n<code>{summary}</code>"

        return format_wallet_message(f"Средств у {chat_name}:", f"{compact}\n\n{summary}")

    def _balance_summary(self, rows: list[dict]) -> str:
        balances = {str(r["currency_code"]).upper(): Decimal(str(r["balance"])) for r in rows}
        rub = balances.get("RUB", Decimal(0))
        usdt = balances.get("USDT", Decimal(0))
        book = self._quotes()
        total_usdt: Decimal | None = usdt
        total_rub: Decimal | None = rub
        if rub:
            total_usdt = usdt + rub / book.ask if book.ask is not None else None
        if usdt:
            total_rub = rub + usdt * book.bid if book.bid is not None else None

        def line(value: Decimal | None, label: str) -> str:
            if value is None:
                return f"— {label} (нет курса Rapira)"
            return f"{format_amount_core(value, 2)} {label}"

        lines = ["------------", "Общий баланс:", line(total_usdt, "usdt"), line(total_rub, "руб")]
        if any(value for code, value in balances.items() if code not in {"USDT", "RUB"}):
            lines.append("Учтены только RUB и USDT.")
        return "\n".join(lines)
