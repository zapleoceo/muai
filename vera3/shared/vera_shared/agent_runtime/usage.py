"""Доля входных токенов из кеша провайдера (приёмка H2 п.1 и п.6) по meta ответов Брокера."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


def cache_share(metas: Iterable[Mapping[str, Any]]) -> dict[str, float | int]:
    """cache_read_tokens — подмножество tokens_in (B1), поэтому доля = чтение / вход."""
    tokens_in = read = write = 0
    for meta in metas:
        tokens_in += int(meta.get("tokens_in") or 0)
        read += int(meta.get("cache_read_tokens") or 0)
        write += int(meta.get("cache_write_tokens") or 0)
    share = round(read / tokens_in, 4) if tokens_in else 0.0
    return {"tokens_in": tokens_in, "cache_read_tokens": read, "cache_write_tokens": write,
            "share": share}
