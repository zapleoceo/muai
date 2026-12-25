"""Маска, потом вырезка: секрет скрывается во всём тексте до того, как текст режут.

Обратный порядок (сначала обрезать, потом маскировать) оставляет половину ключа:
обрезка рвёт секрет, обрубок короче шаблона маски и уходит как обычный текст.
Поэтому выдержки, которые видят агенты, модель и комната, собираются здесь, а
тест `test_mask_then_cut.py` запрещает вызывать маску на уже обрезанном тексте.
Маска по умолчанию — точная `redact_view`; агрессивную `redact_secrets` передают
в `mask=`.
"""
from __future__ import annotations

from collections.abc import Callable

from vera_shared.redact_view import redact_view

Mask = Callable[[str], str]


def mask_then_cut(text: str | None, cut: int | Callable[[str], str], *,
                  mask: Mask = redact_view) -> str:
    """Весь текст через `mask`, затем `cut`: первые `cut` знаков или своя вырезка."""
    masked = mask(text or "")
    return masked[:cut] if isinstance(cut, int) else cut(masked)


def mask_window(text: str | None, start: int, end: int, radius: int, *,
                mask: Mask = redact_view) -> str:
    """Окно ±`radius` вокруг `text[start:end]`, вырезанное из маскированного текста.

    Границы переводятся в координаты маскированного текста по длине маскированного
    префикса. Режется уже маскированный текст целиком, поэтому секрет на краю окна
    скрыт полностью, даже если граница окна сдвинулась на несколько знаков."""
    body = text or ""
    lo = max(0, len(mask(body[:start])) - radius)
    hi = max(lo, len(mask(body[:end]))) + radius
    return mask_then_cut(body, lambda masked: masked[lo:hi], mask=mask)
