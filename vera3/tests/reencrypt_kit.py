"""Все места с шифртекстом TOKEN_SECRET и их проверка: общие для SQLite и Postgres. Секреты придуманы."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import reencrypt_tokens as script
from sqlalchemy import select
from vera_shared import crypto
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleSecretRow
from vera_shared.db.models_console import ConsoleStudioItemRow as Item
from vera_shared.db.models_sources import (
    GmailAccountRow,
    InstagramSessionRow,
    SlackAuthRow,
    TelegramSessionRow,
)

OLD = "synthetic-token-secret"
HUB = "synthetic-hub-key-0123456789abcdef"
KEY_1 = "1:" + "a1" * 32
KEY_2 = "2:" + "b2" * 32
PLAIN = ("gmail-refresh", "gmail-access", "tg-session", "ig-session", "slack-token", "cf-token", "mono-token",
         "spooled", "stuck")
FILES = ("unsaved/primary/1_1.msg", "unsaved/primary/stuck/1_2.msg")


def _swap_elsewhere(draft: Path, path: Path) -> None:
    """Вне Linux нет renameat2: замена с проверкой, гонку проверяет только Linux."""
    path.stat()
    draft.replace(path)
    draft.touch()


if sys.platform != "linux":
    script._swap = _swap_elsewhere


def keys(monkeypatch, write: str = "", read: str = "", token_secret: str = OLD) -> None:
    monkeypatch.setenv("TOKEN_SECRET", token_secret)
    monkeypatch.setenv("TOKEN_STORAGE_KEY", write)
    monkeypatch.setenv("TOKEN_STORAGE_KEY_READ", read)


async def seed(sessions: Path) -> None:
    refresh = crypto.encrypt("gmail-refresh")
    async with get_session() as s:
        s.add_all([
            GmailAccountRow(id=1, email="box@mine.example", refresh_token_enc=refresh,
                            access_token_enc=crypto.encrypt("gmail-access")),
            Item(kind="gmail_grant", id="1", body={"token": crypto.fingerprint(refresh)}),
            TelegramSessionRow(id=1, phone="+10000000001", session_string_enc=crypto.encrypt("tg-session")),
            TelegramSessionRow(id=2, phone="+10000000002", session_string_enc="", is_active=False),
            InstagramSessionRow(id=1, username="someone", session_json_enc=crypto.encrypt("ig-session")),
            SlackAuthRow(id=1, team_id="T1", token_enc=crypto.encrypt("slack-token")),
            ConsoleSecretRow(name="cloudflare_analytics", value_enc=crypto.encrypt("cf-token"), generation=4),
            ConsoleSecretRow(name="gmail_consent", value_enc=None, generation=2),
            ConsoleSecretRow(name="hub_oauth:7", value_enc=crypto.encrypt("hub-login", secret=HUB), generation=1),
            Item(kind="finance_mono", id="self", body={"encrypted": crypto.encrypt("mono-token"), "due": 5}),
        ])
    for name, plain in zip(FILES, PLAIN[-2:], strict=True):
        path = sessions / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(crypto.encrypt(plain), encoding="ascii")


async def stored(sessions: Path) -> list[str]:
    """Шифртексты в порядке PLAIN."""
    async with get_session() as s:
        box = await s.get(GmailAccountRow, 1)
        rows = [box.refresh_token_enc, box.access_token_enc,
                (await s.get(TelegramSessionRow, 1)).session_string_enc,
                (await s.get(InstagramSessionRow, 1)).session_json_enc,
                (await s.get(SlackAuthRow, 1)).token_enc,
                (await s.get(ConsoleSecretRow, "cloudflare_analytics")).value_enc,
                (await s.get(Item, ("finance_mono", "self"))).body["encrypted"]]
    return rows + [(sessions / name).read_text("ascii") for name in FILES]


async def readable(sessions: Path) -> bool:
    return tuple(crypto.decrypt(value) for value in await stored(sessions)) == PLAIN


async def untouched() -> dict:
    """Что перешифровка менять не должна, и право Gmail, которое должна сохранить."""
    async with get_session() as s:
        box, grant = await s.get(GmailAccountRow, 1), await s.get(Item, ("gmail_grant", "1"))
        secrets = {r.name: r.generation for r in await s.scalars(select(ConsoleSecretRow))}
        hub = (await s.get(ConsoleSecretRow, "hub_oauth:7")).value_enc
        return {"grant": grant.body["token"] == crypto.fingerprint(box.refresh_token_enc), "generations": secrets,
                "hub": crypto.decrypt(hub, secret=HUB), "due": (await s.get(Item, ("finance_mono", "self"))).body["due"]}


KEPT = {"grant": True, "generations": {"cloudflare_analytics": 4, "gmail_consent": 2, "hub_oauth:7": 1},
        "hub": "hub-login", "due": 5}


def says_nothing_secret(output: str, values: list[str]) -> bool:
    secrets = [*PLAIN, OLD, HUB, KEY_1[2:], KEY_2[2:], *values, *(v.rsplit(":", 1)[-1] for v in values)]
    return not any(secret in output for secret in secrets)
