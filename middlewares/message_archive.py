from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from aiogram import BaseMiddleware, Bot
from aiogram.client.session.middlewares.base import NextRequestMiddlewareType
from aiogram.methods import SendMediaGroup, SendMessage, TelegramMethod
from aiogram.types import InputMediaPhoto, Message

from services.message_archive.archive_service import MessageArchiveService
from telegram_adapters.memory_document import EphemeralBufferedInputFile
from telegram_adapters.message_archive import AiogramMessageArchiveNormalizer

log = logging.getLogger("message_archive.middleware")


class IncomingMessageArchiveMiddleware(BaseMiddleware):
    def __init__(self, service: MessageArchiveService, *, excluded_chat_ids: Iterable[int] = ()) -> None:
        self.service = service
        self._excluded_chat_ids = frozenset(excluded_chat_ids)

    async def __call__(
        self,
        handler: Callable[[Any, dict[str, Any]], Awaitable[Any]],
        event: Any,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Message) and event.chat.id not in self._excluded_chat_ids:
            try:
                await self.service.archive(
                    AiogramMessageArchiveNormalizer.normalize(event, outbound=False)
                )
            except Exception:
                log.exception(
                    "Failed to archive incoming message chat_id=%s message_id=%s",
                    event.chat.id,
                    event.message_id,
                )
        return await handler(event, data)


class OutgoingMessageArchiveMiddleware:
    def __init__(self, service: MessageArchiveService, *, excluded_chat_ids: Iterable[int] = ()) -> None:
        self.service = service
        self._excluded_chat_ids = frozenset(excluded_chat_ids)

    async def __call__(
        self,
        make_request: NextRequestMiddlewareType[Any],
        bot: Bot,
        method: TelegramMethod[Any],
    ) -> Any:
        result = await make_request(bot, method)
        if isinstance(method, SendMessage) and method.protect_content is True:
            return result
        messages: list[Message] = []
        if isinstance(result, Message):
            messages.append(result)
        elif isinstance(result, list):
            messages.extend(item for item in result if isinstance(item, Message))
        # Album pages after the first intentionally have no caption. Identify
        # generated AML albums by their uploads, not by each returned caption.
        telegram_only_album = isinstance(method, SendMediaGroup) and bool(method.media) and all(
            isinstance(item, InputMediaPhoto)
            and isinstance(item.media, EphemeralBufferedInputFile)
            and str(item.media.filename or "").startswith("SKYEX_AML_")
            for item in method.media
        )
        for message in messages:
            if message.chat.id in self._excluded_chat_ids:
                continue
            try:
                archived = AiogramMessageArchiveNormalizer.normalize(
                    message, outbound=True, telegram_only_photos=telegram_only_album,
                )
                await self.service.archive(archived)
            except Exception:
                log.exception(
                    "Failed to archive outgoing message method=%s chat_id=%s message_id=%s",
                    type(method).__name__,
                    message.chat.id,
                    message.message_id,
                )
        return result
