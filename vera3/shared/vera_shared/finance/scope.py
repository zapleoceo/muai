"""Личный контур Финансов — один источник правды для обзора и Входящих (F4).

Подтверждены: счета Mono из документа finance_mono «self» и из подключений, которые владелец отметил своими
(`account_owner: self` в документе, ставит `mono_owner`), и Bybit только для текущего ключа
(`bybit:<область>`); нет ключа — нет Bybit. Ссылка счёта — fin_accounts.provider_ref.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc

POSTING_KINDS = ("statement", "card", "deposit", "withdrawal")  # fin_postings: деньги счёта с внешним миром
MONO_STORE = "finance_mono"
OWNER_DOC = "self"
OWNER_FIELD = "account_owner"


def is_own(doc: dict[str, Any]) -> bool:
    """Деньги подключения принадлежат владельцу, на кого бы ни была оформлена карта."""
    return OWNER_DOC in (doc.get("id"), doc.get(OWNER_FIELD))


def confirmed_refs(mono_docs: list[dict[str, Any]], bybit_scope: str) -> set[str]:
    refs = {"mono:" + key for doc in mono_docs if is_own(doc) for key in doc.get("accounts", {})}
    if bybit_scope:
        refs.add("bybit:" + bybit_scope)
    return refs


async def mono_docs() -> list[dict[str, Any]]:
    async with get_session() as s:
        rows = (await s.execute(select(Doc.id, Doc.body).where(Doc.kind == MONO_STORE))).all()
    return [{**body, "id": ident} for ident, body in rows]
