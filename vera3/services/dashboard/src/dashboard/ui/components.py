"""Повторяемые куски разметки. HTML приходит готовым, обычный текст экранируется здесь."""
from __future__ import annotations

from html import escape


def _esc(value: str) -> str:
    return escape(value, quote=True)


def kv_block(pairs: list[tuple[str, str]]) -> str:
    """Поля «название — значение»; значения приходят готовым безопасным HTML."""
    rows = "".join(f"<dt>{_esc(k)}</dt><dd>{v}</dd>" for k, v in pairs)
    return f'<dl class="kv">{rows}</dl>'
