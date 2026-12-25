"""Маскирование секретов на границе «Vera → внешний LLM/embedding-провайдер».

Сохранённые события остаются сырыми (FTS, точные совпадения идут по ним);
маскируется только то, что уходит наружу. Копии, не мутация входа.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from vera_shared.redact_view import redact_tree, redact_view


class MaskedText(str):
    """Text masked before JSON encoding. A second pass over the encoded text would eat its escapes."""

    __slots__ = ()


def _by_key(key: Any, value: Any) -> Any:
    """The value beside its key, as the masks saw it in a JSON text: `"пароль":"…"`, `"wifi password":"…"`."""
    if not isinstance(key, str) or isinstance(value, bool) or not isinstance(value, str | int | float):
        return _mask_keys(value)
    quote = '"' if isinstance(value, str) else ""
    head, text = f"{json.dumps(key, ensure_ascii=False)}:{quote}", f"{value}{quote}"
    out = redact_view(head + text)
    if out == head + text or not out.startswith(head):
        return value
    return out[len(head):].removesuffix(quote)


def _mask_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {redact_view(k) if isinstance(k, str) else k: _by_key(k, v) for k, v in value.items()}
    return [_mask_keys(v) for v in value] if isinstance(value, list) else value


def masked_json(value: object, *, sort_keys: bool = False,
                default: Callable[[Any], Any] | None = None) -> MaskedText:
    """Compact JSON for a model. Masks first: once encoded, a line break is the letters `\\n`
    and the masks miss the secret after it."""
    return MaskedText(json.dumps(_mask_keys(redact_tree(value)), ensure_ascii=False, separators=(",", ":"),
                                 sort_keys=sort_keys, default=default))


def _redact_text(text: str) -> str:
    return text if isinstance(text, MaskedText) else redact_view(text)


def _redact_part(part: Any) -> Any:
    is_text = isinstance(part, dict) and part.get("type") in ("text", "input_text")
    if is_text and isinstance(part.get("text"), str):
        return {**part, "text": redact_view(part["text"])}
    return part


def _redact_tool_calls(calls: Any) -> Any:
    if not isinstance(calls, list):
        return calls
    out = []
    for call in calls:
        fn = call.get("function") if isinstance(call, dict) else None
        if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
            call = {**call, "function": {**fn, "arguments": redact_view(fn["arguments"])}}
        out.append(call)
    return out


def redact_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Копия messages с замаскированными текстовыми частями; image/audio/data: не трогаем."""
    out: list[dict[str, Any]] = []
    for msg in messages:
        new = dict(msg)
        content = msg.get("content")
        if isinstance(content, str):
            new["content"] = _redact_text(content)
        elif isinstance(content, list):
            new["content"] = [_redact_part(p) for p in content]
        if "tool_calls" in msg:
            new["tool_calls"] = _redact_tool_calls(msg["tool_calls"])
        out.append(new)
    return out


def redact_embed_input(text: str | list[str]) -> str | list[str]:
    if isinstance(text, str):
        return redact_view(text)
    return [redact_view(t) for t in text]
