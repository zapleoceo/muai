"""Selected quotes from the existing IT STEP triage. The worker rechecks access before commit."""
from __future__ import annotations

import re
from dataclasses import replace
from typing import Any

from vera_shared.ingest.envelope import message_body
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.extraction import (
    RULE,
    EventContext,
    Question,
    kept_out,
    make_fact,
    numbered,
)
from vera_shared.knowledge.facts import Fact
from vera_shared.knowledge.queue import Mutation
from vera_shared.knowledge.sift import COMPLEX_CHARS
from vera_shared.redact_view import redact_view

_QUOTES = "itstep_quote_signals"
_TAG = re.compile(r"\[(факт|срок|контакт)\]\s+([^\r\n]+)", re.I)


def mark_quotes(result: dict[str, Any], selected: bool) -> None:
    """Only our request scope can mark a signal. Keep machine tags out of the visible summary."""
    result.pop(_QUOTES, None)
    signals = result.get("signals")
    if not selected or not isinstance(signals, list):
        return
    labels = {}
    for index, signal in enumerate(signals):
        if not isinstance(signal, dict) or signal.get("type") not in ("event", "news"):
            continue
        summary = signal.get("summary")
        match = _TAG.fullmatch(summary.strip()) if isinstance(summary, str) else None
        if match:
            labels[str(index)] = match[1].lower()
            signal["summary"] = match[2].strip()
    if labels:
        result[_QUOTES] = labels


def has_quotes(view: EventView) -> bool:
    from vera_shared.knowledge.work_scope import WORK_MEMORY, WORK_SOURCES

    return (view.source in WORK_SOURCES and view.triage.get(WORK_MEMORY) is True
            and view.triage.get("project") == "itstep" and isinstance(view.triage.get(_QUOTES), dict)
            and bool(view.triage[_QUOTES]))


def quote_facts(view: EventView, context: EventContext, mutation: Mutation, question: Question | None) -> list[Fact]:
    """Require an entire original line so an extract cannot drop a negation or invent a date."""
    if not has_quotes(view) or context.project != "itstep" or kept_out(view, context, question):
        return []
    body = message_body(view.text).strip()
    signals = view.triage.get("signals")
    if not isinstance(signals, list) or len(body) >= COMPLEX_CHARS or redact_view(body) != body:
        return []
    lines = {line.strip() for line in body.splitlines() if "?" not in line and line.strip()}
    facts: list[Fact] = []
    taken: set[str] = set()
    for index, signal in enumerate(signals):
        label = view.triage[_QUOTES].get(str(index))
        if label not in ("факт", "срок", "контакт") or not isinstance(signal, dict):
            continue
        quote = signal.get("summary")
        if signal.get("type") not in ("event", "news") or not isinstance(quote, str) or quote not in lines:
            continue
        lines.remove(quote)
        fact = make_fact("statement", numbered(label, taken), quote, view, context, mutation)
        facts.append(replace(fact, rule=RULE, question=question.ref if question else None))
    return facts
