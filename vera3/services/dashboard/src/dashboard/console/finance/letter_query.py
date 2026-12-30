"""Какие события Финансы читают: разрешённые владельцем пары источника и аккаунта, личный проект, письма с суммой."""
from __future__ import annotations

from datetime import UTC, date, datetime, time

from sqlalchemy import String, cast, func, or_, select, tuple_
from vera_shared.db.models import EventRow as E
from vera_shared.money.amounts import CODES
from vera_shared.money.finance_scope import finance_scope
from vera_shared.projects.source_identity import (
    VERANDA_MAIL_FIELDS,
    veranda_mail_pattern,
)

from dashboard.console.finance import bidv, receipt
from dashboard.console.finance.letter_words import SIGNALS
from dashboard.console.studio_team import state as st


def _scope() -> set[tuple[str, str]]:
    return finance_scope()


def enabled() -> bool:
    return bool(_scope())


def _bank_receipt():
    """Официальное банковское уведомление BIDV по отправителю и теме. Чей счёт, решает разбор письма, не запрос."""
    return ((E.source == "gmail") & func.lower(E.metadata_["from"].as_string()).regexp_match(bidv.SENDER)
            & E.metadata_["subject"].as_string().regexp_match(bidv.SUBJECT))


def _source_scope():
    """Shared owner-allowed sources and Veranda exclusion."""
    headers = [E.metadata_[key].as_string() for key in VERANDA_MAIL_FIELDS]
    pattern = veranda_mail_pattern()
    excluded = or_(*(func.lower(func.coalesce(value, "")).regexp_match(pattern)
                     for value in headers))
    return (tuple_(E.source, E.account).in_(sorted(_scope())), or_(E.source != "gmail", ~excluded))


def permitted():
    """Personal project only: gap statistics cannot verify ownership without parsing."""
    return (E.project == "personal", *_source_scope())


def _candidate_permitted():
    """Cross-project bank candidates are admitted only for exact own-account extraction."""
    return (or_(E.project == "personal", _bank_receipt()), *_source_scope())


def _signals():
    # Use the same financial attachment predicate for selection and coverage.
    money = r"(?i)(?:[0-9]\s*(?:" + CODES + r")|(?:" + CODES + r")\s*[0-9])"
    text = E.content_text.regexp_match(money)
    attachment = cast(E.content_extra["attachments"], String)
    financial = r"(?i)(?:" + "|".join(pattern for _, pattern in SIGNALS) + ")"
    return text, financial, attachment.regexp_match(money) & attachment.regexp_match(financial)


def with_money():
    """Письма с суммой: без неё письмо ни в один список Финансов не попадает."""
    text, _, attachment = _signals()
    return text | func.coalesce(attachment, False)


def query():
    # Load only allowed accounts: cross-project mail must have exact bank headers.
    text, financial, attachment = _signals()
    return select(E.id, E.source, E.account, E.project, E.occurred_at.label("at"),
                  E.metadata_.label("meta"), E.triage_metadata.label("triage"),
                  E.content_extra.label("extra"), E.content_text.label("content")).where(
        E.triage_status == "done", *_candidate_permitted(),
        or_(text & E.content_text.regexp_match(financial), text & E.metadata_["subject"].as_string().regexp_match(financial),
            attachment))


def received(left: datetime, right: datetime):
    """Период писем. Кто называет день оплаты в тексте или вложении, берётся с запасом: месяц строки определяет этот день."""
    named = or_(*(text.regexp_match(receipt.DAYS) for text in (
        E.content_text, E.metadata_["subject"].as_string(), cast(E.content_extra["attachments"], String))),
                (E.source == "gmail") & func.lower(E.metadata_["from"].as_string()).regexp_match(bidv.SENDER))
    return or_((E.occurred_at >= left) & (E.occurred_at < right),
               named & (E.occurred_at >= left - receipt.EARLY) & (E.occurred_at < right + receipt.LATE))


def month_letters(start: date, end: date, book: list[dict]):
    """Письма месяца: по дате и по проводкам, которые владелец отнёс к этому месяцу."""
    left, right = (datetime.combine(d, time(), st.TZ).astimezone(UTC).replace(tzinfo=None) for d in (start, end))
    ids = {int(r["id"].split("-")[1]) for r in book if r["id"].startswith("evt-") and not r["archived"]
           and not r.get("reopened") and start.isoformat() <= r["day"] < end.isoformat()}
    return query().where(or_(received(left, right), E.id.in_(ids)))


def new_bank_letters(start: date, end: date, since: datetime):
    """Две границы нужны при дозагрузке архива и запоздалом завершении разбора."""
    return month_letters(start, end, []).where(_bank_receipt(), E.received_at >= since, E.occurred_at >= since).order_by(E.id)
