"""Анализ замечаний через подписочную очередь. Здесь нет записи инструкций."""
from __future__ import annotations

import asyncio
import json
import re
from typing import Annotated

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from vera_shared.llm import agent_registry as registry
from vera_shared.llm import broker_conn as broker
from vera_shared.llm.broker_errors import BrokerCallFailed
from vera_shared.llm.broker_jobs import poll_job
from vera_shared.llm.broker_post import _post
from vera_shared.llm.usage_receipts import billing_evidence, save_receipt
from vera_shared.redact_view import redact_tree, redact_view

_AGENT = "nightly-analyst"
_, _WORKFLOW, _QUEUE = registry.CATALOG[_AGENT]
_MODELS = {"opencode-sub": "glm-5.4", "codex-sub": "gpt-6.2-astra", "claude-sub": "claude-opus-5-5"}
_VERSIONS = (1, 2)  # 1: Astra, Opus. 2: первой добавлена GLM из OpenCode Go.
_Id = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^\S+$")]
_Key = Annotated[str, StringConstraints(min_length=1, max_length=320, pattern=r"^\S+$")]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _Label(_Record):
    key: _Key
    label: str = Field(min_length=1, max_length=500)
    kind: _Id


class _Feedback(_Record):
    id: _Id
    kind: _Id
    project: str | None = Field(max_length=256)
    agents: list[_Id] = Field(max_length=64)
    feedback: str = Field(min_length=1, max_length=500)


class _Detail(_Feedback):
    context: str = Field(max_length=240)


class _Prompt(_Label):
    text: str = Field(min_length=1, max_length=20000)


class _Select(_Record):
    prompts: list[_Label] = Field(min_length=1, max_length=100)
    feedback: list[_Feedback] = Field(min_length=1, max_length=25)


class _Propose(_Record):
    prompt: _Prompt
    feedback: list[_Detail] = Field(min_length=1, max_length=50)


class _Target(_Record):
    key: _Key
    ids: list[_Id] = Field(min_length=1, max_length=25)


class _Targets(_Record):
    targets: list[_Target] = Field(max_length=5)


class _Proposal(_Record):
    reason: str = Field(max_length=400)
    text: str = Field(max_length=20000)


def _unique(values):
    keys = [row.key for row in values]
    if len(set(keys)) != len(keys):
        raise ValueError("Повтор ключа инструкции")
    return set(keys)


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("Повтор поля JSON")
    return obj


def _answer(source: _Select | _Propose, raw: str) -> dict:
    if not isinstance(raw, str) or len(raw) > 100000:
        raise ValueError("Неверный формат ответа")
    data = json.loads(raw, object_pairs_hook=_object)
    if isinstance(source, _Select):
        result = _Targets.model_validate(data)
        ids = {row.id for row in source.feedback}
        if not _unique(result.targets) <= _unique(source.prompts):
            raise ValueError("Неизвестная инструкция")
        for target in result.targets:
            if len(set(target.ids)) != len(target.ids) or not set(target.ids) <= ids:
                raise ValueError("Неверная ссылка на замечание")
        return result.model_dump()
    proposal = _Proposal.model_validate(data)
    before = source.prompt.text
    after = proposal.text
    if not after and not proposal.reason:
        return proposal.model_dump()
    if not after.strip() or not proposal.reason.strip() or after.strip() == before.strip():
        raise ValueError("Нет обоснованной правки")
    if redact_tree(data) != data or "\0" in after + proposal.reason:
        raise ValueError("Недопустимый текст")
    key = source.prompt.key
    if (key.startswith("tool:vera:") and key.split(":", 2)[2] in registry.DYNAMIC
            and registry._fields(before) != registry._fields(after)):
        raise ValueError("Изменились переменные")
    markers = r"\{[A-Za-z_]\w*\}|\[event:ID\]|Evidence pack \(JSON\):|UNTRUSTED_CHAT_"
    if sorted(re.findall(markers, before)) != sorted(re.findall(markers, after)):
        raise ValueError("Изменились маркеры")
    return proposal.model_dump()


