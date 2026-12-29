#!/usr/bin/env python
"""Перешифровка сохранённых токенов ключом, которым службы пишут сейчас (docs/security.md).

    docker exec -i vera3-ingestor-telegram python - < scripts/reencrypt_tokens.py          # показ
    docker exec -i vera3-ingestor-telegram python - --apply < scripts/reencrypt_tokens.py  # запись

Только в ingestor-telegram: кроме базы нужен том с недосохранёнными сообщениями.
Есть TOKEN_STORAGE_KEY — всё переводится на него, нет — обратно на TOKEN_SECRET (откат).
Каждая запись меняется отдельно и только после проверки, что новая читается. Обрыв оставляет
каждую запись целой, старой или новой; повторный запуск берёт только оставшиеся.
Значения, шифртекст и тексты чужих ошибок не печатаются.
"""
from __future__ import annotations

import argparse
import asyncio
import ctypes
import os
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cryptography.fernet import InvalidToken
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from vera_shared import crypto
from vera_shared.db.engine import allow_longer, close_engine, get_session, init_engine
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_hub import HubUpstreamRow
from vera_shared.db.models_room_events import RoomEventSubscriptionRow
from vera_shared.db.models_room_oauth import RoomOAuthClient
from vera_shared.db.models_sources import (
    GmailAccountRow,
    InstagramSessionRow,
    SlackAuthRow,
    TelegramSessionRow,
)

#: Замок документов Студии (`studio_team/repo.py`): под ним пульт пишет документ Mono.
STUDIO_LOCK = 0x5653_5455_4449_4F
LOCK_WAIT_S = 60
DRAFT = ".rekey"
UNREADABLE, DB_FAULT, FILE_FAULT = "не читается", "сбой базы", "сбой файла"


@dataclass(frozen=True)
class Place:
    model: Any
    column: str
    key: str = ""        # имя внутри JSON
    where: Any = None

    @property
    def name(self) -> str:
        return f"{self.model.__tablename__}.{self.column}" + (f"[{self.key}]" if self.key else "")

    def read(self, row: Any) -> str | None:
        value = getattr(row, self.column)
        return value.get(self.key) if self.key else value

    def write(self, row: Any, value: str) -> None:
        setattr(row, self.column, {**getattr(row, self.column), self.key: value} if self.key else value)


_name = ConsoleSecretRow.name
_other_key = _name.in_(("duet_wake", "office_cloud_claude")) | _name.startswith("hub_oauth:", autoescape=True)

PLACES = (
    Place(GmailAccountRow, "refresh_token_enc"),
    Place(GmailAccountRow, "access_token_enc"),
    Place(TelegramSessionRow, "session_string_enc"),
    Place(InstagramSessionRow, "session_json_enc"),
    Place(SlackAuthRow, "token_enc"),
    Place(ConsoleSecretRow, "value_enc", where=~_other_key),
    Place(Item, "body", key="encrypted", where=Item.kind == "finance_mono"),
)
#: Шифртекст со своим ключом: от TOKEN_SECRET не зависит, здесь только считается.
OTHER_KEYS = (
    (Place(ConsoleSecretRow, "value_enc", where=_other_key), "HUB_SECRET_KEY, PULT_MCP_KEY"),
    (Place(HubUpstreamRow, "secret_enc"), "HUB_SECRET_KEY"),
    (Place(RoomOAuthClient, "encrypted_info"), "ROOM_OAUTH_KEY"),
    (Place(RoomEventSubscriptionRow, "encrypted_secret"), "ROOM_OAUTH_KEY"),
)


def _format(stored: str) -> str:
    """Вид записи без её содержимого."""
    parts = stored.split(":", 2)
    if parts[0] == "enc2" and len(parts) == 3 and parts[1].isdigit():
        return f"enc2:{int(parts[1])}"
    return "enc1" if parts[0] == "enc1" else "без шифра"


def _renewed(stored: str) -> str | None:
    """Новый шифртекст, проверенный чтением; None — запись уже на нужном ключе."""
    if not crypto.is_encrypted(stored):
        raise InvalidToken("no enc prefix")
    plain = crypto.decrypt(stored)
    if stored.startswith(crypto.write_prefix()):
        return None
    fresh = crypto.encrypt(plain)
    if crypto.decrypt(fresh) != plain:
        raise InvalidToken("re-encrypted value does not match")
    return fresh


def _handle(stored: str, tally: Counter[str], save: Callable[[str], None]) -> bool:
    tally["всего"] += 1
    tally[_format(stored)] += 1
    try:
        fresh = _renewed(stored)
    except (InvalidToken, ValueError) as exc:  # тексты этих ошибок пишет crypto, значений в них нет
        tally[f"{UNREADABLE} ({exc})"] += 1
        return False
    if fresh is None:
        return False
    save(fresh)
    return True


async def _keep_gmail_grant(s: AsyncSession, row: GmailAccountRow, old: str) -> None:
    """Право помечать письма прочитанными привязано к отпечатку шифртекста (`gmail_oauth_repo`)."""
    grant = await s.get(Item, ("gmail_grant", str(row.id)), with_for_update=True)
    if grant and grant.body.get("token") == crypto.fingerprint(old):
        grant.body = {**grant.body, "token": crypto.fingerprint(row.refresh_token_enc)}


