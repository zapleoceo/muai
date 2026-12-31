"""Separate explicitly public prose from locally anonymised drafts."""
from __future__ import annotations

import re
from dataclasses import dataclass

from vera_shared.redact_view import redact_view

_PRIVATE = re.compile(
    r"@|(?:\d[ ()+.-]*){7}|⟦|⟧|^\s*[>|]|[<>\x60]|\x00|"
    r"\b(?:паспорт\w*|парол\w*|password|телефон\w*|домашн\w+\s+адрес\w*|phone|passport)\b", re.I | re.M)
_TOKEN = re.compile(
    r'«[^»]*»|“[^”]*”|‘[^’]*’|"[^"]*"|(?<!\w)\x27[^\x27]*\x27(?!\w)|'
    r'\[[^\]\n]*\]\([^\n]*?\)|https?://\S+|'
    r'[+−-]?\d+(?:[.,:/–-]\d+|[ \u00a0\u202f]\d{3}\b)*[%‰]?|'
    r"\w+(?:[-./:’']\w+)*|[^\w\s]|\s+", re.I)
_MARK = re.compile(r"⟦([0-9]+)⟧")
_BETWEEN = re.compile(r"(?<=⟧)[^\w⟦⟧]*(?=⟦)")
_NEUTRAL = frozenset("""
    добрый день здравствуйте привет коллеги спасибо пожалуйста вам вас мы что хотим сообщаем сообщить
    информируем уведомляем доводим до вашего сведения обращаем внимание на то в данный момент
    настоящее время сейчас данный настоящий связи с тем поскольку причине из за по вопросу о
    для того чтобы если случае при наличии необходимости нужно необходимо ли можно ваше
    этом также уже ещё пока не и или но а будет был была есть было были быть до после
    проект отчёт готов готова готово готовы встреча состоится переносится перенесена отменена
    обновление завершено завершена работа проверка продолжается начнётся доступ доступен открыт
    hello dear team please thank you thanks we would like to inform that currently at this time
    the is now ready report meeting has been will be a an on in and for not
    доброго дня вітаємо повідомляємо вам що наразі зараз зустріч відбудеться звіт готовий
    """.split())
_INTRO = re.compile(
    r"^(?:(?:добрый день|здравствуйте|привет|hello)[.!, ]+)?"
    r"(?:(?:(?:мы )?(?:сообщаем|информируем|уведомляем|хотим сообщить)(?: вам| вас)?|"
    r"доводим до вашего сведения|обращаем ваше внимание на то),? что |we would like to inform you that |"
    r"повідомляємо(?: вам)?,? що )?")
_PHRASES = (
    (r"\b(?:в настоящее время|в данный момент)\b", "сейчас"),
    (r"\bв связи с тем, что\b", "поскольку"),
    (r"\bдля того,? чтобы\b", "чтобы"),
    (r"\bнеобходимо\b", "нужно"),
    (r"\b(?:at this time|currently)\b", "now"),
    (r"\bin order to\b", "to"),
    (r"\bdue to the fact that\b", "because"),
    (r"\b(?:наразі|на цей час|на даний момент)\b", "зараз"),
    (r"\bдля того,? щоб\b", "щоб"),
)
_FILLER = frozenset("""
    пожалуйста также кстати собственно говоря соответственно действительно
    будь ласка також власне кажучи please additionally the an a
    """.split())
_TERM = re.compile(r"⟦[0-9]+⟧|\w+|[^\s.,!]")


def _meaning(text: str) -> str:
    text = _INTRO.sub("", " ".join(text.casefold().split()))
    for pattern, synonym in _PHRASES:
        text = re.sub(pattern, synonym, text)
    return text


def _grounded(before: str, after: str) -> bool:
    """Reject changed references, certainty, commands or unsupported content."""
    # Keep content words in order, including their position relative to names and values.
    def terms(value: str) -> list[str]:
        return [word for word in _TERM.findall(value) if word not in _FILLER]

    old, new = terms(before), terms(after)
    return (bool(old) and new == old and len(after) <= len(before) * 1.2
            and _BETWEEN.findall(before) == _BETWEEN.findall(after))


@dataclass(frozen=True)
class Draft:
    source: str
    protected: tuple[str, ...]
    public: bool

    def restore(self, answer: str) -> str | None:
        if not isinstance(answer, str) or not answer.strip() or len(answer) > 5000:
            return None
        result = answer.strip()
        before, after = _meaning(self.source), _meaning(result)
        if not after or (before != after and not (self.public and _grounded(before, after))):
            return None
        return _MARK.sub(lambda m: self.protected[int(m[1])], result)


def anonymise(text: str, *, public: bool) -> Draft | None:
    if (not text.strip() or len(text) > 3000 or _PRIVATE.search(text) or redact_view(text) != text
            or text.count('"') % 2 or text.count("«") != text.count("»") or text.count("“") != text.count("”")
            or text.count("‘") > text.count("’")):
        return None
    protected: list[str] = []
    parts: list[str] = []
    for word in _TOKEN.findall(text):
        if (word.casefold() in _NEUTRAL or word in ".,!?" or word.isspace()
                or public and word.isalpha() and word.islower()):
            parts.append(word)
        else:
            parts.append(f"⟦{len(protected)}⟧")
            protected.append(word)
    source = "".join(parts)
    if len(source) > 4000 or not any(ch.isalpha() for ch in source):
        return None
    return Draft(source, tuple(protected), public)
