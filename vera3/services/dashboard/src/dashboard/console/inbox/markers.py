"""Подсказки агенту-диспетчеру: новый текст без цитаты, номера и суммы, кто отправитель.

Служебные отчёты Веры опознаём по отправителю и шаблону. Остальные признаки дают агенту контекст.
"""
from __future__ import annotations

import os
import re
from decimal import Decimal

from vera_shared.ingest.envelope import message_body
from vera_shared.telegram_react.settings import QUESTION_ANSWER_TITLE, URGENT_TITLE

from dashboard.console.inbox.policy import Row

_INVOICE = re.compile(r"(?:сч[её]т[ау]?|заказ[ау]?|invoice|order)\s*(?:№|#|n[o.]?)?\s*"
                      r"([a-zа-я0-9-]*\d[a-zа-я0-9-]*)\b", re.I)
_AMOUNT = re.compile(r"(?<![\d,.])(\d+(?:[  ]\d{3})*(?:[,.]\d{1,2})?)\s*"
                     r"(₽|руб(?:ля|лей)?|rub|usd|\$|vnd|₫|eur|€|грн|uah|₴)(?!\w)", re.I)
_UNITS = {"₽": "rub", "руб": "rub", "рубля": "rub", "рублей": "rub", "$": "usd",
          "₫": "vnd", "€": "eur", "грн": "uah", "₴": "uah"}
_RMA = re.compile(r"\brma\s*(?:№|#|n[o.]?)?\s*[:\-]?\s*([a-z0-9-]*\d[a-z0-9-]*)\b", re.I)
_QUOTE_HEAD = re.compile(r"^(?:on\s.{0,300}?wrote:|.{0,200}?(?:пишет|написал\(а\)|написал|wrote):"
                         r"|-{2,}\s*(?:original message|пересланное сообщение|forwarded message).*)\s*$",
                         re.I | re.M)
_CARD = re.compile(r"#task:(?:[\w-]+:)?([\w.-]+)")
DEFAULT_BOT = "Dimondra_Ai_Bot"


def invoice_refs(body: str) -> list[str]:
    """Номера счетов и заказов из текста (текст уже приведён к нижнему регистру)."""
    return _INVOICE.findall(body)


def paid_amount(body: str) -> tuple[Decimal, str] | None:
    """Единственная сумма с валютой в тексте, иначе None."""
    pairs = _AMOUNT.findall(body)
    if len(pairs) != 1:
        return None
    number, unit = pairs[0]
    return Decimal("".join(number.split()).replace(",", ".")), _UNITS.get(unit, unit)


def split_quote(body: str) -> tuple[str, bool]:
    """Новый текст письма и признак цитаты: строки «> …» и всё после «On … wrote:» или «… пишет:»."""
    cut = _QUOTE_HEAD.search(body)
    head = body[:cut.start()] if cut else body
    lines = head.splitlines()
    fresh = [x for x in lines if not x.lstrip().startswith(">")]
    return "\n".join(fresh).strip(), bool(cut) or len(fresh) != len(lines)


def refs(text: str) -> list[str]:
    """Номера счетов, заказов, RMA и сумма с валютой из нового текста."""
    text = text.casefold()
    found = [*invoice_refs(text), *("rma " + x for x in _RMA.findall(text))]
    if amount := paid_amount(text):
        found.append(f"{amount[0]} {amount[1]}")
    return list(dict.fromkeys(found))[:6]


def _own_names() -> frozenset[str]:
    raw = [os.getenv("TELEGRAM_BOT_USERNAME", DEFAULT_BOT), DEFAULT_BOT, *os.getenv("OWN_BOT_USERNAMES", "").split(",")]
    return frozenset(x.strip().lstrip("@").casefold() for x in raw if x.strip())


def _own_ids() -> frozenset[str]:
    # Числовой id бота — префикс токена. Сам токен не читаем дальше двоеточия и не храним.
    raw = [os.getenv("TELEGRAM_BOT_TOKEN", "").split(":", 1)[0], *os.getenv("OWN_BOT_IDS", "").split(",")]
    return frozenset(x.strip() for x in raw if x.strip().isdecimal())


def _own_bot_id(row: Row) -> bool:
    return row["source"] == "telegram" and str((row["meta"] or {}).get("sender_id")) in _own_ids()


def own_bot(row: Row) -> bool:
    if row["source"] != "telegram":
        return False
    name = str((row["meta"] or {}).get("sender_username") or "").strip().lstrip("@").casefold()
    return (bool(name) and name in _own_names()) or _own_bot_id(row)


_VOICE = {"voice": "запись обсуждения со слушателя: это контекст, а не личное поручение Дмитрия",
          "voice_command": "голосовое поручение Дмитрия через Веру, подтверждено кодовой фразой"}


