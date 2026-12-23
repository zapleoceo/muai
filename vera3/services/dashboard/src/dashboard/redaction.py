"""Маскирование секретов в HTML дашборда; хранилище не меняется.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from vera_shared.redact_view import redact_fields


def redact_event_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """Копия строки события со скрытыми значениями секретов в текстовых полях."""
    return redact_fields(row, text_keys=("content_text", "triage_error"),
                         tree_keys=("content_extra", "metadata"))
