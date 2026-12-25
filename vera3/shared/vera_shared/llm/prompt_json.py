"""Compact JSON for model input, plain JSON from model output."""
import json
import re

_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S | re.I)


def prompt_json(value: object) -> str:
    """Keep key order and string contents, omit structural whitespace."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def unfenced(text: str) -> str:
    """The reply without the Markdown fence some models put around it and the words after that fence."""
    raw = text.strip()
    return found[1] if (found := _FENCE.fullmatch(raw) or _FENCE.match(raw)) else raw
