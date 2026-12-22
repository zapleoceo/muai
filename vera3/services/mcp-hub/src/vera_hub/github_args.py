"""Основа инструментов `vera/github`: проверка аргументов, запрос к GitHub REST, описание `Tool`.

Все пути строятся внутри одного личного аккаунта (`OWNER`, не организация): имя репозитория —
только имя, без чужого владельца; путь файла и ветка проверяются до запроса.
"""
from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

OWNER = "zapleoceo"
JSON = "application/vnd.github+json"
MAX_WRITE = 700_000  # байт текста в одной записи (тело вызова хаба — до 1 МБ)

_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}")
_REF = re.compile(r"[A-Za-z0-9._/-]{1,200}")
_SHA = re.compile(r"[0-9a-f]{40}")
_SEGMENT = re.compile(r"[^\x00-\x1f\x7f/\\]{1,255}")


class ToolInputError(ValueError):
    """Аргументы инструмента не прошли проверку: до GitHub запрос не идёт."""


class ToolRefused(Exception):
    """Правило коннектора запрещает действие (основная ветка, красный CI, нет «да» владельца)."""

    def __init__(self, reason: str, **details: Any) -> None:
        super().__init__(reason)
        self.details = details


@dataclass(frozen=True)
class Request:
    method: str
    path: str
    query: dict[str, Any] | None = None
    body: Any = None
    accept: str = JSON


def repo_name(args: dict[str, Any], key: str = "repo") -> str:
    value = args.get(key)
    if isinstance(value, str) and value.lower().startswith(f"{OWNER}/"):
        value = value[len(OWNER) + 1:]
    if (not isinstance(value, str) or not _REPO.fullmatch(value) or value in {".", ".."}
            or value.lower().endswith(".git")):
        raise ToolInputError(f"{key}: repository name of {OWNER} (A-Z a-z 0-9 . _ -)")
    return value


def repo_url(args: dict[str, Any]) -> str:
    return f"/repos/{OWNER}/{quote(repo_name(args), safe='')}"


def ref_arg(args: dict[str, Any], key: str, required: bool = True) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if (not isinstance(value, str) or not _REF.fullmatch(value) or ".." in value or "//" in value
            or value.startswith(("-", "/")) or value.endswith(("/", ".lock", "."))):
        raise ToolInputError(f"{key}: branch, tag or commit sha")
    return value


def branch_arg(args: dict[str, Any], key: str = "branch") -> str:
    """Короткое имя ветки: `refs/heads/x`, `heads/x` и `HEAD` обошли бы сверку с основной веткой."""
    value = ref_arg(args, key) or ""
    if value.lower().startswith(("refs/", "heads/")) or value.lower() == "head":
        raise ToolInputError(f"{key}: short branch name, without refs/heads/")
    return value


def sha_arg(args: dict[str, Any], key: str = "sha", required: bool = True) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        raise ToolInputError(f"{key}: full 40-character commit/blob sha")
    return value


def path_arg(args: dict[str, Any], key: str = "path", required: bool = True) -> str:
    value = args.get(key)
    if value in (None, "") and not required:
        return ""
    if not isinstance(value, str) or not 0 < len(value) <= 1000:
        raise ToolInputError(f"{key}: file path inside the repository")
    if any(p in ("", ".", "..") or not _SEGMENT.fullmatch(p) for p in value.split("/")):
        raise ToolInputError(f"{key}: relative path without '.', '..', empty or control parts")
    return value


def int_arg(args: dict[str, Any], key: str, lo: int, hi: int, default: int | None = None) -> int:
    value = args.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
        raise ToolInputError(f"{key}: integer {lo}..{hi}")
    return value


def text_arg(args: dict[str, Any], key: str, limit: int, required: bool = True) -> str | None:
    value = args.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > limit:
        raise ToolInputError(f"{key}: text up to {limit} chars" + (", not empty" if required else ""))
    return value


def choice_arg(args: dict[str, Any], key: str, options: tuple[str, ...],
               default: str | None = None) -> str:
    value = args.get(key, default)
    if value not in options:
        raise ToolInputError(f"{key}: one of {', '.join(options)}")
    return value


def flag_arg(args: dict[str, Any], key: str, default: bool) -> bool:
    value = args.get(key, default)
    if not isinstance(value, bool):
        raise ToolInputError(f"{key}: true or false")
    return value


def page_args(args: dict[str, Any]) -> dict[str, int]:
    return {"per_page": int_arg(args, "per_page", 1, 100, 30),
            "page": int_arg(args, "page", 1, 50, 1)}


def given(**items: Any) -> dict[str, Any]:
    """Только переданные значения: пустые параметры в GitHub не уходят."""
    return {k: v for k, v in items.items() if v is not None}


def obj_schema(props: dict[str, Any] | None = None,
               required: tuple[str, ...] = ()) -> dict[str, Any]:
    return {"type": "object", "properties": props or {}, "required": list(required),
            "additionalProperties": False}


STR = {"type": "string"}
FLAG = {"type": "boolean"}
REPO = {"type": "string", "description": f"repository name of {OWNER}"}
NUM = {"type": "integer", "minimum": 1, "description": "pull request or issue number"}
ID = {"type": "integer", "minimum": 1}
SHA = {"type": "string", "description": "full 40-character sha"}
OFFSET = {"type": "integer", "minimum": 0, "description": "next_offset of the previous part"}
PAGE = {"per_page": {"type": "integer", "minimum": 1, "maximum": 100},
        "page": {"type": "integer", "minimum": 1, "maximum": 50}}


@dataclass(frozen=True)
class Tool:
    """Один запрос — `build` и вид ответа `view`; несколько шагов — `run(api, args)`."""

    name: str
    description: str
    schema: dict[str, Any]
    permission: str
    build: Callable[[dict[str, Any]], Request] | None = None
    view: str = ""
    run: Callable[[Any, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    write: bool = False
    destructive: bool = False
    owner_gate: bool = False

    def check(self, args: dict[str, Any]) -> None:
        """Лишние аргументы — ошибка, не тихий пропуск."""
        try:
            json.dumps(args, ensure_ascii=False).encode()
        except UnicodeEncodeError:
            raise ToolInputError("arguments: broken Unicode (a lone surrogate)") from None
        if extra := set(args) - set(self.schema["properties"]):
            raise ToolInputError(f"unknown arguments: {', '.join(sorted(extra))}")
        if missing := [k for k in self.schema["required"] if k not in args]:
            raise ToolInputError(f"missing arguments: {', '.join(missing)}")

    def spec(self) -> dict[str, Any]:
        hints = {"readOnlyHint": not self.write, "destructiveHint": self.destructive,
                 "openWorldHint": True}
        return {"name": self.name, "description": self.description, "inputSchema": self.schema,
                "annotations": hints}
