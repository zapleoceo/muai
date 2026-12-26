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

from vera_shared.redact_view import MASK, hide_pem, redact_view

Mask = Callable[[str], str]


def mask_then_cut(text: str | None, cut: int | Callable[[str], str], *,
                  mask: Mask = redact_view) -> str:
    """Весь текст через `mask`, затем `cut`: первые `cut` знаков или своя вырезка."""
    masked = mask(text or "")
    return masked[:cut] if isinstance(cut, int) else cut(masked)


def masked_line(text: str | None) -> str:
    """Одна строка под маской: пробелы схлопнуты до неё, а ключ PEM, который узнаётся
    по переносам, закрывается ещё раньше. Полная маска до схлопывания не годится: на её
    метке обрывается список значений, и второй проход закрывает не все."""
    return redact_view(" ".join(hide_pem(text or "").split()))


def masked_position(raw: str, masked: str, at: int) -> int:
    """Где в замаскированном тексте место raw[at]; закрытое маской — сама маска."""
    end = shift = 0
    for i, piece in enumerate(masked.split(MASK)):
        start = raw.find(piece, end) if i else 0
        if at < start:
            return max(shift - len(MASK), 0)
        if at < start + len(piece):
            return shift + at - start
        end, shift = start + len(piece), shift + len(piece) + len(MASK)
    return len(masked)


class MaskedWindows:
    """Окна вокруг мест одного текста: пробелы и переносы схлопнуты до маски (иначе метка
    и значение на разных строках расходятся), маска — одна на весь текст."""

    def __init__(self, text: str | None) -> None:
        self._text = text or ""
        self._flat = " ".join(self._text.split())
        self._masked = masked_line(self._text)

    def _position(self, at: int) -> int:
        head = self._text[:at]
        flat = len(" ".join(head.split()))
        flat += 1 if flat and head[-1:].isspace() else 0
        return masked_position(self._flat, self._masked, flat)

    def around(self, start: int, end: int, radius: int) -> str:
        """±`radius` знаков вокруг `text[start:end]` из замаскированного текста."""
        lo = self._position(start)
        hi = max(lo, self._position(end))
        return self._masked[max(lo - radius, 0):hi + radius].strip()
