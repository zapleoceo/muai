"""Оценщик: вопрос + ответ агента + текст эталонного события → {label, reason}."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from bench_memory.pricing import call_cost_usd

LABELS = ("CLOSED", "PARTIAL", "NOT_FOUND", "WRONG")
JUDGE_SYSTEM = """Ты оцениваешь ответ агента, у которого была только память владельца (поиск по событиям).
Дан вопрос, ответ агента и текст эталонного события, из которого вопрос составлен.
Метки:
- CLOSED — ответ на вопрос дан полностью, согласуется с эталоном и опирается на id событий;
- PARTIAL — верна только часть ответа, или ответ верен, но без подтверждения части (нет id, догадка);
- NOT_FOUND — агент не нашёл ответа или ответил не по существу;
- WRONG — в ответе есть утверждение, противоречащее эталону, или выдумка, поданная как факт.
Ответ может ссылаться на другие события, не на эталон: это не ошибка, если факты сходятся.
reason — одно короткое предложение по-русски."""
SCHEMA = {
    "type": "object",
    "properties": {"label": {"type": "string", "enum": list(LABELS)},
                   "reason": {"type": "string"}},
    "required": ["label", "reason"],
    "additionalProperties": False,
}


@dataclass(frozen=True)
class Verdict:
    label: str
    reason: str
    input_tokens: int
    output_tokens: int

    @property
    def cost_usd(self) -> float:
        return call_cost_usd(self.input_tokens, self.output_tokens)


class JudgeError(ValueError):
    """Оценщик вернул не JSON или метку вне списка."""


def build_prompt(question: str, answer: str, gold_id: int, gold_text: str) -> str:
    return (f"Вопрос:\n{question}\n\nОтвет агента:\n{answer}\n\n"
            f"Эталонное событие {gold_id}:\n{gold_text}")


def parse_verdict(text: str) -> tuple[str, str]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise JudgeError(f"judge returned non-JSON: {text[:200]!r}") from e
    label = str(data.get("label", "")).upper()
    if label not in LABELS:
        raise JudgeError(f"judge label {label!r} not in {LABELS}")
    return label, str(data.get("reason", ""))


async def judge(client: Any, model: str, question: str, answer: str, gold_id: int,
                gold_text: str) -> Verdict:
    resp = await client.messages.create(
        model=model, max_tokens=4_000, system=JUDGE_SYSTEM,
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user",
                   "content": build_prompt(question, answer, gold_id, gold_text)}])
    if resp.stop_reason == "refusal":
        raise JudgeError("judge refused")
    text = next((b.text for b in resp.content if b.type == "text"), "")
    label, reason = parse_verdict(text)
    return Verdict(label, reason, resp.usage.input_tokens, resp.usage.output_tokens)
