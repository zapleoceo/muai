"""Bounded lookup of an already settled personal legacy debt; a source match is not a repayment link."""
from __future__ import annotations

from datetime import date
from decimal import Decimal, InvalidOperation

from sqlalchemy import Numeric, cast, func, select
from vera_shared.db.engine import get_session
from vera_shared.db.models_console import ConsoleStudioItemRow as Doc
from vera_shared.inbox import read_policy
from vera_shared.login_codes import CODES
from vera_shared.money.amounts import MONEY, parse_money
from vera_shared.money.finance_scope import finance_scope
from vera_shared.projects.source_identity import is_sepay_sender
from vera_shared.redact_view import redact_view

from dashboard.console.finance import ledger, letter_read, letter_words
from dashboard.console.financier import pair_sources
from dashboard.console.financier.suggestions import fingerprint

LIMIT = 5
MAX_TEXT = 4500


def answer_facts(event_id: int, answer: str | None, agent: str | None) -> list[dict]:
    """Existing money grammar supports spaces and currency signs. The answer is only search evidence."""
    if not isinstance(answer, str) or not answer or len(answer) > MAX_TEXT or CODES.search(answer):
        return []
    amounts = {value for match in MONEY.finditer(redact_view(answer)) if (value := parse_money(match))}
    if len(amounts) > LIMIT:
        return []
    return [{"key": fingerprint("legacy_answer_money", event_id, currency, amount, agent), "amount": str(amount),
             "currency": currency, "source": "completed_answer", "author_kind": "agent" if agent else "owner"}
            for currency, amount in sorted(amounts)]


def eligible(event: dict, actual_project: str | None) -> bool:
    # This is only the existing exact Finance handoff, never a query for another event.
    # The dispatcher-authorized personal route may correct an unclassified/other event.
    return (actual_project in ("personal", "other") and event.get("status") == "done"
            and (event.get("source"), event.get("account")) in finance_scope()
            and not is_sepay_sender(event["source"], event.get("meta"))
            and not read_policy.veranda_mail(event) and read_policy.visible(event))


def current_context(event: dict, actual_project: str | None, chats: set[str]) -> str | None:
    """Server-only text from the already read current handoff. It is never saved or sent to the model."""
    if not eligible(event, actual_project) or read_policy.work_source(event, chats) or read_policy.names_work(event):
        return None
    raw = event.get("content") or ""
    if not isinstance(raw, str) or len(raw) > MAX_TEXT or CODES.search(raw):
        return None
    if letter_words.SENSITIVE.search(raw) or letter_words.OUTSIDE.search(raw):
        return None
    body = raw.partition("\n---\n")[2] or raw
    return redact_view(body)


def grounded(facts: list[dict], context: str) -> list[dict]:
    amounts = {value for match in MONEY.finditer(context) if (value := parse_money(match))}
    return [fact for fact in facts if (fact["currency"], Decimal(fact["amount"])) in amounts]


def _words(value: str) -> str:
    return " ".join("".join(c.casefold() if c.isalnum() else " " for c in value).split())


def _literal_party(party: str, text: str) -> bool:
    # Exact whole bank name, not a first name, alias or fuzzy transliteration.
    name = _words(party)
    return len(name) >= 8 and len(name.split()) >= 2 and f" {name} " in f" {_words(text)} "


async def _records(amount: Decimal, currency: str) -> list[dict]:
    """Owner-written KV is still authoritative for legacy record edits, including settled debts."""
    b = Doc.body
    query = select(Doc.id, b).where(Doc.kind == ledger.STORE,
        b["kind"].as_string().in_(ledger.DEBTS), b["payer"].as_string() == "self",
        b["account_owner"].as_string() == "self", b["archived"].as_boolean().is_not(True),
        b["reopened"].as_boolean().is_not(True), b["provisional"].as_boolean().is_not(True),
        b["conflict"].as_boolean().is_not(True), b["repeat"].as_string().is_distinct_from("monthly"),
        b["settled"].as_string().is_not(None), b["settled"].as_string() != "",
        b["proof"].as_string().startswith(letter_words.ISSUED), func.upper(b["currency"].as_string()) == currency,
        cast(b["amount"].as_string(), Numeric(38, 8)) == amount).order_by(Doc.id).limit(LIMIT + 1)
    async with get_session() as db:
        return [{**body, "id": ident} for ident, body in (await db.execute(query)).all()]


async def _candidate(record: dict, current: str, amount: Decimal, currency: str) -> dict | None:
    source_event = pair_sources.event_id(record["id"])
    if source_event is None:
        return None
    # The same canonical Finance source lookup applies its own-account admission for an
    # official bank notice even if the spend's project was labelled business. No new ACL.
    item = await letter_read.proposal(record["id"])
    if not item:
        return None
    try:
        settled, opened = date.fromisoformat(record["settled"]), date.fromisoformat(record["day"])
        if settled < opened or settled > ledger.today() or Decimal(record["amount"]) != amount:
            return None
        if (item["id"] != record["id"] or item["proof"] != record["proof"] or item["day"] != record["day"]
                or item["currency"] != currency or Decimal(item["amount"]) != amount
                or item["classification"] not in {"receipt", "refund", "transfer"}
                or item.get("payer") != "self" or item.get("account_owner") != "self"):
            return None
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    if not _literal_party((item.get("merchant") or {}).get("name") or "", current):
        return None
    # Never send the raw person, receipt text, issuer reference, account or hash to the model.
    return {"id": record["id"], "kind": record["kind"], "amount": str(amount), "currency": currency,
            "opened_on": opened.isoformat(), "settled_on": settled.isoformat(), "source_event": source_event,
            "source_kind": "legacy_issuer_record", "issuer_proof_verified": True, "full_party_in_current_source": True,
            "current_event_link": False}


async def lookup(current: str | None, fact: dict) -> dict:
    amount, currency = Decimal(fact["amount"]), fact["currency"]
    if not current:
        return {"status": "unavailable"}
    # The original current source must independently contain this amount and currency.
    if not grounded([fact], current):
        return {"status": "not_found"}
    records = await _records(amount, currency)
    if len(records) > LIMIT:
        return {"status": "ambiguous", "rows": []}
    found = [candidate for r in records if (candidate := await _candidate(r, current, amount, currency))]
    # A repayment photo and the original loan are different source records. Neither a unique name nor an amount proves a link.
    return {"status": "ambiguous" if len(found) > 1 else "candidate" if found else "not_found",
            "rows": found, "confirmed": None}
