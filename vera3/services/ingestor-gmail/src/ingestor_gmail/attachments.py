"""Текст вложений письма Gmail: PDF и текстовые файлы дописываются к `content_text`.

Блок `--- attachment: имя ---` читает `vera_shared.money.facts` (источник суммы —
вложение). Картинки не читаем (их смотрит vision отдельным путём), архивы и офисные
форматы пропускаем. Лимиты: до 5 вложений на письмо, 8 МБ каждое, 40 тыс. знаков всего.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

import httpx
from vera_shared.attachment_text import attachment_block, attachment_text, is_readable
from vera_shared.money.finance_scope import finance_scope

from ingestor_gmail.gmail_api import fetch_attachment

log = logging.getLogger("gmail-attachments")
MAX_PER_MESSAGE = 5
MAX_TOTAL_CHARS = 40_000


def live_enabled(account: str) -> bool:
    """Текст вложений при обычном приёме: выключен, пока `GMAIL_ATTACHMENT_TEXT` не `on`,
    и даже включённый — только для личных ящиков из `VERA_FINANCE_SOURCES` (источник gmail).
    Рабочие ящики сюда не попадают никогда."""
    if os.environ.get("GMAIL_ATTACHMENT_TEXT", "off").strip().lower() != "on":
        return False
    return ("gmail", account) in finance_scope()


@dataclass(frozen=True)
class Part:
    name: str
    mime: str
    size: int | None
    attachment_id: str


def attachment_parts(payload: dict) -> list[Part]:
    """Вложения письма: части с именем файла и attachmentId (рекурсивно по MIME)."""
    found: list[Part] = []
    body = payload.get("body") or {}
    if payload.get("filename") and body.get("attachmentId"):
        size = body.get("size")
        found.append(Part(payload["filename"], payload.get("mimeType", ""),
                          size if isinstance(size, int) else None, body["attachmentId"]))
    for child in payload.get("parts") or []:
        found.extend(attachment_parts(child))
    return found


async def attachment_blocks(client: httpx.AsyncClient, token: str, msg: dict) -> tuple[str, list[str]]:
    """(текст для дописывания, имена прочитанных вложений). Сбой вложения не роняет письмо."""
    out, names, total = [], [], 0
    for part in attachment_parts(msg.get("payload") or {})[:MAX_PER_MESSAGE]:
        if not is_readable(part.name, part.mime, part.size) or total >= MAX_TOTAL_CHARS:
            continue
        try:
            data = await fetch_attachment(client, token, msg["id"], part.attachment_id)
        except httpx.HTTPError as e:
            log.warning("вложение %s письма %s: %s", part.name, msg.get("id"), e)
            continue
        text = attachment_text(part.name, part.mime, data) if data else None
        if text:
            out.append(attachment_block(part.name, text[:MAX_TOTAL_CHARS - total]))
            names.append(part.name[:120])
            total += len(out[-1])
    return "".join(out), names


def apply_blocks(spec: dict, blocks: str, names: list[str]) -> None:
    """Дописать вложения в спецификацию события; метка attachments_done — «письмо просмотрено»."""
    spec["content_text"] += blocks
    meta = spec["metadata_"]
    meta["attachments_done"] = True
    if names:
        meta["attachment_names"] = names
