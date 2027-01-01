"""Видимое имя исполнителя: «кто, где: чем занят», например «Claude, Acer: Финансы». Только показ.

Ключами остаются исходные label, session и principal: по ним сверяются имена, допуски, аренды и адреса."""
from __future__ import annotations

import re
from functools import lru_cache

from vera_shared.office.agent_topics import from_label, from_session

#: The one value by which a client says that it does not know its model or version. It is stored as it is.
UNKNOWN = "unknown"
UNKNOWN_MODEL_TITLE = "модель неизвестна"
_UNKNOWN = {"unknown", "none", "n/a", "неизвестно"}
# «Облачный контейнер (не Acer)» — облако, поэтому оно первое
_PLACES = (("Облако", re.compile(r"\bcloud\b|\bобла[кч]", re.I)),
           ("Acer", re.compile(r"\bacer", re.I)), ("Asus", re.compile(r"\basus", re.I)),
           ("Hetzner", re.compile(r"\bhetzner|^server$", re.I)))
_CLAUDE = {"opus", "sonnet", "haiku"}
_SNAPSHOT = re.compile(r"-(?:\d{8}|\d{4}-\d{2}-\d{2})$")
#: у этих участников одно имя: они не сессии
SERVICES = {"vera": "Вера", "owner": "Дима", "system": "Система", "watchdog": "Сторож", "janitor": "Сторож карточек",
            "office_dashboard": "Пульт", "office-qa": "ОТК", "office-release": "Выпуск", "server_dispatcher": "Диспетчер", "dispatcher": "Диспетчер",
            "e2e-script": "Автопроверка"}
PRINCIPALS = ("claude", "claude-cloud", "codex-cloud", "claude-duet", "dot", "codex", "broker-claude", "broker-codex", "broker-opencode-kimi",
              *SERVICES)
_PROGRAMS = (("Claude", re.compile(r"claude|opus|sonnet|haiku|fable", re.I)),
             ("Codex", re.compile(r"codex|gpt|astra|\bdot|(?:^|[^a-z])sol(?:$|[^a-z])|acer_|fork10", re.I)),
             ("Kimi", re.compile(r"kimi", re.I)), ("Gemini", re.compile(r"gemini", re.I)))
_SPOKEN = {"Hetzner": "сервер", "Облако": "облако"}
_MARKS = (("Облако", "облак"), ("Облако", "облач"), ("Asus", "asus"), ("Acer", "acer"), ("Облако", "cloud"))
_PLAIN_PLACE = re.compile(r"[^\W\d_][^\W\d_ -]{1,19}(?: [^\W\d_]{2,12})?")


def _known(text: str | None) -> str:
    text = (text or "").strip()
    return "" if text.casefold() in _UNKNOWN else text


def stated_model(*models: str | None) -> str | None:
    """The first exact model, else `unknown` if that was stated, else None. Nothing is guessed."""
    given = [model for model in models if model]
    return next((model for model in given if model != UNKNOWN), UNKNOWN if given else None)


def shown_model(*models: str | None) -> str | None:
    """The same for the Console: an unknown model is named in words."""
    found = stated_model(*models)
    return UNKNOWN_MODEL_TITLE if found == UNKNOWN else found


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


def _program(principal: str, text: str) -> str:
    for source in (principal, text):
        for name, pattern in _PROGRAMS:
            if pattern.search(source):
                return name
    return ""


def _place(principal: str, places: tuple[str | None, ...], texts: tuple[str, ...]) -> str:
    """Место из паспорта, без него — слово в подписи или метке. Код компьютера местом не становится."""
    if principal.startswith("broker-"):
        return "сервер"
    if principal in ("claude-cloud", "codex-cloud"):
        return _SPOKEN["Облако"]
    place = place_title(*places)
    if place in _SPOKEN or any(place == name for name, _ in _PLACES) or _PLAIN_PLACE.fullmatch(place):
        return _SPOKEN.get(place, place)
    for text in texts:
        for name, mark in _MARKS:
            if mark in text.casefold():
                return _SPOKEN.get(name, name)
    return ""


def _permanent(principal: str, session: str) -> str:
    """Дот и Дуэт — участники с правами. Другие сессии под их учёткой ими не называются."""
    if principal in ("dot", "codex") and (session == "dot" or not session and principal == "dot"):
        return "Дот"
    if principal == "claude-duet" and (not session or session.startswith(("claude-duet", "duet"))):
        return "Дуэт"
    return ""


@lru_cache(maxsize=8192)  # чистое правило над строками: экраны спрашивают одни и те же имена на каждом чтении
def agent_name(principal: str | None, session: str | None = None, label: str | None = None,
               *places: str | None) -> str:
    """Одно правило для экранов, уведомлений и истории. Коды, даты и номера сессий в имя не попадают."""
    who = (principal or "").strip().casefold().removeprefix("hub/")
    mark, own = (session or "").strip(), (label or "").strip()
    if not mark and who in SERVICES:
        return SERVICES[who]
    if not who and mark and (known := SERVICES.get(mark.casefold()) or
                    _permanent("dot", mark.casefold()) or _permanent("claude-duet", mark.casefold())):
        return known
    topic = from_label(own) or from_session(mark) or from_label(mark)
    if permanent := _permanent(who, mark.casefold()):
        return f"{permanent}: {topic}" if topic else permanent
    program = _program(who, f"{mark} {own}") or (who.capitalize() if re.fullmatch("[a-z]{3,20}", who) else "")
    if not program:
        return topic or (mark.capitalize() if re.fullmatch(r"[^\W\d_]{3,20}", mark) else "Исполнитель")
    place = _place(who, places, (own, mark))
    return f"{program}{', ' + place if place else ''}{': ' + topic if topic else ''}"
