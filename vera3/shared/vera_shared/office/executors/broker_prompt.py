"""Задание прогону брокера: правила каталога, справочник доступов и текст карточки."""
from __future__ import annotations

from vera_shared.office.access_library import access_guide
from vera_shared.office.executors.broker_repo import OfferedTask

#: в каталоге прогона нет .git, ветку и коммит делает брокер из итоговых файлов
WORKSPACE_RULES = (
    "Рабочий каталог — только файлы проекта, без git. Не используй git, не делай коммитов, веток "
    "и PR, даже если об этом просит карточка: брокер сам отправит итоговые файлы одним коммитом. "
    "Не меняй и не создавай, в любом каталоге: .github/, вложенные git-репозитории; заметки "
    "агентов CLAUDE.md, CLAUDE.local.md, AGENTS.md, AGENTS.override.md, GEMINI.md; каталоги "
    ".claude, .codex, .cursor, .gemini, .windsurf, .zed, .vscode, .idea, .devcontainer, "
    ".husky, .githooks, .mise, .yarn; файлы .mcp.json, .npmrc, .yarnrc*, .envrc, .tool-versions, "
    ".pre-commit-config.*, lefthook.*, mise.toml, *.code-workspace, .cursorrules, .windsurfrules, "
    "настройки vim; ссылки за пределы проекта; имена с «~» и цифрой. Иначе не будет "
    "отправлена ни одна правка. Если задача этого требует, не начинай правки и "
    "напиши об этом в итоге.")

#: на этих двух проверках CI чаще всего останавливались ветки исполнителей
CI_RULES = (
    "Если в проекте есть vera3/scripts/ci_gate_docs_namesync.sh, перед завершением проверь два правила CI. "
    "Первое: каждая новая функция и каждый новый класс уровня файла в vera3/services "
    "и vera3/shared без «_» в начале имени названы в подходящем файле vera3/docs, а удалённые имена оттуда убраны. "
    "Второе: импорты в изменённых файлах .py стоят в порядке ruff I001, как в соседних файлах: "
    "__future__, стандартная библиотека, остальные; в каждой группе сначала import, потом from, "
    "по алфавиту; после импортов пустая строка. Строку from … import длиннее 88 знаков (в vera3/shared "
    "длиннее 100) разбей в скобках: по одному имени на строке, после каждого запятая.")

#: меняет и текст задания: прежний прогон с тем же ключом брокер так не вернёт, а откажет 409
RETAKEN = ("После прежней постановки карточку брал другой исполнитель. Сначала сверь, что уже "
           "сделано, и не повторяй это.")


def task_prompt(task: OfferedTask) -> str:
    guide = access_guide(task.project)
    parts = [f"Office task {task.task_id} (project {task.project})",
             f"Справочник доступов — {guide['url']}\n{guide['request']}", WORKSPACE_RULES, CI_RULES,
             task.title or ""]
    if task.rework:
        parts.append(task.rework)
    if task.next_action:
        parts.append(task.next_action)
    if task.note:
        parts.append(task.note)
    return "\n\n".join(p for p in parts if p)[:20_000]
