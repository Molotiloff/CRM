from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any, Literal

from db_asyncpg.ports.workflows import (
    TgOutboxDeliveryRepositoryPort as TgOutboxDeliveryRepositoryPort,
)
from db_asyncpg.ports.workflows import TgOutboxItem
from observability import bind_log_context
from services.exchange.keyboard_port import ExchangeKeyboardPort
from services.messaging import MessengerError, MessengerPort

from .message_builder import TelegramDealMessageBuilder

log = logging.getLogger(__name__)

_CardRole = Literal["client", "request", "shared"]
_CardTarget = tuple[int, int, str, _CardRole]


class DealTelegramSyncService:
    TERMINAL_STATUSES = frozenset({"done", "canceled"})

    def __init__(
        self,
        *,
        repository: TgOutboxDeliveryRepositoryPort,
        messenger: MessengerPort,
        exchange_keyboards: ExchangeKeyboardPort,
        message_builder: TelegramDealMessageBuilder | None = None,
    ) -> None:
        self._repository = repository
        self._messenger = messenger
        self._exchange_keyboards = exchange_keyboards
        self._builder = message_builder or TelegramDealMessageBuilder()

    async def deliver(self, item: TgOutboxItem) -> None:
        if item.kind == "settlement_needs_review":
            await self._deliver_settlement_review(item.payload)
            return
        if item.kind not in {"deal_status_changed", "deal_source_updated"}:
            raise ValueError(f"Unsupported Telegram outbox kind: {item.kind}")
        deal_id = int(item.payload["dealId"])
        status = str(item.payload.get("newStatus") or item.payload.get("status") or "")
        event_payload = _mapping(item.payload.get("eventPayload"))
        context = await self._repository.get_deal_delivery_context(deal_id)
        if context is None:
            raise LookupError(f"Deal {deal_id} was not found for Telegram delivery")
        if (
            item.kind == "deal_status_changed"
            and context.get("status") is not None
            and str(context["status"]) != status
        ):
            log.debug(
                "Skipping outdated status notification deal_id=%s event_status=%s current_status=%s",
                deal_id, status, context["status"],
            )
            return
        if item.kind == "deal_source_updated" and context.get("source_kind") == "exchange":
            status = str(context.get("status") or status)

        body = _mapping(context.get("body"))
        bind_log_context(
            deal_id=deal_id,
            request_id=(
                body.get("client_req_id")
                or body.get("req_id")
                or context.get("exchange_client_req_id")
                or context.get("deal_no")
            ),
        )
        exchange = context.get("source_kind") == "exchange"
        active = status not in self.TERMINAL_STATUSES
        for chat_id, message_id, base_text, role in self._card_targets(
            context, body
        ):
            # Omitting reply_markup on a Telegram text edit can remove the buttons.
            markup = self._exchange_markup(context, body, role) if active and exchange else None
            text = (
                base_text
                if exchange and role == "client" and status == "done"
                else self._builder.card_text(
                    base_text,
                    status=status,
                    payload=event_payload,
                    client_facing=role == "client",
                )
            )
            try:
                await self._messenger.edit_text(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=text,
                    reply_markup=markup,
                    preserve_reply_markup=active and not exchange,
                )
            except MessengerError as exc:
                if not exc.benign:
                    raise
                log.debug(
                    "Telegram card already unavailable or unchanged chat_id=%s message_id=%s: %s",
                    chat_id,
                    message_id,
                    exc,
                )

        if (
            item.kind == "deal_status_changed"
            and status == "balance_check"
            and event_payload.get("insufficientUsdt")
        ):
            request_chat_id = _int_or_none(event_payload.get("requestChatId"))
            if request_chat_id is not None:
                request_id = str(
                    body.get("client_req_id") or body.get("req_id") or context.get("deal_no")
                )
                await self._messenger.send(
                    chat_id=request_chat_id,
                    text=self._builder.shortage_notification(
                        request_id=request_id,
                        current_usdt=event_payload.get(
                            "usdtFact",
                            event_payload.get("actCurrentUsdt", "0"),
                        ),
                        shortage_usdt=event_payload.get("shortageUsdt", "0"),
                    ),
                )

        client_chat_id = _int_or_none(context.get("client_chat_id"))
        suppress_completed_exchange_notification = (
            status == "done" and context.get("source_kind") == "exchange"
        )
        if (
            client_chat_id is not None
            and item.kind == "deal_status_changed"
            and not suppress_completed_exchange_notification
        ):
            request_id = str(
                body.get("client_req_id") or body.get("req_id") or context.get("deal_no")
            )
            await self._sync_client_status_message(
                deal_id=deal_id,
                chat_id=client_chat_id,
                request_id=request_id,
                text=self._builder.notification(
                    request_id=request_id, status=status, payload=event_payload
                ),
            )

    async def _sync_client_status_message(
        self, *, deal_id: int, chat_id: int, request_id: str, text: str
    ) -> None:
        message_id = await self._repository.get_deal_status_message(deal_id, chat_id)
        if message_id is None:
            message_id = await self._repository.find_archived_deal_status_message(
                chat_id, request_id
            )
            if message_id is not None:
                await self._repository.save_deal_status_message(
                    deal_id, chat_id, message_id
                )
        if message_id is not None:
            try:
                await self._messenger.edit_text(chat_id, message_id, text)
            except MessengerError as exc:
                if not exc.benign:
                    raise
                log.debug(
                    "Deal status message already unavailable or unchanged "
                    "deal_id=%s chat_id=%s message_id=%s: %s",
                    deal_id, chat_id, message_id, exc,
                )
            return
        sent = await self._messenger.send(chat_id=chat_id, text=text)
        await self._repository.save_deal_status_message(
            deal_id, chat_id, sent.message_id
        )

    async def _deliver_settlement_review(self, payload: Mapping[str, Any]) -> None:
        text = (
            f"⚠️ Сделка #{payload['dealId']}: сумма платежа требует проверки.\n"
            f"Ожидалось: {payload['expected']} USDT; "
            f"фактически: {payload['actual']} USDT; "
            f"отклонение: {payload['delta']} USDT.\n"
            "Tronscan: https://tronscan.org/#/transaction/"
            f"{payload['txHash']}"
        )
        for raw_chat_id in payload.get("chatIds", []):
            await self._messenger.send(chat_id=int(raw_chat_id), text=text)

    def _card_targets(
        self,
        context: Mapping[str, Any],
        body: Mapping[str, Any],
    ) -> list[_CardTarget]:
        targets: list[_CardTarget] = []
        if context.get("source_kind") == "exchange":
            client_chat_id = context.get("exchange_client_chat_id")
            client_message_id = context.get("exchange_client_message_id")
            request_chat_id = context.get("exchange_request_chat_id")
            request_message_id = context.get("exchange_request_message_id")
            request_text = context.get("exchange_request_text")
            shared = (
                client_chat_id is not None
                and client_message_id is not None
                and client_chat_id == request_chat_id
                and client_message_id == request_message_id
            )

            exchange_body = dict(body)
            exchange_body.setdefault("note", context.get("comment"))
            exchange_body["client_req_id"] = (
                context.get("exchange_client_req_id") or body.get("client_req_id")
            )
            stored_terms = {
                key: context.get(f"exchange_{key}")
                for key in ("recv_code", "recv_amount", "pay_code", "pay_amount", "rate")
            }
            if all(value is not None for value in stored_terms.values()):
                client_base = self._builder.exchange_client_base(
                    exchange_body, stored_terms=stored_terms
                )
            else:
                client_base = self._builder.exchange_client_base(exchange_body)
            if shared:
                _append_target(
                    targets, request_chat_id, request_message_id, request_text or client_base,
                    role="shared",
                )
                return targets
            _append_target(
                targets,
                client_chat_id,
                client_message_id,
                client_base,
                role="client",
            )
            _append_target(
                targets,
                request_chat_id,
                request_message_id,
                request_text,
                role="request",
            )
        elif context.get("source_kind") == "cash":
            _append_target(
                targets,
                body.get("telegram_client_chat_id"),
                body.get("telegram_client_message_id"),
                body.get("telegram_client_text"),
                role="client",
            )
            _append_target(
                targets,
                context.get("cash_request_chat_id"),
                context.get("cash_request_message_id"),
                body.get("telegram_request_text"),
                role="request",
            )
        return list(dict.fromkeys(targets))

    def _exchange_markup(
        self, context: Mapping[str, Any], body: Mapping[str, Any], role: _CardRole
    ) -> Any:
        request_id = str(context.get("exchange_client_req_id") or body.get("client_req_id") or "")
        table_id = str(context.get("exchange_table_req_id") or "")
        if role == "client" and request_id:
            return self._exchange_keyboards.client_cancel(
                request_id=request_id, table_request_id=table_id or None
            )
        if role == "shared" and table_id and request_id:
            return self._exchange_keyboards.request_chat(
                request_id=request_id, table_request_id=table_id
            )
        if role != "client" and table_id:
            return self._exchange_keyboards.table_create(table_request_id=table_id)
        return None


def _append_target(
    targets: list[_CardTarget],
    chat_id: object,
    message_id: object,
    text: object,
    *,
    role: _CardRole,
) -> None:
    parsed_chat_id = _int_or_none(chat_id)
    parsed_message_id = _int_or_none(message_id)
    base_text = str(text or "").strip()
    if parsed_chat_id is not None and parsed_message_id is not None and base_text:
        targets.append(
            (parsed_chat_id, parsed_message_id, base_text, role)
        )


def _int_or_none(value: object) -> int | None:
    return int(str(value)) if value is not None else None


def _mapping(value: object) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}