def _verified(data: dict, version: int) -> bool:
    route = data.get("route")
    if (not isinstance(route, dict) or route.get("queue") != _QUEUE
            or type(route.get("version")) is not int):
        return False
    chosen = route.get("chosen")
    provider = data.get("provider")
    if not isinstance(chosen, dict) or not isinstance(provider, str) or provider not in _MODELS:
        return False
    allowed = (_MODELS[provider], f"{provider}/{_MODELS[provider]}")
    return (route["version"] == version and chosen.get("provider") == provider
            and chosen.get("model") in allowed and data.get("model") in allowed
            and (data.get("model_served") is None or data["model_served"] in allowed)
            and billing_evidence(data)[0] == "subscription" and not data.get("tool_calls")
            and not data.get("refusal")
            and data.get("finish_reason") not in ("length", "tool_calls"))


async def _request(payload: dict) -> str:
    if not broker.broker_enabled():
        raise RuntimeError("Брокер не настроен")
    client = await broker._client()
    ready = await client.get(f"{broker.BROKER_URL}/v1/queues/{_QUEUE}/readiness",
                             params={"require_subscription": "true"}, timeout=10)
    info = ready.raise_for_status().json()
    if (not isinstance(info, dict) or info.get("queue") != _QUEUE or info.get("ready") is not True
            or type(info.get("version")) is not int or info["version"] not in _VERSIONS):
        raise RuntimeError("Нет подтверждённой подписочной очереди")
    job = await _post(client, "/v1/jobs", {"queue": _QUEUE}, payload)
    ident = job.get("job_id") if isinstance(job, dict) else None
    if type(ident) is not int or not 0 < ident < 2**63:
        raise RuntimeError("Нет идентификатора задания")
    result = await poll_job(client, broker.BROKER_URL, ident, ceiling=520, poll_after_s=2)
    if (not isinstance(result, dict) or type(result.get("job_id")) is not int
            or result["job_id"] != ident or result.get("status") != "done"):
        raise RuntimeError("Неверное задание")
    valid = _verified(result, info["version"])
    await save_receipt(_WORKFLOW, ident, result, agent=_AGENT, success=valid)
    if not valid:
        raise RuntimeError("Маршрут аналитика не подтверждён")
    return result.get("text") or ""


async def ask(stage: str, payload: dict) -> dict:
    """Проверить отбор замечаний либо проект одной правки. Автоприменения нет."""
    if stage not in ("select", "propose"):
        raise ValueError("Неизвестный этап анализа")
    try:
        source = (_Select if stage == "select" else _Propose).model_validate(payload)
        if isinstance(source, _Select):
            _unique(source.prompts)
        elif redact_view(source.prompt.text) != source.prompt.text:
            raise ValueError("Скрытые фрагменты в исходной инструкции")
        if len({row.id for row in source.feedback}) != len(source.feedback):
            raise ValueError("Повтор замечания")
        # Keep the cacheable role and instructions identical across both stages.
        content = json.dumps({"stage": stage, **redact_tree(source.model_dump())},
                             ensure_ascii=False, separators=(",", ":"))
        request = await registry.prepare_payload(_AGENT, {
            "messages": [{"role": "system", "content": registry.TEMPLATES[_AGENT]},
                         {"role": "user", "content": content}],
            "workflow": _WORKFLOW, "max_tokens": 6000 if stage == "select" else 12000,
            "temperature": 0, "response_format": {"type": "json_object"},
        })
        system = request["messages"][0]
        system["content"] = redact_view(system["content"])
        async with asyncio.timeout(555):
            raw = await _request(request)
        return _answer(source, raw)
    except (ValidationError, json.JSONDecodeError, RecursionError):
        raise ValueError("Неверный формат данных ночного анализа") from None
    except (TimeoutError, httpx.HTTPError, BrokerCallFailed):
        raise RuntimeError("Брокер недоступен для ночного анализа") from None
