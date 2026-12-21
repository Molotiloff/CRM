from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal

from services.cash_requests.constants import CMD_MAP
from services.cash_requests.parsing import parse_dep_wd
from services.expression_calculator import CalcError, evaluate
from services.wallets.models import ParsedCurrencyChange, PartnerUsdtSendCommand

_PARTNER_USDT_AMOUNT_RE = re.compile(
    r"(?iu)^/(?:отпр|отпр1)(?:@\w+)?\s+(.+?)\s*$"
)
_PARTNER_USDT_ALL_RE = re.compile(r"(?iu)^/баотпр(?:@\w+)?\s*$")


class WalletCommandParser:
    _RESERVED_NON_CURRENCY_COMMANDS = frozenset({"сообщение", "инкас", "касса", "хр"})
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
        "рубль.": "RUB",
        "usdw": "USDW",
        "долб": "USDW",
        "доллбел": "USDW",
        "долбел": "USDW",
        "eur500": "EUR500",
        "евро500": "EUR500",
    }

    def __init__(self, *, city_cash_chats: Mapping[str, int] | None = None) -> None:
        self.city_cash_chats = {
            str(city).strip().lower(): int(chat_id)
            for city, chat_id in (city_cash_chats or {}).items()
        }
        self._city_by_chat_id = {
            chat_id: city for city, chat_id in self.city_cash_chats.items()
        }

    @classmethod
    def normalize_code_alias(cls, raw_code: str) -> str:
        key = (raw_code or "").strip().lower()
        alias = cls._CURRENCY_ALIASES.get(key)
        if alias:
            return alias
        if key in ("руб", "рубль", "рубли", "рублей", "руб."):
            return "RUB"
        return (raw_code or "").strip().upper()

    @staticmethod
    def extract_expr_prefix(s: str) -> str:
        if not s:
            return ""
        first = s.strip().split(maxsplit=1)[0]
        return first.replace(",", ".")

    @staticmethod
    def split_city_transfer_tail(tail: str) -> tuple[str, str]:
        s = (tail or "").strip()
        if not s:
            return "", ""
        left, sep, right = s.partition("!")
        client_name = left.strip()
        comment = right.strip() if sep else ""
        return client_name, comment

    def parse_currency_change(
        self,
        raw_text: str,
        *,
        chat_id: int,
    ) -> ParsedCurrencyChange | None:
        text = raw_text.strip()
        if not text.startswith("/"):
            return None

        parts = text[1:].split(None, 1)
        if len(parts) < 2:
            return None

        raw_code = parts[0]
        if raw_code.split("@", 1)[0].lower() in self._RESERVED_NON_CURRENCY_COMMANDS:
            return None
        code = self.normalize_code_alias(raw_code)

        expr_full = parts[1].strip()
        expr = self.extract_expr_prefix(expr_full)
        if not expr:
            raise ValueError("Сумма не указана. Пример: /USD 250")

        first_token = expr_full.strip().split(maxsplit=1)[0]
        tail = expr_full[len(first_token) :].strip()

        try:
            amount = evaluate(expr)
        except CalcError as e:
            raise ValueError(f"Ошибка в выражении суммы: {e}") from e

        if amount == 0:
            raise ValueError("Сумма должна быть ненулевой")

        cash_city = self._city_by_chat_id.get(chat_id)
        is_city_cash = cash_city is not None

        if is_city_cash:
            client_name_for_transfer, extra_comment = self.split_city_transfer_tail(tail)
        else:
            client_name_for_transfer, extra_comment = "", tail

        return ParsedCurrencyChange(
            code=code,
            expr=expr,
            amount=Decimal(amount),
            tail=tail,
            is_city_cash=is_city_cash,
            cash_city=cash_city,
            client_name_for_transfer=client_name_for_transfer,
            extra_comment=extra_comment,
        )

    @classmethod
    def parse_partner_cash_change(cls, raw_text: str) -> ParsedCurrencyChange | None:
        """Parse balance-only cash commands, without creating a cash request."""
        text = raw_text.strip()
        parts = text.split()
        if not parts:
            return None
        command = parts[0].split("@", 1)[0].lower().removeprefix("/")
        if not text.startswith("/") or command not in {*CMD_MAP, "депп", "выдп", "деп", "выд"}:
            return None
        command_map = dict(CMD_MAP)
        command_map.update({"депп": ("dep", "EUR500"), "выдп": ("wd", "EUR500")})
        if command in {"деп", "выд"}:
            # Explicit currency is optional; plain /деп and /выд use RUB.
            code = "RUB"
            tokens = parts[1:]
            currencies = {"RUB", "USD", "USDT", "EUR", "EUR500", "USDW", "THB"}
            if tokens and cls.normalize_code_alias(tokens[0]) in currencies:
                code = cls.normalize_code_alias(tokens.pop(0))
            elif tokens and cls.normalize_code_alias(tokens[-1]) in currencies:
                code = cls.normalize_code_alias(tokens.pop())
            text = f"/{command} {' '.join(tokens)}"
            command_map[command] = ("dep" if command == "деп" else "wd", code)
        parsed = parse_dep_wd(text, cmd_map=command_map, city_keys=set(), default_city="")
        if parsed is None:
            raise ValueError("Сумма не указана")
        try:
            amount = Decimal(evaluate(parsed.amount_expr.replace(",", ".")))
        except CalcError as error:
            raise ValueError(f"Ошибка в сумме: {error}") from error
        if not amount.is_finite() or amount <= 0:
            raise ValueError("Сумма должна быть положительной")
        return ParsedCurrencyChange(
            code=parsed.code, expr=parsed.amount_expr,
            amount=amount if parsed.kind == "dep" else -amount,
            tail="", is_city_cash=False, cash_city=None,
            client_name_for_transfer="", extra_comment=parsed.comment,
        )

    @staticmethod
    def parse_partner_usdt_send(raw_text: str) -> PartnerUsdtSendCommand | None:
        text = (raw_text or "").strip()
        if _PARTNER_USDT_ALL_RE.fullmatch(text):
            return PartnerUsdtSendCommand(amount=None, raw_text=text)

        match = _PARTNER_USDT_AMOUNT_RE.fullmatch(text)
        if match is None:
            return None
        raw_amount = match.group(1).strip().replace(",", ".")
        try:
            amount = Decimal(evaluate(raw_amount))
        except CalcError as error:
            raise ValueError(f"Ошибка в сумме отправки USDT: {error}") from error
        if amount <= 0:
            raise ValueError("Сумма отправки USDT должна быть положительной")
        return PartnerUsdtSendCommand(amount=amount, raw_text=text)
