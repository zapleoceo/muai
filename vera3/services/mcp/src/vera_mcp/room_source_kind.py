"""Род автора для статических токенов: ROOM_SOURCE_KINDS=`имя:род,…` (по умолчанию agent).

Статический токен заводится в env, поэтому и его род — там же, рядом с ROOM_TOKENS.
У OAuth-гранта род хранится в `room_oauth_grants.source_kind` и задаётся при согласии.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from vera_shared.room.source_kind import AGENT, check_source_kind
from vera_shared.token_lists import split_token_entries

log = logging.getLogger(__name__)


def parse_source_kinds(raw: str | None) -> dict[str, str]:
    kinds: dict[str, str] = {}
    for parts in split_token_entries(raw, 2):
        if len(parts) != 2 or not parts[0].strip():
            raise ValueError("ROOM_SOURCE_KINDS entries must look like name:kind")
        kinds[parts[0].strip()] = check_source_kind(parts[1].strip())
    return kinds


def validate_source_kinds(env: Mapping[str, str] | None = None) -> dict[str, str]:
    return parse_source_kinds((os.environ if env is None else env).get("ROOM_SOURCE_KINDS"))


def static_source_kind(client: str, env: Mapping[str, str] | None = None) -> str:
    """Битый ROOM_SOURCE_KINDS на лету — agent для всех: при старте его ловит validate."""
    try:
        return validate_source_kinds(env).get(client, AGENT)
    except ValueError:
        log.error("ROOM_SOURCE_KINDS is invalid; every static token writes as agent")
        return AGENT
