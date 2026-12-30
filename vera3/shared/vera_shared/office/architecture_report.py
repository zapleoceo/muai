"""Validated, immutable content shared by the Studio review, Telegram and PM."""
from __future__ import annotations

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter

PLAN = "architect-review"
FIELD = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=88, pattern=r"^[^\p{C}]+$")]
INSTRUCTION = """
Это аудит только для чтения. Не создавай поручения и не отправляй сообщения.
Итог — JSON-массив, [] без находок. В протоколе департамента помести этот JSON строкой в answer.
До 6 доказанных изменений. Каждое — объект со всеми полями, каждое до 88 символов:
key (стабильный slug находки, латиница и дефис), project (muai, Vera, Office либо AIbroker),
title, file (путь), before (как работает), after (предложение), problem, fact (проверяемое доказательство),
change, benefit, risk, estimate, test, rollback, related (ID совпадающей карточки или пустая строка).
Не включай личные данные и секреты. Не повторяй уже переданные задачи или задачи на паузе.
"""
LABELS = {"problem": "Проблема", "fact": "Факт", "change": "Предложение", "benefit": "Польза",
          "risk": "Риск", "estimate": "Оценка", "test": "Проверка", "rollback": "Откат"}


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    key: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{1,47}$")
    project: Literal["muai", "Vera", "Office", "AIbroker"]
    title: FIELD
    file: FIELD
    before: FIELD
    after: FIELD
    problem: FIELD
    fact: FIELD
    change: FIELD
    benefit: FIELD
    risk: FIELD
    estimate: FIELD
    test: FIELD
    rollback: FIELD
    related: str = Field(pattern=r"^[A-Za-z0-9_.:-]{0,64}$")

    def version(self) -> str:
        return hashlib.sha256(self.model_dump_json().encode()).hexdigest()

    def details(self) -> str:
        return "\n".join(f"{label}: {getattr(self, key)}" for key, label in LABELS.items())

    def caption(self) -> str:
        return f"{self.project} · {self.version()[:10]}\n{self.details()}" + (
            f"\nСвязано с {self.related}" if self.related else "")


def parse(text: str) -> list[Finding]:
    if not isinstance(text, str):
        raise ValueError("Ожидался текст отчёта")
    payload = json.loads(text)
    # The department may already have extracted answer. Direct Broker jobs can return the envelope.
    if isinstance(payload, dict) and payload.keys() == {"answer"} and isinstance(payload["answer"], str):
        payload = json.loads(payload["answer"])
    batch = TypeAdapter(Annotated[list[Finding], Field(max_length=6)]).validate_python(payload)
    if len({(f.project, f.key) for f in batch}) != len(batch):
        raise ValueError("Повтор ключа предложения")
    for finding in batch:
        if finding.before == finding.after or len(finding.caption().encode("utf-16-le")) > 2048:
            raise ValueError("Не показано изменение или превышена длина подписи")
    return batch
