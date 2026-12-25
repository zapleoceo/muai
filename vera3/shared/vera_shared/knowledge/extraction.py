"""Факты из события по правилам, без модели и без базы.

Правило пишет только то, что прямо следует из события. Сейчас это решения: их уже назвал разбор входящих,
а слово о решении есть в самом тексте. Сумма без смысла фактом не становится — такие строки ждут модель.
"""
from __future__ import annotations

from dataclasses import dataclass

from vera_shared.ingest.envelope import message_body
from vera_shared.knowledge.entity_keys import entity_key, project_topic
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.facts import Fact, require_fact
from vera_shared.knowledge.queue import Mutation
from vera_shared.knowledge.sift import mentions_decision
from vera_shared.projects.rules import VALID_PROJECTS
from vera_shared.room.personal import private_project

DECISION = "решение"
MAX_VALUE = 500
#: Не темы: «прочее» и «новости» собирают несвязанное.
_NOT_TOPICS = frozenset({"other", "news"})


@dataclass(frozen=True)
class EventContext:
    """О ком событие: проект и карточка единственного автора. Двух авторов у сообщения не бывает — это ошибка связи."""
    project: str | None = None
    author: int | None = None

    @property
    def topic(self) -> str | None:
        """Рабочий проект, иначе автор. Личные дела — на странице человека, а не «проекта»."""
        name = (self.project or "").strip().casefold()
        if name in VALID_PROJECTS - _NOT_TOPICS and not private_project(name):
            return project_topic(name)
        return entity_key(self.author) if self.author else None


def body_of(view: EventView) -> str:
    return "\n".join(filter(None, (message_body(view.text).strip(), (view.transcript or "").strip())))


def numbered(name: str, taken: set[str]) -> str:
    """У события может быть несколько решений, а пара «тема и атрибут» у факта одна."""
    found, number = name, 2
    while found in taken:
        found, number = f"{name} {number}", number + 1
    taken.add(found)
    return found


def make_fact(kind: str, attribute: str, value: str, view: EventView, context: EventContext, mutation: Mutation,
              unit: str | None = None) -> Fact:
    """Проверяет вид и собирает факт. Тему проверяет вызывающий: без темы фактов нет."""
    require_fact(kind)
    if context.topic is None:
        raise ValueError("a fact needs a topic")
    author = entity_key(context.author) if context.author else view.source
    return Fact(context.topic, attribute, value, author, mutation.ref, unit=unit, valid_from=view.occurred_at,
                seq=mutation.seq)


def rule_facts(view: EventView, context: EventContext, mutation: Mutation) -> list[Fact]:
    signals = view.triage.get("signals")
    if context.topic is None or not isinstance(signals, list) or not mentions_decision(body_of(view)):
        return []
    taken: set[str] = set()
    facts = []
    for signal in signals:
        summary = str(signal.get("summary") or "").strip() if isinstance(signal, dict) else ""
        if summary and signal.get("type") == "decision":
            facts.append(make_fact("decision", numbered(DECISION, taken), summary[:MAX_VALUE], view, context, mutation))
    return facts
