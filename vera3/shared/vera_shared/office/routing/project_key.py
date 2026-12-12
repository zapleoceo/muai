"""Канонический ключ проекта для допусков: trim + casefold. «Vera», «vera » и «VERA» — один
проект; допуски пишутся и ищутся только по ключу. Имя проекта — ASCII (PROJECT_RE), поэтому
ключ совпадает с lower(btrim(...)) в БД, и CHECK миграции 074 держит то же правило."""
from __future__ import annotations


def project_key(name: str) -> str:
    return name.strip().casefold()
