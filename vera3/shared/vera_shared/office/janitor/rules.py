"""Решения сторожа брошенных карточек: чистая функция, время и статусы PR — аргументами.

Одна карточка — не больше одного вердикта, по старшинству:
1. все PR из карточки влиты и выкачены — предложить закрыть (done);
2. в заметке/шаге/прогрессе записана отмена — предложить закрыть (cancelled);
3. в тексте «ждёт решения X», а ожидания нет — поставить waiting с decision_owner;
4. держатель пропал (аренда истекла давно, прогресса после неё нет) — вернуть в пул.
Закрывать сторож не умеет вовсе: закрытие — только владелец или создатель.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from vera_shared.office.janitor.prs import PrRef, PrStatus
from vera_shared.room.attention import humanize

PROPOSE_CLOSE, SET_WAITING, RETURN_TO_POOL = (
    "janitor_propose_close", "janitor_set_waiting", "janitor_return_to_pool")
VERDICTS = (PROPOSE_CLOSE, SET_WAITING, RETURN_TO_POOL)
VERDICT_RU = {PROPOSE_CLOSE: "предложение закрыть", SET_WAITING: "ожидание решения",
              RETURN_TO_POOL: "возврат в пул"}

UNASSIGNED_AFTER = timedelta(hours=6)
HOLDER_GONE_AFTER = timedelta(hours=6)
QUIET_BEFORE_CLOSE = timedelta(hours=1)  # держатель мог только что влить и ещё дописывает
WAIT_FOR = timedelta(days=3)
OWNER_LABEL = "owner"
QUOTE_CHARS = 120

#: «не отменена», «отмена не нужна» — не отмена; поэтому только формы-утверждения
_CANCEL = re.compile(
    r"(?<!не )(?:отмен[её]н[аоы]?|отменил[аи]?|снят[аоы]? владельцем)\b"
    r"|\b(?:владелец|дима) отменил|\bcancell?ed by (?:the )?owner\b", re.IGNORECASE)
_WAIT_LABEL = re.compile(r"waiting_decision_owner\s*=\s*([A-Za-z0-9_.-]{1,64})")
_WAIT_TEXT = re.compile(
    r"жд[её]т (?:решения|подтверждения|ответа) (?:владельца|димы)", re.IGNORECASE)
SKIP_STATES = frozenset({"done", "cancelled", "needs_owner", "recovery_hold", "paused",
                         "handoff_pending", "answered", "blocked"})


@dataclass(frozen=True)
class CardFacts:
    room: str
    task_id: str
    status: str
    state: str  # состояние attention: сторож не трогает паузу, вопрос владельцу, recover
    holder: str | None
    fencing_token: int
    lease_until: datetime | None
    updated_at: datetime
    last_progress_at: datetime | None
    waiting_until: datetime | None
    attested: bool
    texts: tuple[str, ...]  # заметка, следующий шаг, последний прогресс — в этом порядке
    prs: tuple[tuple[PrRef, PrStatus | None], ...] = ()  # None — статус узнать не удалось


@dataclass(frozen=True)
class Verdict:
    kind: str
    reason: str
    key: str  # отпечаток: один и тот же вердикт по той же причине не повторяется
    evidence: dict[str, Any] = field(default_factory=dict)
    close_as: str | None = None
    decision_owner: str | None = None


def _quote(text: str, match: re.Match[str]) -> str:
    start = max(match.start() - 40, 0)
    piece = " ".join(text[start:start + QUOTE_CHARS].split())
    return piece if start == 0 else "…" + piece


def _last_activity(f: CardFacts) -> datetime:
    return max(t for t in (f.updated_at, f.last_progress_at) if t is not None)


def _prs_done(f: CardFacts, now: datetime) -> Verdict | None:
    if not f.prs or any(st is None or not st.deployed for _, st in f.prs):
        return None
    if now - _last_activity(f) < QUIET_BEFORE_CLOSE:
        return None
    names = ", ".join(ref.short for ref, _ in f.prs)
    evidence = {"prs": [{"pr": ref.short, "url": ref.url, "merge_sha": st.merge_sha,
                         "deploy_run": st.deploy_run_url}
                        for ref, st in f.prs if st is not None]}
    word = "влит и выкачен" if len(f.prs) == 1 else "влиты и выкачены"
    return Verdict(PROPOSE_CLOSE, f"{names} {word}", f"prs:{names}", evidence, close_as="done")


def _cancelled(f: CardFacts) -> Verdict | None:
    for text in f.texts:
        if match := _CANCEL.search(text):
            quote = _quote(text, match)
            return Verdict(PROPOSE_CLOSE, f"в карточке записана отмена: «{quote}»",
                           f"cancel:{quote}", {"quote": quote}, close_as="cancelled")
    return None


def _waiting(f: CardFacts, now: datetime) -> Verdict | None:
    if f.waiting_until is not None and f.waiting_until > now:
        return None
    for text in f.texts:
        label = _WAIT_LABEL.search(text)
        if label or _WAIT_TEXT.search(text):
            who = label.group(1) if label else OWNER_LABEL
            return Verdict(SET_WAITING, f"ждёт решения {who}, а ожидание не поставлено",
                           f"wait:{who}", decision_owner=who)
    return None


def _holder_gone(f: CardFacts, now: datetime) -> Verdict | None:
    if f.status != "in_progress" or f.holder is None or f.lease_until is None:
        return None
    if f.lease_until > now - HOLDER_GONE_AFTER:
        return None
    if f.last_progress_at is not None and f.last_progress_at >= f.lease_until:
        return None
    gone = humanize(now - f.lease_until)
    return Verdict(RETURN_TO_POOL, f"держатель {f.holder} пропал: аренда истекла {gone} назад",
                   f"pool:{f.fencing_token}:{f.lease_until.isoformat()}",
                   {"holder": f.holder, "lease_until": f.lease_until.isoformat()})


def decide(f: CardFacts, now: datetime) -> Verdict | None:
    if f.attested or f.state in SKIP_STATES or f.status not in ("open", "in_progress"):
        return None
    return _prs_done(f, now) or _cancelled(f) or _waiting(f, now) or _holder_gone(f, now)


def is_candidate(status: str, holder: str | None, lease_until: datetime | None,
                 updated_at: datetime, has_marks: bool, now: datetime) -> bool:
    """Кого вообще смотреть: давно ничейные, без живой аренды, и все с PR/отменой/ожиданием."""
    if status not in ("open", "in_progress"):
        return False
    if has_marks:
        return True
    if holder is None:
        return now - updated_at >= UNASSIGNED_AFTER
    return lease_until is not None and lease_until <= now - HOLDER_GONE_AFTER


def has_marks(texts: tuple[str, ...]) -> bool:
    return any(_CANCEL.search(t) or _WAIT_LABEL.search(t) or _WAIT_TEXT.search(t)
               for t in texts)
