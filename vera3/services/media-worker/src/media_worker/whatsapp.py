"""Текст медиа WhatsApp: документы (PDF, текстовые файлы) и картинки (чеки, скрины).

Файл берётся у ingestor-whatsapp через его сокет (`/media`, как у пульта): расшифровка
остаётся на стороне приёмника, ключи медиа в базу не попадают. Текст дописывается к
`content_text` и помечается `metadata.media_text`; метка и условие в UPDATE делают
повторный прогон безопасным. Денежные факты пишутся в той же транзакции.
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import httpx
from sqlalchemy import text
from vera_shared.attachment_text import attachment_block, attachment_text
from vera_shared.db.engine import get_session
from vera_shared.events.visibility import NOT_HIDDEN_SQL
from vera_shared.money.fact_store import save_facts
from vera_shared.money.facts import extract_facts
from vera_shared.money.finance_scope import PERSONAL_PROJECT, finance_scope
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger("wa-media-text")
MAX_BYTES = 8 * 1024 * 1024
_ID = re.compile(r"wa:[a-f0-9]{64}")
_ACCOUNT = re.compile(r"wa:[a-f0-9]{24}")

#: Условия допуска события. Проверяются при отборе, перед скачиванием/передачей и в самой
#: записи: статус, проект или аккаунт могли измениться, пока файл скачивался и читался.
_ELIGIBLE = (f"source = 'whatsapp' AND project = '{PERSONAL_PROJECT}' AND {NOT_HIDDEN_SQL} "
             "AND account = ANY(:accounts) AND NOT (metadata ? 'media_text')")

_APPLY = text(
    "UPDATE events SET content_text = content_text || :block, "
    f"metadata = CAST(:meta AS jsonb) || metadata WHERE id = :id AND {_ELIGIBLE} "
    "RETURNING content_text")
_FAILED = text(
    "UPDATE events SET metadata = CAST(:meta AS jsonb) || metadata "
    f"WHERE id = :id AND {_ELIGIBLE}")
_CHECK = text(f"SELECT 1 FROM events WHERE id = :id AND {_ELIGIBLE}")


class Changed(Exception):
    """Событие перестало быть допустимым (скрыто, сменило проект) пока шла работа."""


def _accounts() -> list[str]:
    return sorted(a for src, a in finance_scope() if src == "whatsapp")


async def eligible(event_id: int) -> bool:
    """Событие всё ещё личное, видимое и без метки — проверка прямо перед скачиванием."""
    async with get_session() as s:
        return (await s.execute(_CHECK, {"id": event_id, "accounts": _accounts()})).first() is not None


@dataclass
class Report:
    apply: bool
    selected: int = 0
    recognized: int = 0
    no_text: int = 0
    skipped_download: int = 0
    skipped_changed: int = 0
    failed: int = 0
    facts_added: int = 0
    kinds: dict[str, int] = field(default_factory=dict)


async def download(ident: str, account: str, socket: str | None = None) -> bytes:
    """Байты медиа из ingestor-whatsapp; ValueError — файла нет или он слишком большой."""
    socket = socket or os.getenv("WA_SOCKET")
    if not socket or not _ID.fullmatch(ident or "") or not _ACCOUNT.fullmatch(account or ""):
        raise ValueError("bad media reference")
    async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=socket), timeout=48,
                                 trust_env=False) as client, client.stream(
        "POST", "http://receiver/media", json={"id": ident, "account": account, "index": 0},
    ) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > MAX_BYTES:
                raise ValueError("too large")
            data.extend(chunk)
    if not data:
        raise ValueError("empty")
    return bytes(data)


async def read_media(row: dict, data: bytes, vision) -> str | None:
    """Блок текста для дописывания или None. `vision` — async (b64, mime) -> str."""
    meta = row["metadata"] or {}
    info = meta.get("media_meta") or {}
    name, mime = info.get("name") or "document", info.get("mime") or ""
    if meta.get("media_kind") == "document":
        body = attachment_text(name, mime, data)
        return attachment_block(name, body) if body else None
    body = await vision(base64.b64encode(data).decode("ascii"), mime or "image/jpeg")
    return f"\n--- recognized photo ---\n{body}" if body else None


def _scope(pairs: list[tuple[str, str]]) -> tuple[str, dict]:
    params, conds = {}, []
    for i, (_, account) in enumerate(pairs):
        conds.append(f"account = :a{i}")
        params[f"a{i}"] = account
    return "(" + " OR ".join(conds) + ")", params


async def _select(after: int, start: datetime, limit: int, kinds: list[str]) -> list[dict]:
    pairs = sorted(p for p in finance_scope() if p[0] == "whatsapp")
    if not pairs:
        return []
    scope, params = _scope(pairs)
    async with get_session() as s:
        rows = (await s.execute(text(
            "SELECT id, source_event_id, account, occurred_at, metadata FROM events "
            "WHERE source = 'whatsapp' AND id > :after AND occurred_at >= :start "
            f"AND project = :project AND {scope} AND {NOT_HIDDEN_SQL} "
            "AND metadata->>'server_media' = 'true' AND metadata->>'media_kind' = ANY(:kinds) "
            "AND NOT (metadata ? 'media_text') ORDER BY id LIMIT :lim"),
            {**params, "after": after, "start": start, "project": PERSONAL_PROJECT,
             "lim": limit, "kinds": kinds})).mappings().all()
    return [dict(r) for r in rows]


async def _save(row: dict, block: str, report: Report) -> None:
    meta = {"media_text": "ok" if block else "none"}
    async with get_session() as s:
        res = (await s.execute(_APPLY, {"id": row["id"], "block": block, "accounts": _accounts(),
                                        "meta": json.dumps(meta)})).first()
        if res is not None and block:
            report.facts_added += await save_facts(s, row["id"], row["occurred_at"],
                                                   extract_facts(res[0]))
        await s.commit()


async def run(apply: bool, months: int = 12, limit: int | None = None, pause: float = 1.0,
              images: bool = False, vision=None, fetch=download) -> Report:
    """Медиа WhatsApp личных аккаунтов за `months` месяцев без `media_text`.

    `images=False` по умолчанию: картинки уходят на внешнюю модель (vision) только по
    явному положительному флагу `--vision`; без него обрабатываются одни документы."""
    report = Report(apply=apply)
    kinds = ["document", "image"] if images else ["document"]  # image — только с --vision
    if vision is None:
        from media_worker.recognize import _recognize_photo

        async def vision(b64: str, mime: str) -> str:
            return await _recognize_photo(b64, mime)
    start, after = utc_naive_now() - timedelta(days=30 * months), 0
    while limit is None or report.selected < limit:
        size = 50 if limit is None else min(50, limit - report.selected)
        rows = await _select(after, start, size, kinds)
        if not rows:
            return report
        for row in rows:
            after = row["id"]
            report.selected += 1
            kind = (row["metadata"] or {}).get("media_kind", "?")
            report.kinds[kind] = report.kinds.get(kind, 0) + 1
            if not apply:  # пробный прогон ничего не скачивает и не гоняет vision
                continue
            if not await eligible(row["id"]):  # статус сменился после отбора
                report.skipped_changed += 1
                continue
            try:
                data = await fetch(row["source_event_id"], row["account"])
            except (ValueError, httpx.HTTPError) as e:
                # Файл протух или удалён: запомнить, чтобы не стучаться каждый прогон.
                report.skipped_download += 1
                await _save_failed(row, str(e)[:80])
                continue
            async def guarded(b64: str, mime: str, _id: int = row["id"]) -> str:
                # Скачивание могло занять десятки секунд: снова проверяем прямо перед
                # передачей картинки внешней модели.
                if not await eligible(_id):
                    raise Changed
                return await vision(b64, mime)

            try:
                block = await read_media(row, data, guarded)
            except Changed:
                report.skipped_changed += 1
                continue
            except Exception as e:  # noqa: BLE001 — vision временно недоступен: без метки, в след. прогон
                report.failed += 1
                log.warning("событие %s: %s", row["id"], e)
                continue
            report.recognized += bool(block)
            report.no_text += not block
            await _save(row, block or "", report)
            await asyncio.sleep(pause)
    return report


async def _save_failed(row: dict, reason: str) -> None:
    async with get_session() as s:
        await s.execute(_FAILED, {"id": row["id"], "accounts": _accounts(), "meta": json.dumps({"media_text": "unavailable",
                                                  "media_text_error": reason})})
        await s.commit()
