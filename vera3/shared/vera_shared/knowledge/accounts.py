"""Реестр источников для слоя знаний: что включено, отозвано и к какому контуру относится.

Состояние берётся из таблиц подключений. Источника в них нет и он не свой — в реестр не попадает,
и `scope.origin_allowed` ему отказывает. Токены и сессии отсюда не читаются.
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from contextlib import nullcontext
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from vera_shared.db.engine import get_session
from vera_shared.db.models import ProjectMembershipRow
from vera_shared.db.models_sources import (
    GmailAccountRow,
    InstagramSessionRow,
    SlackAuthRow,
    TrelloBoardRow,
)
from vera_shared.knowledge.planner import Pair
from vera_shared.knowledge.scope import Origin, Reader, SourceScope, origin_allowed
from vera_shared.projects.rules import ACCOUNT_RULES
from vera_shared.telegram_accounts import telegram_account, telegram_slots

#: Записи самого владельца и Веры: подключения, которое можно выключить, у них нет.
OWN_SOURCES = frozenset({"vera_chat", "vera_memory", "claude", "claude_chat", "dot", "perplexity",
                         "voice", "voice_command", "manual"})
WORK_CONTOUR = "itstep"
#: Старые события телеграма записаны без аккаунта: тогда он был один.
_DEFAULT_ACCOUNT = {"telegram": "userbot"}


@dataclass(frozen=True)
class Link:
    enabled: bool
    revoked: bool = False


def _matches(pattern: str, value: str) -> bool:
    """То же, что `value ILIKE pattern` в правилах проектов."""
    parts = (".*" if ch == "%" else "." if ch == "_" else re.escape(ch) for ch in pattern)
    return re.fullmatch("".join(parts), value, re.IGNORECASE | re.DOTALL) is not None


@dataclass(frozen=True)
class SourceAccounts:
    """Снимок подключений на один проход. Аккаунт здесь — `events_view.scope_account`, у Trello это доска."""
    links: dict[Pair, Link] = field(default_factory=dict, repr=False)
    work: tuple[str, ...] = field(default=(), repr=False)

    def _link(self, source: str, account: str) -> Link | None:
        if source in OWN_SOURCES:
            return Link(enabled=True)
        return self.links.get((source, (account or _DEFAULT_ACCOUNT.get(source, "")).casefold()))

    def registry(self, pairs: Iterable[Pair]) -> dict[Pair, SourceScope]:
        found: dict[Pair, SourceScope] = {}
        for source, account in set(pairs):
            if link := self._link(source, account):
                work = bool(account) and any(_matches(p, account) for p in self.work)
                found[(source, account)] = SourceScope(
                    source, account, link.enabled, link.revoked, WORK_CONTOUR if work else None)
        return found

    def is_open(self, source: str, account: str | None) -> bool:
        """Можно ли брать событие в очередь: то же правило, что у владельца при чтении."""
        pair = (source, account or "")
        return origin_allowed(Origin(source, account, None), Reader.OWNER, self.registry([pair]))


async def load_accounts(session: AsyncSession | None = None) -> SourceAccounts:
    """`session` — состояние подключений той же транзакции, в которой по нему принимают решение."""
    links: dict[Pair, Link] = {
        ("telegram", telegram_account(slot.id)): Link(slot.active) for slot in await telegram_slots(session)}
    async with nullcontext(session) if session else get_session() as s:
        for email, active, stale in await s.execute(select(
                GmailAccountRow.email, GmailAccountRow.is_active, GmailAccountRow.needs_reauth)):
            links[("gmail", email.casefold())] = Link(active, revoked=stale)
        for name, active in await s.execute(select(
                InstagramSessionRow.username, InstagramSessionRow.is_active)):
            links[("instagram", name.casefold())] = Link(active)
        for team, user, active in await s.execute(select(
                SlackAuthRow.team_name, SlackAuthRow.username, SlackAuthRow.is_active)):
            links[("slack", f"{team or 'slack'}/{user or 'me'}".casefold())] = Link(active)
        for board, active in await s.execute(select(TrelloBoardRow.board_id, TrelloBoardRow.is_active)):
            links[("trello", board.casefold())] = Link(active)
        members = (await s.scalars(select(ProjectMembershipRow.key).where(
            ProjectMembershipRow.project == WORK_CONTOUR, ProjectMembershipRow.kind == "account"))).all()
    return SourceAccounts(links, (*ACCOUNT_RULES[WORK_CONTOUR], *members))
