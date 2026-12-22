"""Compact JSON for model input only."""
import json


def prompt_json(value: object) -> str:
    """Keep key order and string contents, omit structural whitespace."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
