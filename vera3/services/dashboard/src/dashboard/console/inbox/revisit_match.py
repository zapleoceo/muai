"""Conservative request parsing and context matching for owner-initiated review."""
from __future__ import annotations

import re
import unicodedata

from vera_shared.inbox.policy import source_identity

from dashboard.console.inbox.policy import linked_history, signals, visible, work

_SIMILAR = re.compile(r"\b(?:похож\w*|схож\w*|однотипн\w*|аналогичн\w*|аналог\w*|подобн\w*|"
                      r"так(?:ие|их|им|ими|ой|ое)\s+же|того же типа|остальн\w*\s+такие|одинаков\w*|"
                      r"similar|related|same kind)\b")
_VERB = re.compile(r"\b(?:пересмотр(?:и(?:те)?|еть)|перепроверь(?:те)?|перепроверить|"
                   r"переразбер(?:и(?:те)?|ите)|переразобрать|пересматривай(?:те)?|пересматривать|"
                   r"перерассмотр(?:и(?:те)?|еть)|рассмотр(?:и(?:те)?|еть)|проверь(?:те)?|"
                   r"проверить|проверяй(?:те)?|проверьте|посмотр(?:и(?:те)?|еть)|разбер(?:и(?:те)?|ите)|разобрать|обработай(?:те)?|"
                   r"пройдись|пройтись|переоцени(?:те|ть)?|примени(?:те|ть)?|учти(?:те)?|"
                   r"повторн\w*\s+разбор|revisit|recheck|review|reconsider)\b")
_NEGATIVE = re.compile(r"\b(?:не|нет|никогда|нельзя|кроме|без|только этот|только здесь|"
                       r"оставь\w* в покое|отмени\w*|нечего|not|never|don['’]t)\b")
_QUOTES = re.compile(r'«[^»]*»|“[^”]*”|"[^"]*"|`[^`]*`')


def intent(text: str, explicit: bool = False) -> bool:
    plain = _QUOTES.sub(" ", unicodedata.normalize("NFKC", text).casefold()).replace("ё", "е")
    asked = explicit
    for clause in re.split(r"[.!?;\n]+", plain):
        if not _SIMILAR.search(clause):
            continue
        clause = re.sub(r"\bне забудь(?:те)?\b", "", clause)
        clause = re.sub(r",?\s*пожалуйста,?", " ", clause)
        verb = _VERB.search(clause)
        # A negative verdict ("не надо отвечать") may precede an independent positive instruction.
        if verb:
            part = re.split(r"[,—]|\bно\b", clause[:verb.start()])[-1] + clause[verb.start():]
        else:
            part = clause
        if _NEGATIVE.search(part):
            return False
        if verb and not re.search(r"\b(?:цитата|пишет|написал\w*|пример|если|говорит)\b", clause):
            asked = True
    return asked


def _terms(text):
    return {word[:6] for word in re.findall(r"[^\W\d_]{4,}", (text or "").casefold().replace("ё", "е"))
            if word not in {"нужно", "надо", "вопрос", "входящее", "сообщение", "сообщению", "этого", "какому",
                            "проекту", "проект", "отнести", "сделать", "поступать", "поступить", "всегда"}}


def eligible(event, question, chats, *, independent=False):
    meta = event.get("meta") or {}
    return bool(visible(event) and not linked_history(event) and not work(event, chats)
                and not question.get("answer") and question.get("delivery") != "sending"
                and not (event.get("receipt") or {}).get("task_id")
                and (independent or source_identity(event["source"], event.get("account") or "", meta)))


def matches(left, source, right, candidate):
    a, b = left.get("meta") or {}, right.get("meta") or {}
    identity = source_identity(left["source"], left.get("account") or "", a)
    if not identity or identity != source_identity(right["source"], right.get("account") or "", b):
        return False
    if any(a.get(k) != b.get(k) for k in ("telegram_slot", "whatsapp_slot", "sender_id", "thread_id",
                                          "message_thread_id", "reply_to_top_id", "reply_to_msg_id")):
        return False
    if {str(s.get("type")) for s in signals(left)} != {str(s.get("type")) for s in signals(right)}:
        return False
    if (left.get("triage") or {}).get("needs_action") != (right.get("triage") or {}).get("needs_action"):
        return False
    x, y = _terms(source["question"]), _terms(candidate["question"])
    same = " ".join(source["question"].casefold().split()) == " ".join(candidate["question"].casefold().split())
    if not same and (len(x & y) < 2 or len(x & y) < 0.6 * len(x | y)):
        return False
    if source.get("signal_group") and source["signal_group"] == candidate.get("signal_group"):
        return True
    if same and (a.get("message_thread_id") or a.get("thread_id")):
        return True
    texts = [_terms(str(meta.get("subject") or "") + " " + (event.get("content") or "")[:2000])
             for meta, event in ((a, left), (b, right))]
    common = texts[0] & texts[1]
    return len(common) >= 2 and len(common) >= 0.4 * min(map(len, texts))