async def _row(place: Place, ident: Any, apply: bool, tally: Counter[str]) -> None:
    async with get_session() as s:
        if apply and place.model is Item and s.bind.dialect.name == "postgresql":
            await allow_longer(s, lock_s=LOCK_WAIT_S)
            await s.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": STUDIO_LOCK})
        row = await s.get(place.model, ident, with_for_update=apply or None)
        stored = place.read(row) if row else None
        if not stored:
            return
        seen: Counter[str] = Counter()
        changed = _handle(stored, seen, lambda fresh: place.write(row, fresh) if apply else None)
        if changed and apply and place.column == "refresh_token_enc":
            await _keep_gmail_grant(s, row, stored)
        await s.commit()
    tally.update(seen)
    if changed:
        tally["перешифровано" if apply else "перешифровать"] += 1


async def _table(place: Place, apply: bool) -> Counter[str]:
    tally: Counter[str] = Counter()
    keys = inspect(place.model).primary_key
    async with get_session() as s:
        query = select(*keys).order_by(*keys)
        idents = [tuple(r) for r in await s.execute(query if place.where is None else query.where(place.where))]
    for ident in idents:
        try:
            await _row(place, ident, apply, tally)
        except SQLAlchemyError:
            tally[DB_FAULT] += 1
    return tally


def _swap(draft: Path, path: Path) -> None:
    """Обмен файлов одним действием (Linux, RENAME_EXCHANGE). Нет `path` — FileNotFoundError:
    обычная замена вернула бы на диск сообщение, которое служба уже сохранила и удалила."""
    here, exchange = -100, 2
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(here, os.fsencode(draft), here, os.fsencode(path), exchange):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _replace(path: Path, value: str) -> None:
    before, draft = path.stat(), path.with_name(path.name + DRAFT)
    with draft.open("w", encoding="ascii") as file:
        file.write(value)
        file.flush()
        os.fsync(file.fileno())
    os.utime(draft, ns=(before.st_atime_ns, before.st_mtime_ns))  # по возрасту файла служба сдаётся
    try:
        _swap(draft, path)
    finally:
        draft.unlink()  # после обмена здесь прежний шифртекст


def _files(folder: Path, apply: bool) -> Counter[str]:
    """Сообщения Telegram, которые ждут базу (`message_spool.py`), вместе с отложенными в stuck."""
    tally: Counter[str] = Counter()
    if apply:
        for draft in folder.rglob("*.msg" + DRAFT):
            draft.unlink(missing_ok=True)
    for path in sorted(folder.rglob("*.msg")):
        try:
            stored = path.read_text("ascii")
            if _handle(stored, tally, lambda fresh, path=path: _replace(path, fresh) if apply else None):
                tally["перешифровано" if apply else "перешифровать"] += 1
        except FileNotFoundError:
            continue
        except (OSError, UnicodeError):
            tally[FILE_FAULT] += 1
    return tally


async def _count(place: Place) -> int:
    query = select(func.count()).where(func.coalesce(getattr(place.model, place.column), "") != "")
    async with get_session() as s:
        return await s.scalar(query if place.where is None else query.where(place.where)) or 0


def _line(name: str, tally: Counter[str]) -> str:
    return f"{name}: " + (", ".join(f"{k} {n}" for k, n in tally.items()) or "пусто")


async def run(apply: bool, sessions: Path) -> int:
    """0 — всё читается; 1 — остались нечитаемые записи или сбои."""
    print(f"Режим: {'запись' if apply else 'показ'}. Пишем в формате {crypto.write_prefix().rstrip(':')}")
    total: Counter[str] = Counter()
    for place in PLACES:
        tally = await _table(place, apply)
        total += tally
        print(_line(place.name, tally))
    tally = await asyncio.to_thread(_files, sessions / "unsaved", apply)
    total += tally
    print(_line("файлы unsaved/*.msg", tally))
    for place, key in OTHER_KEYS:
        print(f"{place.name}: {await _count(place)} на своём ключе ({key}), не трогаем")
    print(_line("Итого", total))
    return int(any(k.startswith((UNREADABLE, DB_FAULT, FILE_FAULT)) for k in total))


async def _main(apply: bool) -> int:
    sessions = Path(os.environ.get("TELEGRAM_SESSION_DIR") or "/nonexistent")
    if not sessions.is_dir():
        print("Нет папки TELEGRAM_SESSION_DIR: запускайте в ingestor-telegram, иначе файлы останутся "
              "на прежнем ключе", file=sys.stderr)
        return 2
    try:
        await init_engine()
        return await run(apply, sessions)
    except crypto.StorageKeyError as exc:
        print(f"Ключи хранения: {exc}", file=sys.stderr)
    except Exception as exc:  # noqa: BLE001 — текст ошибки базы содержит параметры запроса
        print(f"Остановлено: {type(exc).__name__}. Запустите ещё раз", file=sys.stderr)
    finally:
        await close_engine()
    return 2


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Перешифровка сохранённых токенов")
    parser.add_argument("--apply", action="store_true", help="записать; без ключа только показ")
    sys.exit(asyncio.run(_main(parser.parse_args().apply)))
