"""Шаги внутри карточки: список большой работы ведёт сам исполнитель. Закрытию карточки шаги не мешают."""
from __future__ import annotations

from typing import Any

STEPS_FORMAT = "[{text: что сделать, done?: true|false, ref?: ссылка на PR}], шаг можно дать и просто строкой"


def _refused(where: str, rule: str) -> ValueError:
    return ValueError(f"{where}: {rule}. Allowed steps: {STEPS_FORMAT}")


def validate_steps(steps: list[Any]) -> list[dict[str, Any]]:
    """Список заменяется целиком, поэтому у каждого шага остаются только текст, отметка и ссылка."""
    if not isinstance(steps, list):
        raise _refused("steps", "steps must be a list")
    clean: list[dict[str, Any]] = []
    for index, item in enumerate(steps):
        at = f"steps[{index}]"
        if isinstance(item, str):
            item = {"text": item}
        if not isinstance(item, dict) or set(item) - {"text", "done", "ref"}:
            raise _refused(at, "step must be a string or an object with text, done, ref only")
        text, done, ref = item.get("text"), item.get("done", False), item.get("ref") or ""
        if not isinstance(text, str) or not text.strip():
            raise _refused(f"{at}.text", "text must be a non-empty string")
        if not isinstance(done, bool):
            raise _refused(f"{at}.done", "done must be true or false")
        if not isinstance(ref, str):
            raise _refused(f"{at}.ref", "ref must be a string")
        clean.append({"text": text.strip(), "done": done, **({"ref": ref.strip()} if ref.strip() else {})})
    return clean


def tick_step(steps: list[dict[str, Any]], number: int) -> list[dict[str, Any]]:
    """Отметить сделанным шаг с номером `number`, счёт с единицы."""
    if not 1 <= number <= len(steps):
        raise ValueError(f"step_done: в карточке шагов {len(steps)}, шага {number} нет")
    return [{**step, "done": True} if index == number else step for index, step in enumerate(steps, 1)]


def steps_count(steps: list[dict[str, Any]] | None) -> str | None:
    """«2/5»: сделано из всех. У карточки без шагов счёта нет."""
    if not steps:
        return None
    return f"{sum(1 for step in steps if step.get('done'))}/{len(steps)}"
