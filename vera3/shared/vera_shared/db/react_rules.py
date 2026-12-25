"""CRUD for the owner's reaction rules. Validation lives here so every writer gets it."""
from __future__ import annotations

from dataclasses import dataclass, fields
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import delete, select

from vera_shared.db.engine import get_session
from vera_shared.db.models_react import DEFAULT_TZ, TelegramReactRule
from vera_shared.owner_mail.box import Letter, post_all
from vera_shared.telegram_react.settings import MIN_DIGEST_MINUTES, URGENT_PRIVATE
from vera_shared.timeutil import utc_naive_now

ACTIONS = ("none", "notify", "digest", "draft")
CHAT_KINDS = ("private", "group", "channel")
MAX_RULES = 100


class RuleInvalid(ValueError):
    pass


@dataclass(frozen=True)
class Rule:
    id: int
    name: str
    enabled: bool
    priority: int
    chat_ids: tuple[int, ...] | None
    sender_ids: tuple[int, ...] | None
    chat_kinds: tuple[str, ...] | None
    keywords: tuple[str, ...] | None
    weekdays: tuple[int, ...] | None
    hour_from: int | None
    hour_to: int | None
    tz: str
    action: str
    digest_minutes: int | None
    instructions: str | None
    allow_llm: bool

    def view(self) -> dict[str, Any]:
        return {f.name: list(v) if isinstance(v := getattr(self, f.name), tuple) else v
                for f in fields(self)}


def _tuple(value: list | None) -> tuple | None:
    return tuple(value) if value else None


def _rule(row: TelegramReactRule) -> Rule:
    return Rule(row.id, row.name, row.enabled, row.priority, _tuple(row.chat_ids),
                _tuple(row.sender_ids), _tuple(row.chat_kinds), _tuple(row.keywords),
                _tuple(row.weekdays), row.hour_from, row.hour_to, row.tz, row.action,
                row.digest_minutes, row.instructions, row.allow_llm)


def validate(values: dict[str, Any]) -> dict[str, Any]:
    if values.get("action") not in ACTIONS:
        raise RuleInvalid(f"action must be one of {ACTIONS}")
    if not (values.get("name") or "").strip():
        raise RuleInvalid("name is required")
    try:
        ZoneInfo(values.get("tz") or DEFAULT_TZ)
    except (ZoneInfoNotFoundError, ValueError):
        raise RuleInvalid("tz must be an IANA zone like Asia/Ho_Chi_Minh") from None
    for kind in values.get("chat_kinds") or ():
        if kind not in CHAT_KINDS:
            raise RuleInvalid(f"chat_kinds must be among {CHAT_KINDS}")
    if any(d not in range(7) for d in values.get("weekdays") or ()):
        raise RuleInvalid("weekdays are 0 (Monday) .. 6 (Sunday)")
    for hour in ("hour_from", "hour_to"):
        if values.get(hour) is not None and values[hour] not in range(24):
            raise RuleInvalid(f"{hour} must be 0..23")
    if values.get("instructions") == URGENT_PRIVATE and (
        values["action"] != "notify" or values.get("allow_llm")
        or tuple(values.get("chat_kinds") or ()) != ("private",)
    ):
        raise RuleInvalid("local suggestions require private notify without allow_llm")
    if values["action"] == "digest" and (values.get("digest_minutes") or 0) < MIN_DIGEST_MINUTES:
        raise RuleInvalid(f"digest needs digest_minutes >= {MIN_DIGEST_MINUTES}")
    keywords = [k.strip().lower() for k in values.get("keywords") or () if k.strip()]
    return {**values, "keywords": keywords or None, "tz": values.get("tz") or DEFAULT_TZ}


async def list_rules() -> list[Rule]:
    async with get_session() as db:
        rows = (await db.scalars(select(TelegramReactRule).order_by(
            TelegramReactRule.priority, TelegramReactRule.id))).all()
        return [_rule(r) for r in rows]


async def enabled_rules() -> list[Rule]:
    return [r for r in await list_rules() if r.enabled]


_SCOPE = ("enabled", "chat_ids", "sender_ids", "chat_kinds", "keywords", "weekdays",
          "hour_from", "hour_to", "tz")
_DEFAULTS = {"enabled": True, "tz": DEFAULT_TZ}


def _sends_more_to_model(old: TelegramReactRule | None, new: dict[str, Any]) -> bool:
    """Owner hears whenever a rule starts, or keeps but re-scopes, feeding chats to a model."""
    if not new.get("allow_llm"):
        return False
    if old is None or not old.allow_llm:
        return True
    return any(getattr(old, key) != new.get(key, _DEFAULTS.get(key)) for key in _SCOPE)


async def set_rule(rule_id: int | None = None, **values: Any) -> Rule:
    """Create (rule_id None) or replace a rule; raises RuleInvalid, LookupError."""
    clean = validate(values)
    now = utc_naive_now()
    async with get_session() as db:
        if rule_id is None:
            if len((await db.scalars(select(TelegramReactRule.id))).all()) >= MAX_RULES:
                raise RuleInvalid(f"at most {MAX_RULES} rules")
            row = TelegramReactRule(created_at=now, updated_at=now, **clean,
                                    llm_notice_due=_sends_more_to_model(None, clean))
            db.add(row)
        else:
            row = await db.get(TelegramReactRule, rule_id)
            if row is None:
                raise LookupError(f"rule {rule_id} not found")
            if _sends_more_to_model(row, clean):
                row.llm_notice_due = True
            for key, value in clean.items():
                setattr(row, key, value)
            row.updated_at = now
        await db.flush()
        return _rule(row)


async def llm_notices_due() -> list[Rule]:
    async with get_session() as db:
        rows = (await db.scalars(select(TelegramReactRule).where(
            TelegramReactRule.llm_notice_due.is_(True)).order_by(TelegramReactRule.id))).all()
        return [_rule(r) for r in rows]


async def llm_notice_posted(rule_id: int, letter: Letter) -> None:
    async with get_session() as db:
        row = await db.get(TelegramReactRule, rule_id, with_for_update=True)
        if row is not None and row.llm_notice_due:
            row.llm_notice_due = False
            await post_all(db, [letter], utc_naive_now())


async def delete_rule(rule_id: int) -> bool:
    async with get_session() as db:
        done = await db.execute(delete(TelegramReactRule).where(TelegramReactRule.id == rule_id))
        return done.rowcount == 1
