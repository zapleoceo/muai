"""Requested Office results. A result is supplied by the executor, never inferred."""
from __future__ import annotations

import re
from urllib.parse import quote, unquote, urlsplit

from vera_shared.redact import redact_secrets
from vera_shared.text_limits import MAX_TEXT_CHARS

_TECHNICAL = re.compile(
    r"(?i)https?://|\b(?:CI/CD|CI|CD|pytest|ruff|SHA|fencing_token|task_id|event_id)\b"
    r"|\b(?:PR|MR|run|commit|коммит|прогон|результат)\s*(?:номер|[:=#№])?\s*\d+"
    r"|\b(?=[a-f0-9]*\d)(?=[a-f0-9]*[a-f])(?:[a-f0-9]{7,40})\b"
    r"|\bпрод\s+проверен\b|(?:^|\s)[#№]\s*[0-9]{4,}"
)
_LINK = re.compile(r"\[([^\[\]\r\n]+)\]\((https://[^\s()]+)\)")
_HOST = re.compile(r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}(?::443)?", re.I | re.ASCII)
_PRIVATE = re.compile(r"\.(?:internal|localhost|local|lan|home|corp|localdomain)$", re.I)
_SENSITIVE = re.compile(
    r"/(?:pull|commit|compare|merge_requests|actions/runs|pipelines)/"
    r"|[?&#](?:access_token|token|api_?key|password|secret|signature|auth|key)=", re.I)
_ADDRESS = re.compile(r"\]\(|://|\bwww\.", re.I)


def task_link(task_id: str, room: str = "main") -> str:
    return f"https://my.zapleo.com/#task:{quote(room, safe='')}:{quote(task_id, safe='')}"


def _safe_target(url: str) -> bool:
    """Check the destination without contacting it or rewriting its query string."""
    if any(char in url for char in "<>\"'\\[]") or re.search(r"%(?![\da-fA-F]{2})", url):
        return False
    try:
        target = urlsplit(url)
        decoded = unquote(url, errors="strict")
    except ValueError:
        return False
    return bool(target.scheme == "https" and _HOST.fullmatch(target.netloc)
                and not _PRIVATE.search(target.hostname or "")
                and not _TECHNICAL.search(decoded.removeprefix("https://"))
                and not _SENSITIVE.search(decoded) and redact_secrets(decoded) == decoded
                and all(c.isprintable() for c in decoded))


def result_parts(text: str) -> list[tuple[str, str | None]]:
    """Visible words and optional destinations, for executor-authored results only."""
    parts: list[tuple[str, str | None]] = []
    at = 0
    for found in _LINK.finditer(text):
        label, target = found.groups()
        if (not any(c.isalpha() for c in label) or _TECHNICAL.search(label)
                or re.search(r"\b[\w-]+\.[a-z]{2,}\b", label, re.I) or not _safe_target(target)):
            raise ValueError("Подпишите ссылку словами и укажите безопасный HTTPS-адрес без служебных данных.")
        parts.extend(((text[at:found.start()], None), (label, target)))
        at = found.end()
    parts.append((text[at:], None))
    return parts


def owner_result_text(value: str) -> str:
    """Reject an unsuitable message instead of guessing its meaning or losing a limitation."""
    value = value.strip()
    if not 1 <= len(value) <= MAX_TEXT_CHARS:
        raise ValueError(f"Итог для владельца должен содержать от 1 до {MAX_TEXT_CHARS} символов.")
    visible = "".join(words for words, _ in result_parts(value))
    if (_TECHNICAL.search(visible) or _ADDRESS.search(visible) or redact_secrets(value) != value
            or redact_secrets(visible) != visible or any(ord(c) < 32 for c in value)
            or visible.casefold().rstrip(".!") in {"готово", "ок", "done", "ok"}):
        raise ValueError("Опишите в 1–3 коротких предложениях, что изменилось, где и зачем. "
                         "Ссылки на материалы подпишите словами. Проверки и ссылки на выпуск оставьте в note.")
    return value
