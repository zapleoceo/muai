"""Ответ модели → dict, прошедший output_schema задания, или None."""
from __future__ import annotations

import json
import re
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError


class InvalidSchema(ValueError):
    pass


def check_output_schema(schema: dict[str, Any]) -> None:
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        raise InvalidSchema(f"output_schema is not a valid JSON Schema: {e.message}") from e


_FENCE = re.compile(r"^```[a-zA-Z]*\s*|\s*```$")


def extract_json(text: str) -> str:
    """JSON-объект из текста модели: без ограждений ``` и слов вокруг. Тот же разбор, что
    `sim/services/plan_check.extract_json` в SIM — реализации AgentRunner читают ответ одинаково."""
    clean = _FENCE.sub("", text.strip())
    start, end = clean.find("{"), clean.rfind("}")
    if start == -1 or end < start:
        return clean
    return clean[start:end + 1]


def parse_output(raw: Any) -> dict[str, Any] | None:
    """Брокер отдаёт либо объект, либо текст с JSON; остальное — не ответ по схеме."""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(extract_json(raw))
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def schema_errors(output: dict[str, Any], schema: dict[str, Any]) -> list[str]:
    return [e.message for e in Draft202012Validator(schema).iter_errors(output)][:5]
