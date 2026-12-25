"""Текст вложения по байтам: PDF, текстовые и табличные файлы, HTML. Чистая функция.

Картинки сюда не попадают — их читает vision через Брокер (media-worker). Архивы,
офисные форматы и всё нераспознанное возвращают None: пропуск не ошибка.
"""
from __future__ import annotations

import io
import re

MAX_BYTES = 8 * 1024 * 1024
MAX_CHARS = 20_000
MAX_PDF_PAGES = 30
#: Начало блока вложения в content_text (`attachment_block`).
ATTACHMENT_OPEN = "\n--- attachment: "
#: Место под блоки вложений одного события. Gmail дописывает до 40 тыс. знаков текста
#: (`ingestor_gmail.attachments.MAX_TOTAL_CHARS`) плюс заголовки блоков. Общий писатель
#: режет тело до первого блока по `MAX_CONTENT_CHARS` (32 000), а тело вместе с блоками —
#: по сумме двух потолков, 73 000.
MAX_ATTACHMENT_CHARS = 41_000

_TEXT_MIMES = ("text/plain", "text/csv", "text/tab-separated-values", "application/json")
_TEXT_EXT = (".txt", ".csv", ".tsv", ".json", ".md", ".log")
_TAGS = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.S | re.I)


def is_readable(name: str, mime: str, size: int | None) -> bool:
    """Решение до скачивания: стоит ли тратить запрос квоты на это вложение."""
    if size is not None and size > MAX_BYTES:
        return False
    low, m = name.lower(), mime.lower()
    return (m == "application/pdf" or low.endswith(".pdf") or m in _TEXT_MIMES
            or low.endswith(_TEXT_EXT) or m == "text/html" or low.endswith((".html", ".htm")))


def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _pdf_text(data: bytes) -> str | None:
    try:
        from pypdf import PdfReader
    except ImportError:
        return None
    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            return None
        pages = [(p.extract_text() or "") for p in reader.pages[:MAX_PDF_PAGES]]
    except Exception:  # битый файл — пропуск, не сбой приёма
        return None
    return "\n".join(pages)


def attachment_text(name: str, mime: str, data: bytes) -> str | None:
    """Текст вложения (до MAX_CHARS) или None, если формат не читаем или текста нет."""
    if len(data) > MAX_BYTES:
        return None
    low, m = name.lower(), mime.lower()
    if m == "application/pdf" or low.endswith(".pdf"):
        raw = _pdf_text(data)
    elif m == "text/html" or low.endswith((".html", ".htm")):
        raw = _TAGS.sub(" ", _decode(data))
    elif m in _TEXT_MIMES or low.endswith(_TEXT_EXT):
        raw = _decode(data)
    else:
        return None
    # Postgres не принимает NUL в тексте (PDF и бинарные «текстовые» файлы его содержат).
    text = "\n".join(line.strip() for line in (raw or "").replace("\x00", "").splitlines() if line.strip())
    return text[:MAX_CHARS] or None


def attachment_block(name: str, text: str) -> str:
    """Блок, который дописывается к content_text; маркер читает `money.facts`."""
    safe = " ".join(name.split())[:120]
    return f"{ATTACHMENT_OPEN}{safe} ---\n{text}"
