"""The cases of the golden inbox: invented texts, expected and forbidden outcomes (docs/golden-inbox.md)."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CASES = Path(__file__).parent / "golden_inbox"
OUTCOMES = {
    "closed": "закрыто, видно только в «Истории»",
    "reply": "ждёт ответа владельца, есть черновик",
    "card": "карточка исполнителю",
    "duet": "личная карточка DOT и Claude Duet",
    "no_department": "карточка «отдел не нашёлся»",
    "alarm": "срочное сообщение владельцу",
    "alarm_review": "проверка сигнала без сообщения владельцу",
    "finance": "передано Финансисту",
    "linked": "факт в открытую карточку",
    "jira": "рабочее, без карточки Офиса",
    "question": "вопрос владельцу в Пульте",
    "wait": "ждёт повторного разбора",
    "skipped": "исходящее или история, без разбора",
}


@dataclass(frozen=True)
class Case:
    id: str
    group: str
    source: str
    text: str
    expect: list[str]
    why: str
    never: list[str] = field(default_factory=list)
    unclear: str = ""  # the rule is silent or argues with the code
    xfail: str = ""  # a known defect of master: the reason and the number of the PR
    sender: str = "Собеседник"
    subject: str = ""
    project: str | None = "personal"
    chat_project: str = ""  # the chat is bound to this project
    account: str | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    status: str = "done"
    action: bool = False
    importance: int = 50
    nature: str | None = None
    signals: list[dict[str, Any]] = field(default_factory=list)
    days_ago: int = 0
    thread: list[str] = field(default_factory=list)
    after: list[str] = field(default_factory=list)  # what the sender wrote before this pass, but after the input
    open_card: bool = False
    answer: str = ""  # the owner's answer to an earlier question
    helper: bool = False  # an agent gave this answer, not the owner
    learned: str = ""  # the invented project that the answer names
    later: dict[str, Any] = field(default_factory=dict)  # what the first triage or the media worker adds afterwards
    # The scripted answers. "timeout" and "broken" are failures of the model.
    model: dict[str, Any] | str | None = None
    second: dict[str, Any] | str | None = None
    calls: int = 1
    ci_only: bool = False  # the point is the scripted answer, a real model has nothing to show
    secret: str = ""  # must not reach a card, an alarm or the journal
    mark: str = ""  # words that the card or the receipt must hold


def load_cases() -> list[Case]:
    return [Case(**raw) for path in sorted(CASES.glob("*.json"))
            for raw in json.loads(path.read_text(encoding="utf8"))]
