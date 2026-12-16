from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field

DecimalAmount = Annotated[str, Field(pattern=r"^-?[0-9]+(?:\.[0-9]+)?$")]


class ErrorResponse(BaseModel):
    detail: str
