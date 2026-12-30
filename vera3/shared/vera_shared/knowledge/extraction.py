"""Факты из события по правилам, без модели и без базы.

Правило пишет только то, что прямо следует из события: решения (их уже назвал разбор входящих, а слово о решении
есть в самом тексте) и «да/нет» на единственный вопрос. Сумма без смысла фактом не становится — такие строки ждут
модель. Поменял правило — поменяй `RULE`: по нему проход находит, что разобрать заново.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, replace

from vera_shared.ingest.envelope import message_body
from vera_shared.knowledge.entity_keys import entity_key, project_topic
from vera_shared.knowledge.events_view import EventView
from vera_shared.knowledge.facts import UNMARKED_SUFFIX, Fact, require_fact
from vera_shared.knowledge.queue import Mutation, SourceRef
from vera_shared.knowledge.sift import is_yes_no, mentions_decision
from vera_shared.login_codes import may_hold_code
from vera_shared.projects.rules import MEMORY_PROJECTS
from vera_shared.room.personal import private_project

RULE = "rules-3"
#: Факт цикла `rules`: при нём запись без отметки читается как рабочая, и по метке это помнят показ и подтверждение.
UNMARKED_RULE = RULE + UNMARKED_SUFFIX
DECISION, ANSWER = "решение", "ответ"
MAX_VALUE = 500
MAX_QUESTION = 300
_QUESTION = re.compile(r"[^.!?\n]*\?+")
_NO = ("нет", "no")
#: Изложение само говорит о решении: названо словом или начинается с указания («использовать…»).
_DECIDED = re.compile(
    r"(?<!\w)(?:реш(?:ил|ен|ени)|договор(?:ил|енн)|согласован|утвержд|одобр|выбра[нл]|прин(?:ят|ял)|разреш|запре[тщ]|отказ|отлож"
    r"|отмен|условил|decid|agree|approv|chose|reject|allow|forbid|postpon)|\A\W*(?:не\s+)?[а-яё]+(?:ть|ти|чь)(?:ся|сь)?(?!\w)", re.I)
#: Отчёт о ходе работы: сделано, проверено, выложено.
_PROGRESS = re.compile(
    r"(?<!\w)(?:сдела[нл]|реализова[нл]|разработа[нл]|исправ(?:ил|лен)|провер(?:ил|ен)|протестирова[нл]|вылож(?:ил|ен)|опубликова[нл]"
    r"|завершен|завершён|заверш(?:ил|ен)|влит|влил|внедр(?:ил|ен|ён)|добав(?:ил|лен)|обнов(?:ил|лен|лён)|созда[нл]|удал(?:ил|ен|ён)"
    r"|запу(?:стил|щен)|законч|закры[тл]|переведен|переведён|перев[её]л|начат|начал|implemented|fixed|deployed|merged|released|completed"
    r"|finished|created|updated|added|tested)\w*|(?<!\w)(?:pipeline|пайплайн)", re.I)
#: Не темы: «прочее» и «новости» собирают несвязанное.
_NOT_TOPICS = frozenset({"other", "news"})


@dataclass(frozen=True)
class EventContext:
    """О ком событие: проект и карточка единственного автора. Двух авторов у сообщения не бывает — это ошибка связи."""
    project: str | None = None
    author: int | None = None
    #: Отметка «личное» во Входящих; читается ли пустая как личная, решает `load_contexts`.
    personal: bool = False

    @property
    def private(self) -> bool:
        return self.personal or private_project(self.project)

    @property
    def topic(self) -> str | None:
        """Рабочий проект, иначе автор. У личного темы нет, поэтому нет и фактов."""
        if self.private:
            return None
        name = (self.project or "").strip().casefold()
        if name in MEMORY_PROJECTS - _NOT_TOPICS:
            return project_topic(name)
        return entity_key(self.author) if self.author else None


@dataclass(frozen=True)
class Question:
    """Сообщение, на которое отвечает событие. Вопроса в нём может и не быть."""
    ref: SourceRef
    text: str = field(repr=False)
    context: EventContext


def numbers(text: str) -> set[str]:
    """Числа без разделителей тысяч: «1 200 000» и «1200000» — одно число."""
    return set(re.findall(r"\d+", re.sub(r"(?<=\d)[\s.,](?=\d{3}(?!\d))", "", text)))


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


def _with_question(context: EventContext, question: Question | None) -> EventContext:
    return replace(context, personal=True) if question and question.context.private else context


def topic_of(context: EventContext, question: Question | None) -> str | None:
    return _with_question(context, question).topic


def kept_out(view: EventView, context: EventContext, question: Question | None = None) -> str | None:
    """Почему событие не даёт фактов вообще: `personal` или `code`. Вопрос проверяется вместе с ответом."""
    if _with_question(context, question).private:
        return "personal"
    texts = (view.text, view.transcript or "", question.text if question else "")
    # Вместе: слово «код» может стоять в вопросе, а сам код в ответе.
    return "code" if may_hold_code("\n".join(texts)) else None


def rule_facts(view: EventView, context: EventContext, mutation: Mutation, question: Question | None = None,
               run_id: int | None = None) -> list[Fact]:
    """`question` — на что отвечает событие. Личное и коды входа фактов не дают."""
    if context.topic is None or kept_out(view, context, question):
        return []
    found = _decisions(view, context, mutation) or _answer(view, context, mutation, question)
    asked = question.ref if question else None
    return [replace(fact, rule=RULE, run_id=run_id, question=asked) for fact in found]


def _answer(view: EventView, context: EventContext, mutation: Mutation, question: Question | None) -> list[Fact]:
    """«Да» на сообщение с двумя вопросами непонятно, к какому относится."""
    said = body_of(view).strip()
    asked = [q.strip() for q in _QUESTION.findall(question.text)] if question else []
    if len(asked) != 1 or not is_yes_no(said):
        return []
    word = "нет" if said.casefold().startswith(_NO) else "да"
    return [make_fact("statement", ANSWER, f"{_tail(asked[0])} — {word}", view, context, mutation)]


def _tail(question: str) -> str:
    """Конец длинного вопроса. Режется по пробелу: от числа не должна остаться его половина."""
    return question if len(question) <= MAX_QUESTION else "…" + question[-MAX_QUESTION:].partition(" ")[2]


def states_decision(summary: str) -> bool:
    """Решение, договорённость или указание, а не отчёт о сделанном."""
    return bool(_DECIDED.search(summary)) and not _PROGRESS.search(summary)


def _decisions(view: EventView, context: EventContext, mutation: Mutation) -> list[Fact]:
    """Изложение пишет разбор входящих, то есть модель: число, которого нет в событии, фактом не станет."""
    signals, body = view.triage.get("signals"), body_of(view)
    if not isinstance(signals, list) or not mentions_decision(body):
        return []
    taken: set[str] = set()
    facts = []
    for signal in signals:
        summary = str(signal.get("summary") or "").strip()[:MAX_VALUE] if isinstance(signal, dict) else ""
        if summary and signal.get("type") == "decision" and states_decision(summary) and numbers(summary) <= numbers(body):
            facts.append(make_fact("decision", numbered(DECISION, taken), summary, view, context, mutation))
    return facts
