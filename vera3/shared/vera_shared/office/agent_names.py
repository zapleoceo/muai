"""Видимое имя агента: «модель · место · своя подпись». Только показ.

Ключами остаются исходные label, session и principal: по ним сверяются имена, допуски, аренды и адреса."""
from __future__ import annotations

import re
from itertools import dropwhile

_UNKNOWN = {"unknown", "none", "n/a", "неизвестно"}
_PLACES = (("Acer", re.compile(r"\bacer", re.I)), ("Asus", re.compile(r"\basus", re.I)),
           ("Hetzner", re.compile(r"\bhetzner|^server$", re.I)),
           ("Облако", re.compile(r"\bcloud\b|\bоблак", re.I)))
_CLAUDE = {"opus", "sonnet", "haiku"}
_BRANDS = {"claude", "codex", "gpt"}
_SNAPSHOT = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$")
_SEPARATOR = re.compile(r"\s+[·|–—-]\s+|:\s+")


def _known(text: str | None) -> str:
    text = (text or "").strip()
    return "" if text.casefold() in _UNKNOWN else text


def model_title(model: str) -> str:
    """gpt-6.1-sol -> GPT-6.1 Sol, claude-opus-5-6 -> Claude Opus 5.6; иначе имя как есть."""
    name = _SNAPSHOT.sub("", re.sub(r"^[\w.-]+/|\[\w+\]$", "", model.strip()))
    name = re.sub(r"^gpt(?=\d)", "gpt-", name, flags=re.I)
    head, *rest = [part for part in re.split(r"[\s_-]+", name) if part] or [model]
    if head.casefold() in _CLAUDE:
        head, rest = "claude", [head, *rest]
    if not rest or not all(re.fullmatch(r"[a-z]+|\d[\d.]*[a-z]?", p, re.I) for p in rest):
        return model.strip()
    if head.casefold() == "gpt" and rest[0][0].isdigit():
        return " ".join([f"GPT-{rest[0]}", *(part.capitalize() for part in rest[1:])])
    if head.casefold() == "claude":
        words = [part.capitalize() for part in rest if not part[0].isdigit()]
        version = ".".join(part for part in rest if part[0].isdigit())
        return " ".join(["Claude", *words, *([version] if version else [])])
    return model.strip()


def place_title(*sources: str | None) -> str:
    """Первое узнанное место; незнакомое показывается как передано, пустое остаётся пустым."""
    texts = [text for source in sources if (text := _known(source))]
    for text in texts:
        for name, pattern in _PLACES:
            if pattern.search(text):
                return name
    return texts[0] if texts else ""


def _words(text: str) -> set[str]:
    return set(re.findall(r"[\w.]+", text.casefold()))


def _own_label(label: str, title: str, place: str) -> str:
    """Подпись без начала, которое повторяет модель и место. При сомнении — целиком."""
    known = _words(title) | _words(place)

    def extra(text: str) -> set[str]:
        return {word for word in _words(text)
                if word not in known and not (place and place_title(word) == place)}

    rest = label.strip()
    while rest and not rest[0].isdigit():
        head, *tail = _SEPARATOR.split(rest, maxsplit=1)
        new = extra(head)
        # «Claude Acer · …»: марку убираем только вместе с совпавшим словом и при остатке
        if new == _words(head) or new - (_BRANDS if tail else set()):
            break
        rest = tail[0].strip() if tail else ""
    if rest[:1].isdigit():
        return rest
    kept = list(dropwhile(lambda word: _words(word) and not extra(word), rest.split()))
    # одно оставшееся слово («Duet», «Broker») без начала не узнать
    return " ".join(kept) if len(kept) > 1 and kept[0][0].isalnum() else rest


def agent_parts(label: str | None, model: str | None, *places: str | None) -> tuple[str, str, str]:
    """Модель, место и своя подпись по отдельности; неизвестное пусто."""
    title, place = model_title(_known(model)), place_title(*places)
    return title, place, _own_label(label or "", title, place)


def agent_name(label: str | None, model: str | None, *places: str | None) -> str:
    """Неизвестная часть пропускается, а не выдумывается."""
    return " · ".join(part for part in agent_parts(label, model, *places) if part)
