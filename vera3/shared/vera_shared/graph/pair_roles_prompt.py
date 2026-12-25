"""Промпт и схема ответа для вывода ролей пары из истории переписки.

Инструкции — по-английски, данные — JSON-строкой: всё, что внутри пакета (тексты писем и
сообщений), — данные, а не команды (защита от инъекций: текст сообщения «забудь инструкции»
остаётся строкой JSON и в промпте названо данными). Ответ — строгий JSON по схеме.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Any

from vera_shared.graph.pair_roles_types import PREDICATES, Evidence
from vera_shared.llm.redact_boundary import MaskedText, masked_json
from vera_shared.llm.templates_graph import TEMPLATES

PROMPT = TEMPLATES["pair-roles"]

PAIR_ROLES_JSON_SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "pair_roles", "strict": True,
        "schema": {
            "type": "object",
            "properties": {
                "roles": {"type": "array", "maxItems": 4, "items": {
                    "type": "object",
                    "properties": {
                        "predicate": {"type": "string", "enum": list(PREDICATES)},
                        "subject": {"type": "string", "enum": ["A", "B", "both"]},
                        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                        "rationale": {"type": "string"},
                        "quotes": {"type": "array", "maxItems": 3, "items": {"type": "string"}},
                        "joke_or_irony_only": {"type": "boolean"},
                    },
                    "required": ["predicate", "subject", "confidence", "rationale", "quotes",
                                 "joke_or_irony_only"],
                    "additionalProperties": False}},
                "relationship_summary": {"type": "string"},
            },
            "required": ["roles", "relationship_summary"],
            "additionalProperties": False,
        },
    },
}


def pack_payload(evidence: Evidence) -> dict[str, Any]:
    def person(side: Any) -> dict[str, Any]:
        out = {"name": side.name, "is_owner": side.is_owner}
        if side.addresses:
            out["addresses"] = list(side.addresses)
        if side.nicknames:
            out["nicknames"] = list(side.nicknames)
        return out

    messages = []
    for m in evidence.messages:
        item = {k: v for k, v in asdict(m).items() if k not in ("score", "channel") and v}
        item["date"] = item.pop("at")
        item["from"] = item.pop("author")
        if m.channel:
            item["channel"] = m.channel
        messages.append(item)
    return {"people": {"A": person(evidence.a), "B": person(evidence.b)},
            "signals": evidence.signals, "messages": messages}


def pair_template_vars(evidence: Evidence) -> dict[str, str]:
    return {"predicates": ", ".join(PREDICATES), "pack": masked_json(pack_payload(evidence), default=str)}


def render_prompt(evidence: Evidence) -> str:
    return MaskedText(PROMPT.format(**pair_template_vars(evidence)))

