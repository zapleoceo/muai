"""An allowlisted signal shared by live job metadata and local receipts."""
from __future__ import annotations

from vera_shared.llm.employee_roles import ROLE_BY_TOOL
from vera_shared.outgoing_editor import EMBED

# Studio's profile id is caller-supplied. Never echo it outside this closed list.
STUDIO = {
    "staff-atlas": "Координация Студии", "staff-iris": "Анализ работы Студии",
    "staff-pixel": "Проверка подключений", "staff-prism": "Анализ расходов",
    "staff-luna": "Подготовка сводки", "staff-beer-ai": "Подготовка публикации BEER AI",
    "staff-torrent-search": "Поиск материалов", "beer-ai-cover": "Подготовка обложки BEER AI",
}


def runtime_stamp(labels: object) -> str | None:
    """Keep the editor link only when the registry actually embedded its instruction."""
    if not isinstance(labels, dict) or labels.get("office_runtime") != "vera":
        return None
    agent = labels.get("agent")
    if not isinstance(agent, str):
        return None
    tool = "studio" if labels.get("registry_agent") == "studio" else agent
    if tool not in ROLE_BY_TOOL or tool == "otk" or labels.get("employee") != ROLE_BY_TOOL[tool]:
        return None
    if tool != "studio" or agent not in STUDIO:
        agent = tool
    version = labels.get("editor_version")
    edited = tool in EMBED and isinstance(version, str) and version.isascii() and version.isdecimal()
    return agent + ("+editor" if edited else "")
