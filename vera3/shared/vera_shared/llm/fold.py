"""Свёртка длинного текста в структурированную выжимку: карта-свёртка, не обрезка.

Механика одна на все длинные тексты: строки режутся на окна по границам
смысловых единиц, каждое окно осмысляется отдельно, второй проход сливает
частичные выжимки в одну. Разное — только промпты и набор полей, и это `FoldSpec`.

Появилось выносом из `gateway.voice_distill`, когда та же свёртка понадобилась
сессиям Claude Code. Копия промптов и склейки во втором месте разъехалась бы с
первым при первой же правке.

Два потолка остаются честными: `max_windows` (аварийный, при нём
`truncated=True` и предупреждение в лог) и `part_tokens` в множителе на слияние.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from vera_shared.llm.client import LLMCallFailed, LLMCoolingDown, chat_async
from vera_shared.llm.queue_route import system_queue_for
from vera_shared.llm.routing import Capability

log = logging.getLogger(__name__)

#: Заметно меньше контекста модели: на большом объёме выжимка «размазывает»
#: середину даже там, где всё физически влезло.
DEFAULT_WINDOW_CHARS = 35_000
DEFAULT_MAX_WINDOWS = 12


@dataclass(frozen=True)
class FoldSpec:
    """Что именно сворачиваем: поля, промпты, потолки.

    `fields[0]` — всегда строковое `summary`, остальные — списки строк. Схема
    для модели строится отсюда же, чтобы поля в промпте и в схеме не разошлись.
    """

    name: str
    fields: tuple[str, ...]
    part_prompt: str
    merge_prompt: str
    empty_summary: str
    window_chars: int = DEFAULT_WINDOW_CHARS
    max_windows: int = DEFAULT_MAX_WINDOWS
    part_tokens: int = 1200
    #: Сколько окон осмыслять одновременно. Окна независимы, а ждём мы брокер,
    #: поэтому параллель сокращает 20-оконную сессию с часов до минут. Больше
    #: трёх не берём: пул брокера общий, и его занимают не только мы.
    parallel: int = 1
    #: Разные пулы на две фазы. Окно — механическая выборка фактов по строгой
    #: схеме, её тянет дешёвый пул; судить, что из этого важно, оставляем
    #: умному. Замер 2026-08-27 на живом окне: `structured` 18с, `chat:fast`
    #: 7с, `chat:smart` 126с и при этом постоянный кулдаун по дневному капу.
    part_capability: Capability = "chat:smart"
    merge_capability: Capability = "chat:smart"
    #: Очереди Брокера для тех же двух фаз; None — только capability.
    part_queue: str | None = None

    @property
    def merge_queue(self) -> str | None:
        """Системная очередь той же capability, что и merge_capability."""
        return system_queue_for(self.merge_capability) if self.part_queue else None

    def __post_init__(self) -> None:
        if not self.fields or self.fields[0] != "summary":
            raise ValueError("первое поле FoldSpec обязано быть summary")

    @property
    def list_fields(self) -> tuple[str, ...]:
        return self.fields[1:]

    @property
    def json_schema(self) -> dict[str, Any]:
        properties: dict[str, Any] = {"summary": {"type": "string"}}
        for field in self.list_fields:
            properties[field] = {"type": "array", "items": {"type": "string"}}
        return {
            "type": "json_schema",
            "json_schema": {
                "name": self.name,
                "strict": True,
                "schema": {
                    "type": "object",
                    "properties": properties,
                    "required": list(self.fields),
                    "additionalProperties": False,
                },
            },
        }

    @property
    def empty(self) -> dict[str, Any]:
        return {"summary": self.empty_summary,
                **{field: [] for field in self.list_fields}}


def windows(lines: list[str], *, limit: int = DEFAULT_WINDOW_CHARS,
            max_windows: int = DEFAULT_MAX_WINDOWS) -> tuple[list[str], bool]:
    """Строки → окна не больше `limit` символов. Резать только по границам строк.

    Второй элемент — упёрлись ли в аварийный потолок (тогда хвост потерян и об
    этом обязаны знать и лог, и метаданные события).
    """
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in lines:
        # Строка длиннее окна — кладём как есть: рвать её посередине хуже,
        # чем один раз превысить лимит.
        if current and size + len(line) + 1 > limit:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    if len(chunks) > max_windows:
        return chunks[:max_windows], True
    return chunks, False


async def _one(values: dict[str, str], spec: FoldSpec, *, max_tokens: int, merge: bool = False,
               capability: Capability = "chat:smart",
               poll_deadline_s: float | None = None,
               queue: str | None = None) -> dict[str, Any] | None:
    try:
        prompt = (spec.merge_prompt if merge else spec.part_prompt).format(**values)
        agent = spec.name.replace("_session", "-merge" if merge else "-session")
        raw, _meta = await chat_async(
            agent=agent, template_vars=values,
            messages=[{"role": "user", "content": prompt}],
            capability=capability, response_format=spec.json_schema,
            max_tokens=max_tokens, temperature=0.2, workflow=spec.name,
            poll_deadline_s=poll_deadline_s, queue=queue,
        )
        return json.loads(raw)
    except LLMCoolingDown:
        # Предохранитель открыт (бюджет/провайдер) — это «сейчас нельзя», а не
        # «не вышло»: пробрасываем, чтобы вызывающий отложил работу, а не
        # записал пустышку. Реальный случай: дневной бюджет брокера, и 21
        # сессия бэкфилла «осмыслилась» заглушками за секунды.
        raise
    except (LLMCallFailed, json.JSONDecodeError) as e:
        log.warning("%s: осмыслить не вышло (%s)", spec.name, e)
        return None


def stitch(parts: list[dict[str, Any]], spec: FoldSpec) -> dict[str, Any]:
    """Механическая склейка — страховка, если слить моделью не удалось."""
    merged: dict[str, Any] = {"summary": " ".join(
        str(p.get("summary") or "").strip() for p in parts if p.get("summary"))}
    for field in spec.list_fields:
        seen: list[str] = []
        for part in parts:
            for value in part.get(field) or []:
                text = str(value).strip()
                if text and text not in seen:
                    seen.append(text)
        merged[field] = seen
    return merged


async def _map(chunks: list[str], spec: FoldSpec, context: dict[str, str],
               poll_deadline_s: float | None) -> list[dict[str, Any]]:
    """Окна → частичные выжимки, порядок сохранён. Упавшее окно выпадает."""
    limit = asyncio.Semaphore(max(1, spec.parallel))

    async def one(index: int, chunk: str) -> dict[str, Any] | None:
        async with limit:
            return await _one(
                {**context, "scope": f"часть {index} из {len(chunks)}", "transcript": chunk},
                spec, max_tokens=spec.part_tokens,
                capability=spec.part_capability, poll_deadline_s=poll_deadline_s,
                queue=spec.part_queue)

    done = await asyncio.gather(*(one(i, c) for i, c in enumerate(chunks, start=1)))
    return [part for part in done if part is not None]


async def fold(lines: list[str], spec: FoldSpec, context: dict[str, str],
               *, poll_deadline_s: float | None = None,
               ) -> tuple[dict[str, Any], dict[str, Any]]:
    """Строки → (выжимка, отчёт о работе). Никогда не бросает.

    Отчёт идёт в metadata события, чтобы потеря или частичный провал были
    видны, а не молча растворились в тексте выжимки.
    """
    chars = sum(len(line) + 1 for line in lines)
    chunks, truncated = windows(lines, limit=spec.window_chars,
                                max_windows=spec.max_windows)
    report = {"transcript_chars": chars, "windows": len(chunks),
              "truncated": truncated, "distilled": True}
    if truncated:
        log.warning("%s: текст %d символов не влез в %d окон — хвост не осмыслен",
                    spec.name, chars, spec.max_windows)
    if not chunks:
        return dict(spec.empty), {**report, "distilled": False}

    if len(chunks) == 1:
        result = await _one(
            {**context, "scope": "текст", "transcript": chunks[0]},
            spec, max_tokens=spec.part_tokens, capability=spec.part_capability,
            poll_deadline_s=poll_deadline_s, queue=spec.part_queue)
        if result is None:
            return dict(spec.empty), {**report, "distilled": False}
        return result, report

    parts = await _map(chunks, spec, context, poll_deadline_s)
    if not parts:
        return dict(spec.empty), {**report, "distilled": False}

    values = {**context, "parts": json.dumps(parts, ensure_ascii=False, indent=1)}
    tokens = min(spec.part_tokens + 400 * len(parts), 4000)
    how = "llm"
    try:
        merged = await _one(values, spec, merge=True, max_tokens=tokens,
                            capability=spec.merge_capability,
                            poll_deadline_s=poll_deadline_s, queue=spec.merge_queue)
    except LLMCoolingDown:
        # Умный пул закрыт — но части уже осмыслены, и выбрасывать их, чтобы
        # переделать всё через час, дороже, чем собрать дешёвым пулом. Замер
        # доступности умного: единицы вызовов в час против сотен у дешёвого,
        # так что «подождём» здесь означает «сутки». Чем собрано — видно в
        # метаданных события, а не замазано.
        if spec.part_capability == spec.merge_capability:
            raise
        log.info("%s: умный пул закрыт, собираю частями через %s",
                 spec.name, spec.part_capability)
        merged = await _one(values, spec, merge=True, max_tokens=tokens,
                            capability=spec.part_capability,
                            poll_deadline_s=poll_deadline_s, queue=spec.part_queue)
        how = f"llm:{spec.part_capability}"
    if merged is None:
        # Слить моделью не вышло — событие всё равно должно быть полным.
        return stitch(parts, spec), {**report, "merged": "mechanical"}
    return merged, {**report, "merged": how, "parts": len(parts)}
