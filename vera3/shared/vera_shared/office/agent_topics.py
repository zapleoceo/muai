"""Чем занят исполнитель: своя подпись словами, без неё — узнанное слово в метке сессии."""
from __future__ import annotations

import re

LIMIT = 40
#: порядок важен: первое найденное слово точнее следующих
_TOPICS = (
    ("Финансы", "finance finances monobank mono"), ("Академия", "academy"), ("Веранда", "veranda"),
    ("SintOS", "sintos sintegrum sinos"), ("Bybit", "bybit"), ("Zalo", "zalo"), ("Telegram", "telegram tg"),
    ("Sniffer", "sniffer"), ("SIM", "sim"), ("Голос", "voice audio veraaudio listener"),
    ("Входящие", "inbox"), ("Почта", "mail gmail"), ("Память", "memory"), ("Пульт", "panel pult console"),
    ("Коннекторы", "hub mcp"), ("Брокер", "broker aibroker"), ("Канбан", "kanban"), ("Календарь", "calendar"),
    ("Сайт", "landing site"), ("Проекты", "projects"), ("Диск", "disk"), ("Вход в Пульт", "login"),
    ("Правила", "rules"), ("Журнал", "journal"), ("Очередь", "queue"),
    ("Раздача задач", "dispatcher dispatch router routing"), ("Реестр", "registry"), ("Офис", "office"),
    ("Вера", "vera muai studio"), ("Проверка кода", "ci"), ("Ведение задач", "pm"),
)
_BY_WORD = {word: (rank, title) for rank, (title, words) in enumerate(_TOPICS) for word in words.split()}
_REVIEW = {"review", "reviewer", "rev", "qa", "verify", "otk"}
#: кто и где уже сказаны до двоеточия
_KNOWN = re.compile(r"^(?:claude|clod|code|codex|gpt|duet|dot|opus|sonnet|haiku|fable|acer|asus|cloud|hetzner|pc"
                    r"|дуэт|дот|облачн\w+|облако|контейнер|сервер|сессия|на|в|и|\W+)$", re.I)
_CODE = re.compile(r"(?=\S*\d)(?=\S*[a-z])\S+|\S*[_@]\S*|\d{1,4}[-./:]\d{1,2}\S*|[0-9a-f]{8,}", re.I)


def from_label(label: str) -> str:
    """Подпись остаётся, если в ней есть русские слова сверх программы и места."""
    text = re.sub(r"\([^()]*\)", " ", label)
    words = [word for word in re.split(r"\s+", text) if word and not _CODE.fullmatch(word.strip(",.:;"))]
    while words and _KNOWN.fullmatch(words[0].strip(",.:;·")):
        words.pop(0)
    while words and _KNOWN.fullmatch(words[-1].strip(",.:;·")):
        words.pop()
    text = " ".join(words).strip(" ,.:;·–—-")
    text = re.sub(r"^\d+\s*[·–—-]\s*", "", text)  # «Claude Acer 2 · помощник A»: номер окна не занятие
    if not re.search(r"[а-яё]{3}", text, re.I):
        return ""
    if len(text) > LIMIT:
        text = text[:LIMIT + 1].rsplit(" ", 1)[0].rstrip(" ,.:;·–—-") + "…"
    return text[0].upper() + text[1:]


def from_session(session: str) -> str:
    words = re.findall(r"[a-z]+", session.casefold())
    known = sorted({_BY_WORD[word] for word in words if word in _BY_WORD})
    review = "проверка" if _REVIEW & set(words) else ""
    title = known[0][1] if known else ""
    return ", ".join(part for part in (title, review if title else review.capitalize()) if part)
