"""Значки и портреты пульта из папки вне git (`CONSOLE_LIBRARY_DIR`). Без папки пульт рисует свои значки."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi import Path as UrlPath
from fastapi.responses import FileResponse

from dashboard.console.session import require_console

KINDS = ("graphite", "aluminum", "avatars")
Name = Annotated[str, UrlPath(max_length=80)]
_NAME = re.compile(r"[a-z0-9_-]+")
# адрес файла постоянный, поэтому замена набора видна не позже чем через сутки
CACHE = "private, max-age=86400"

router = APIRouter(dependencies=[Depends(require_console)])


def library_dir() -> Path:
    return Path(os.environ.get("CONSOLE_LIBRARY_DIR") or "/run/library")


def has_icons() -> bool:
    return all((library_dir() / theme).is_dir() for theme in ("graphite", "aluminum"))


@router.get("/console/library/{kind}/{name}.webp", response_class=FileResponse)
def library_file(kind: str, name: Name) -> FileResponse:
    if kind not in KINDS or not _NAME.fullmatch(name):
        raise HTTPException(404, "нет такого файла")
    path = library_dir() / kind / f"{name}.webp"
    if not path.is_file():
        raise HTTPException(404, "нет такого файла")
    return FileResponse(path, media_type="image/webp",
                        headers={"Cache-Control": CACHE, "X-Content-Type-Options": "nosniff"})
