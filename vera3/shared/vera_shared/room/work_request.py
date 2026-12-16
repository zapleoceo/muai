"""Recognize explicit assignments even when the sender forgot status=request."""
from __future__ import annotations

import re

# Keep ordinary notes and questions available. Ambiguous prose is reviewed by
# the dispatcher, not turned into a task by a guess about its meaning.
_QUOTED = re.compile(r'«[^«»]*»|“[^“”]*”|"[^"]*"|`[^`]*`')
_REPORT = re.compile(r"^(?:цитата|пример|отч[её]т|статус|quote|report|example|status)\s*:", re.I)
_PREFACE = re.compile(
    r"^(?:задача|поручение|задание|просьба|прошу|поручаю|task|assignment|request)\b"
    r"[^:\n!?—]{0,180}?(?:[:—]|\s+-\s+)\s*", re.IGNORECASE)
_ADDRESS = re.compile(r"^(?:(?:@[\w.-]{1,64})\s+|@?[\w.-]{1,64}\s*[,:\u2014]\s*)")
_COMMAND = re.compile(
    r"^(?:"
    r"(?:прошу|поручаю|нужно|надо|требуется|можешь|можете|сможешь|сможете)"
    r"[,\s]+(?:(?:тебя|вас|ли|ты|вы|пожалуйста|срочно)[,\s]+){0,3}[\w-]+(?:ть|ти|чь)(?:ся)?\b"
    r"|(?:займись|подключись|разработай|построй|внеси|опубликуй|доработай|поставь|проведи|сделай|проверь|исправь|почини|нарисуй|подготовь|реализуй|выполни|возьми|"
    r"создай|собери|добавь|удали|обнови|запусти|настрой|выложи|выпусти|разбери|"
    r"передай|перенеси|отправь|посмотри|назначь|открой|закрой|напиши|сверь|"
    r"составь|найди|протестируй|заведи|оформи|прими|продолжи|переделай|сгенерируй)(?:те)?\b"
    r"|(?:(?:can|could|would) you\s+)?(?:please\s+)?"
    r"(?:draw|make|create|prepare|fix|deploy|implement|review|run|update|check|build|send|take|test|write|design|generate|add|remove)"
    r"\s+(?!(?:is|was|complete|done|failed|passed|succeeded|pending|ready|finished|started)\b)\S"
    r")", re.IGNORECASE)
_POLITE = re.compile(r"^(?:пожалуйста|срочно|please)[,\s]+", re.IGNORECASE)


def _command(line: str) -> bool:
    # A request may credit the sender and include a date. The clause after
    # that preface still has to contain an instruction, not a status update.
    action = _PREFACE.sub("", line, count=1)
    if action != line and re.match(r"^[\w-]+(?:ть|ти|чь)(?:ся)?\b", action, re.I):
        return True
    return bool(_COMMAND.match(_POLITE.sub("", action)))


def directed_work(body: str, to: str | None) -> bool:
    """Match a direct imperative, not tokens quoted in the middle of a report."""
    addressed = bool(to and to.strip())
    for sentence in re.split(r"[\n!?;]|[.]\s+", _QUOTED.sub("…", body)):
        line = sentence.strip()
        if not line or _REPORT.match(line):
            continue
        if addressed and _command(line):
            return True
        match = _ADDRESS.match(line)
        if match and _command(line[match.end():]):
            return True
    return False
