"""Счётчики токенов, которые сессия прочла в журнале своего клиента. Лишние поля отклоняются."""
from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

MAX_TOKENS = 2**31 - 1  # столбцы usage_log — int4
Tokens = Annotated[int, Field(strict=True, ge=0, le=MAX_TOKENS)]


class SessionUsage(BaseModel):
    """Расход одной модели за прогон. Кэш уже входит во вход."""
    model_config = ConfigDict(extra="forbid")

    model: Annotated[str, Field(pattern=r"^[A-Za-z0-9_./:+-]{1,100}$")]
    input_tokens: Tokens
    cache_read_tokens: Tokens | None = None
    output_tokens: Tokens
    calls: Annotated[int, Field(strict=True, ge=1, le=1_000_000)]
    source: Literal["client_journal"]

    @model_validator(mode="after")
    def _cache_inside_input(self) -> Self:
        if self.cache_read_tokens is not None and self.cache_read_tokens > self.input_tokens:
            raise ValueError("cache_read_tokens входит в input_tokens и не может быть больше")
        return self


def one_per_model(usage: list[SessionUsage]) -> list[SessionUsage]:
    if len({used.model for used in usage}) != len(usage):
        raise ValueError("по каждой модели нужна одна запись")
    return usage


Usage = Annotated[list[SessionUsage], Field(min_length=1, max_length=10), AfterValidator(one_per_model)]
