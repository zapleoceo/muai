"""Найти в файле миграции то, что выкладка не должна делать без метки автора.

  migration_scan.py ФАЙЛ               непомеченные команды, по одной на строку; пусто, если их нет
  migration_scan.py --concurrent ФАЙЛ  индексы, которые файл строит через CONCURRENTLY; первая строка
                                       «only», если кроме них в файле нет команд с долгим замком

Комментарии и строки убираются лексером до сравнения. Текст строк всё же смотрим там, где он
исполняется: тела функций, DO, динамический EXECUTE и \\gexec.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import NamedTuple

REMOVAL, BREAKING = "destructive-ok", "breaks-previous-ok"
NAME = r"(?:\w+\.)?\w+"

_TOKEN = re.compile(r"""
    (?P<line>--[^\n]*) | (?P<block>/\*) | (?P<meta>^[ \t]*\\[^\n]*|\\g\w*[^\n]*)
  | (?P<escaped>\b[eE]'(?:[^'\\]|\\.|'')*') | (?P<string>'(?:[^']|'')*')
  | (?P<quoted>"(?:[^"]|"")*") | (?P<dollar>(?<!\w)\$(?:[A-Za-z_]\w*)?\$)
""", re.VERBOSE | re.MULTILINE | re.DOTALL)

_REMOVALS = [re.compile(p) for p in (
    r"\bdrop (?:foreign )?table\b", r"\bdrop (?:materialized view|schema|database|owned|extension|type|domain|sequence)\b",
    r"\bdrop [^;]*\bcascade\b", r"\bdrop attribute\b", r"\bdelete from\b", r"\bdetach partition\b",
    r"\bmerge into\b.*\bthen delete\b", r"\btruncate\b",
)]
_ALTER_TABLE = re.compile(r"\balter (?:foreign )?table (?:if exists )?(?:only )?")
_DROP_COLUMN = re.compile(r"\bdrop (?!constraint\b|not null\b|default\b|expression\b|identity\b)\w")
_COLUMN_TYPE = re.compile(r"\balter (?:column )?\w+ (?:set data )?type\b")
_RENAME = re.compile(r"\balter (?!index\b|trigger\b|policy\b|role\b)[^;]*\brename (?!constraint\b)")
_UPDATE = re.compile(rf"\bupdate (?:only )?(?!set\b){NAME}(?: \*)?(?: as)?(?: (?!set\b)\w+)? set\b")
_TEMP = re.compile(rf"\bcreate (?:(?:local|global) )?temp(?:orary)? table (?:if not exists )?(?:pg_temp\.)?({NAME})")
_TARGETS = re.compile(rf"\b(?:drop table (?:if exists )?|truncate (?:table )?(?:only )?|delete from (?:only )?|update (?:only )?"
                      rf"|alter table (?:if exists )?(?:only )?)({NAME}(?: ?, ?{NAME})*)")
_DYNAMIC = re.compile(r"(?<!grant )(?<!revoke )\bexecute (?!function\b|procedure\b|on\b)")
_CONCURRENT = re.compile(r"\bcreate (?:unique )?index concurrently (?:if not exists )?(\w+)")
_CREATED = re.compile(rf"\bcreate (?:(?:local |global )?temp(?:orary)? |unlogged )?table (?:if not exists )?({NAME})")
_UNIQUE_INDEX = re.compile(rf"\bcreate unique index (?:concurrently )?(?:(?:if not exists )?\w+ )?on (?:only )?({NAME})")
_ALTERED = re.compile(rf"\balter (?:foreign )?table (?:if exists )?(?:only )?({NAME})(?: \*)? ")
_NEW_RULE = re.compile(r"add (?:constraint \w+ )?(?:check|unique|primary key|exclude)\b")
_NEW_COLUMN = re.compile(r"add (?:column )?(?:if not exists )?(?!constraint\b|foreign\b)\w+ ")
_FILLED = re.compile(r"\b(?:default|generated|(?:small|big)?serial[248]?)\b")
_MOVED = re.compile(r"\balter [^;]*\bset schema\b|\bdrop (?:function|procedure|routine|aggregate) (?!(?:if exists )?pg_temp\.)")
_ALWAYS_TRUE = re.compile(r"[( ]*(?:true|not false|(\w+) ?= ?\1|.*\bor true)[) ]*(?:returning\b.*)?$")
_LONG_LOCK = re.compile(r"\balter (?:table|type)\b|\block\b|\btrigger\b|\bdrop (?!index concurrently)|\btruncate\b"
                        r"|\bcreate (?:unique )?index (?!concurrently)|\bupdate\b|\bdelete\b|\bdo\b")


class Found(NamedTuple):
    mark: str
    text: str


def _block_end(sql: str, start: int) -> int:
    depth = 0
    for match in re.compile(r"/\*|\*/").finditer(sql, start):
        depth += 1 if match.group() == "/*" else -1
        if depth == 0:
            return match.end()
    return len(sql)


def _lex(sql: str) -> tuple[str, list[str], list[str]]:
    """Код без комментариев и строк, тексты строк, тела в долларовых кавычках."""
    code: list[str] = []
    strings: list[str] = []
    bodies: list[str] = []
    at = 0
    while match := _TOKEN.search(sql, at):
        code.append(sql[at:match.start()])
        at, kind, text = match.end(), match.lastgroup, match.group()
        if kind == "block":
            at = _block_end(sql, match.start())
            code.append(" ")
        elif kind == "meta":
            word = text.split()[0]
            code.append(" ; execute dynamic ; " if word == "\\gexec" else f" ; {_meta(word)} ; ")
        elif kind in ("string", "escaped"):
            strings.append(text[text.index("'") + 1:-1].replace("''", "'"))
            code.append(" '' ")
        elif kind == "quoted":
            code.append("q_" + re.sub(r"\W", "_", text[1:-1]))
        elif kind == "dollar":
            end = sql.find(text, at)
            end = len(sql) if end < 0 else end
            bodies.append(sql[at:end])
            at = end + len(text)
            code.append(" '' ")
        else:
            code.append(" ")
    code.append(sql[at:])
    return re.sub(r"\s+", " ", "".join(code)).lower(), strings, bodies


def _meta(word: str) -> str:
    """Чужой файл или команду оболочки проверить нельзя, поэтому они идут как удаление."""
    return "drop owned by_psql_include" if word.startswith(("\\i", "\\!", "\\copy")) and word != "\\if" else ""


def _outer(text: str) -> str:
    """То, что вне скобок, до скобки, закрывающей чужой блок. Внутренность — пробелы: места не сдвигаются."""
    depth, outer = 0, []
    for char in text:
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth < 0:
            break
        outer.append(char if depth == 0 else " ")
    return "".join(outer)


def _whole_table_update(statement: str) -> bool:
    for match in _UPDATE.finditer(statement):
        rest = statement[match.end():]
        outer = _outer(rest)
        where = re.search(r"\bwhere\b", outer)
        if not where or _ALWAYS_TRUE.match(rest[where.end():len(outer)]):
            return True
    return False


def _table(name: str) -> str:
    return name.removeprefix("public.")


def _narrows_existing_table(statement: str, created: set[str]) -> bool:
    """Новое ограничение таблицы, которая была до этого файла: запись прошлой версии кода может его нарушить."""
    if any(_table(match.group(1)) not in created for match in _UNIQUE_INDEX.finditer(statement)):
        return True
    alter = _ALTERED.search(statement)
    if not alter or _table(alter.group(1)) in created:
        return False
    for action in _outer(statement[alter.end():]).split(","):
        action = re.sub(r"\s+", " ", action).strip()
        if _NEW_RULE.match(action):
            return True
        if _NEW_COLUMN.match(action) and re.search(r"\bnot null\b|\bprimary key\b", action) and not _FILLED.search(action):
            return True
    return False


def _only_temporary(statement: str, temporary: set[str]) -> bool:
    names = [name.strip() for match in _TARGETS.finditer(statement) for name in match.group(1).split(",")]
    return bool(names) and all(name.startswith("pg_temp.") or name in temporary for name in names)


def _check(statement: str) -> str | None:
    if re.match(r"(?:grant|revoke) ", statement):
        return None
    if re.search(r"\bcreate (?:or replace )?(?:constraint )?trigger\b", statement):
        return None
    plain = re.sub(r"\bon (?:delete|update) cascade\b", " ", statement)
    if any(rule.search(plain) for rule in _REMOVALS) or _whole_table_update(plain):
        return REMOVAL
    alter = _ALTER_TABLE.search(plain)
    if alter and _DROP_COLUMN.search(plain, alter.end()):
        return REMOVAL
    if alter and (_COLUMN_TYPE.search(plain, alter.end()) or "set not null" in plain):
        return BREAKING
    return BREAKING if _RENAME.search(plain) or _MOVED.search(plain) else None


def scan(sql: str, created: set[str] | None = None) -> list[Found]:
    code, strings, bodies = _lex(sql)
    found: list[Found] = []
    temporary: set[str] = set()
    created = set() if created is None else created   # таблицы этого файла: прошлый код их не знает
    for statement in (part.strip() for part in code.split(";")):
        mark = _check(statement) or (BREAKING if _narrows_existing_table(statement, created) else None)
        if mark and not _only_temporary(statement, temporary):
            found.append(Found(mark, statement[:120]))
        dropped = re.match(rf"drop table (?:if exists )?({NAME})", statement)
        if dropped:
            temporary.discard(dropped.group(1))
            created.discard(_table(dropped.group(1)))
        created.update(_table(match.group(1)) for match in _CREATED.finditer(statement))
        temporary.update(match.group(1) for match in _TEMP.finditer(statement))
        view = re.search(rf"\bdrop view (?:if exists )?({NAME})", statement)
        if view and not mark and not re.search(rf"\bcreate (?:or replace )?view {re.escape(view.group(1))}\b", code):
            found.append(Found(BREAKING, statement[:120]))
    for body in bodies:
        found += scan(body, created)
    # Старый вид тела: DO '…' и AS '…'. Динамический SQL может собираться из любых строк рядом.
    if _DYNAMIC.search(code) or re.search(r"\b(?:do|as) ''", code):
        found += scan(" ".join(strings), created)
        found += [item for text in strings for item in scan(text, created) if item not in found]
    return found


def unmarked(sql: str) -> list[Found]:
    allowed = {mark for mark in (REMOVAL, BREAKING) if re.search(rf"^-- {mark}: *\S", sql, re.MULTILINE)}
    return [item for item in dict.fromkeys(scan(sql)) if item.mark not in allowed]


def concurrent(sql: str) -> list[str]:
    code, _, bodies = _lex(sql)
    names = [match.group(1) for match in _CONCURRENT.finditer(code)]
    return (["only"] if names and not bodies and not _LONG_LOCK.search(code) else ["mixed"]) + names


def main(args: list[str]) -> None:
    sql = Path(args[-1]).read_text(encoding="utf-8-sig")
    lines = concurrent(sql) if args[0] == "--concurrent" else [f"{i.mark}: {i.text}" for i in unmarked(sql)]
    sys.stdout.buffer.write("".join(f"{line}\n" for line in lines).encode())


if __name__ == "__main__":
    main(sys.argv[1:])
