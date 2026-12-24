"""Requested Office results. A result is supplied by the executor, never inferred."""
from __future__ import annotations

import re
from urllib.parse import quote

from vera_shared.redact import redact_secrets

_TECHNICAL = re.compile(
    r"(?i)https?://|\b(?:CI/CD|CI|CD|pytest|ruff|SHA|fencing_token|task_id|event_id)\b"
    r"|\b(?:PR|MR|run|commit|коммит|прогон|результат)\s*(?:номер|[:=#№])?\s*\d+"
    r"|\b(?=[a-f0-9]*\d)(?=[a-f0-9]*[a-f])(?:[a-f0-9]{7,40})\b"
    r"|\bпрод\s+проверен\b|(?:^|\s)[#№]\s*[0-9]{4,}"
)


def task_link(task_id: str, room: str = "main") -> str:
    return f"https://my.zapleo.com/#task:{quote(room, safe='')}:{quote(task_id, safe='')}"


def owner_result_text(value: str) -> str:
    """Reject an unsuitable message instead of guessing its meaning or losing a limitation."""
    value = value.strip()
    if (not 1 <= len(value) <= 500 or _TECHNICAL.search(value) or redact_secrets(value) != value
            or any(ord(c) < 32 for c in value) or value.casefold().rstrip(".!") in {"готово", "ок", "done", "ok"}):
        raise ValueError("Опишите в 1–3 коротких предложениях, что изменилось, где и зачем. "
                         "Номера сборок, ссылки и технические проверки оставьте в note.")
    return value
