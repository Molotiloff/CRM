from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True, frozen=True)
class RequestTableCallbackCommand:
    chat_id: int
    message_id: int
    message_text: str
    callback_data: str