def sender_note(row: Row) -> str | None:
    """Кто или что породило сообщение: наш бот, запись слушателя, подтверждённая голосовая команда."""
    if row["source"] in _VOICE:
        return _VOICE[row["source"]]
    if not own_bot(row):
        return None
    card = _CARD.search(message_body(row.get("content")))
    if card:
        return f"отправитель — наш бот; похоже на уведомление Офиса о карточке {card.group(1)}"
    return "отправитель — наш бот"


_TASK_LINK = r"https://my\.zapleo\.com/#task:main:[\w.%~-]+"


_NUMBERED = rf"№[1-9]\d{{0,18}}(?: · Исходное сообщение| {_TASK_LINK}(?:\nИсходное сообщение https://\S+)?)?"


def _closure(body: str) -> bool:
    if re.fullmatch(rf"✅ [^\n]{{1,500}}\n\n{_NUMBERED}", body):
        return True
    if re.fullmatch(
        rf"✅ [^\n]{{1,500}}\n\nКарточка задачи(?: · Исходное сообщение| {_TASK_LINK}"
        r"(?:\nИсходное сообщение https://(?:mail\.google\.com/mail/\?authuser=|t\.me/c/)\S+)?)?", body
    ):
        return True
    if "\n\nИсполнитель " not in body:
        return False
    _, footer, link = body.rpartition("\n\nПодробности в карточке\n")
    if footer:
        return re.fullmatch(_TASK_LINK, link) is not None
    # Telegram delivers the linked heading as plain text, without its URL.
    heading = body.partition("\n")[0]
    return (re.search(rf" · (?:№[1-9][0-9]*|Карточка)(?: {_TASK_LINK})?$", heading) is not None
            and ("\nДо закрытия прошло " in body or "\nВремя начала не записано\n" in body)
            and (body.endswith("\nНет данных об учтённых затратах по задаче.")
                 or body.rpartition("\n")[2].startswith("Затраты по отчёту исполнителя — ")))


def _office_question(body: str) -> bool:
    if body in {
        "Ответ записан. Продолжаю разбор исходного обращения.",
        "Ответ уже записан. Повторный разбор не требуется.",
        "Не удалось связать ответ с вопросом. Ответьте в Пульте.",
    }:
        return True
    header, _, rest = body.partition("\n")
    if re.fullmatch(r"Вопрос Офиса №[1-9]\d* · .+", header):
        return (rest.endswith("\n\nОтветьте на это сообщение, чтобы передать ответ исполнителю.")
                or bool(re.search(rf"\n\n{_NUMBERED}\Z", rest))
                or bool(re.search(rf"\n\n{_TASK_LINK}(?:\nИсходное сообщение https://\S+)?\Z", rest)))
    prior = re.fullmatch(r"Уточнение по входящему №([1-9]\d*) · .+", header)
    if prior and rest.endswith("\n\nОтветьте текстом на это сообщение. Я продолжу разбор исходного обращения."):
        return rest.startswith("https://my.zapleo.com/#")
    if prior or header in {"Gmail", "Telegram", "WhatsApp"}:
        return bool(re.search(r"\nВопрос в Пульте — https://my\.zapleo\.com/#inbox:[1-9]\d*"
                              r"\nОтветьте на это сообщение\.\Z", rest))
    return False


def _direct_from_own_bot(row: Row) -> bool:
    """The metadata itself proves our bot wrote to the owner in their private chat; a missing field proves nothing."""
    meta = row["meta"] or {}
    return (_own_bot_id(row) and meta.get("direction") == "received" and meta.get("chat_kind") == "private"
            and str(meta.get("chat_id")) == str(meta["sender_id"]))


def own_service_notice(row: Row) -> bool:
    """What our bot wrote to the owner: any text in a proven private chat, else only a known template."""
    if not own_bot(row):
        return False
    meta = row["meta"] or {}
    if (meta.get("direction", "received") != "received" or meta.get("chat_kind", "private") != "private"
            or meta.get("author_role") == "self" or meta.get("from_me")):
        return False
    if _direct_from_own_bot(row):
        return True
    # The userbot prefixes a Telegram link preview even for a plain closure_report.
    body = message_body(row.get("content")).strip().removeprefix("[messagemediawebpage] ")
    if body.startswith(("⚠️ Вера\n", "✅ Вера · восстановление\n",
                        "⚠️ Vera 3 monitor%0A", "✅ Vera 3 recovered%0A")):
        return True
    if _office_question(body):
        return True
    if body.startswith("✅ "):
        return _closure(body)
    heading, _, rest = body.partition("\n")
    return (heading in (URGENT_TITLE, QUESTION_ANSWER_TITLE)
            and rest.startswith("От кого — ") and "\nВариант ответа\n" in rest
            and rest.endswith("\nСобеседнику ничего не отправлено."))
