"""Каждый запрос к модели с JSON маскирует данные до кодирования. Значения придуманы и собраны из частей."""
from __future__ import annotations

import ast
import contextlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from dashboard.console import pm_brief, pm_role
from dashboard.console.inbox import dispatch
from server_dispatcher.prompt import build_prompt
from vera_shared.agent_runtime.prompt import variable_part
from vera_shared.graph import pair_roles_prompt, rel_verify
from vera_shared.graph.pair_roles_types import Evidence, PackMessage, PairSide
from vera_shared.llm import agent_registry as registry
from vera_shared.llm.redact_boundary import MaskedText, redact_messages
from vera_shared.memory import judge
from vera_shared.redact_view import MASK, redact_view
from vera_shared.voice_help import completeness

C = "CANARY"
KEY = "gh" + "p_" + C * 4
TEXT = f'Игорь из Ромашки\n{KEY}\n\t{KEY}\n"пароль: {C}p9!"\nдальше\\конец'
CLEAN = redact_view(TEXT)


class Stop(Exception):
    pass


async def _sent(monkeypatch, module, name, call) -> dict:
    """Аргументы вызова модели. Ответ не нужен."""
    seen = {}

    async def model(messages=None, **kwargs):
        seen.update(kwargs, messages=messages)
        raise Stop

    monkeypatch.setattr(module, name, model)
    with contextlib.suppress(Stop):
        await call()
    return seen


def _evidence() -> Evidence:
    message = PackMessage("m1", "2026-03-01", "dm", "B", TEXT)
    return Evidence(PairSide("A", 1, "Игорь", True), PairSide("B", 2, "Виктор"), {}, (message,), "d")


def _dispatcher(**kwargs) -> list[dict]:
    item = SimpleNamespace(source="mono", account="a", kind="k", received_at=None, summary=TEXT)
    context = {"thread": [{"author": "A", "at": "t", "text": TEXT}]}
    return build_prompt(SimpleNamespace(text="правила"), item, context, owner_answer=TEXT, **kwargs).messages()


def _pm(**kwargs) -> list[dict]:
    row = {"project": "vera", "title": "t", "goal": TEXT, "event_id": 1, "trusted": True}
    return pm_brief.messages(row, "правила", [], **kwargs)


def _question() -> list[dict]:
    return pm_role.question_request({"project": "vera"}, TEXT, "правила", {}, {}).messages


QUERY = rel_verify.EdgeQuery(1, "Игорь", "works_at", "Ромашки")


async def _path(name: str, monkeypatch) -> tuple[list[dict], int]:
    """(сообщения, сколько раз в них встречается исходный текст)."""
    if name == "pair_roles":
        return [{"role": "user", "content": pair_roles_prompt.render_prompt(_evidence())}], 1
    if name == "agent_runtime":
        return [{"role": "user", "content": variable_part({"text": TEXT})}], 1
    if name == "dispatcher":
        return _dispatcher(), 3
    if name == "pm_brief":
        return _pm(correction="Поле пустое", previous=TEXT), 2
    if name == "pm_question":
        return _question(), 1
    calls = {
        "rel_verify": (rel_verify, "chat_async", lambda: rel_verify.verify_edge(QUERY, TEXT), 1),
        "memory_judge": (judge, "memory_chat", lambda: judge.same_fact(TEXT, TEXT), 2),
        "voice_completeness": (completeness, "chat_async", lambda: completeness.judge(TEXT), 1),
    }
    module, attr, call, times = calls[name]
    return (await _sent(monkeypatch, module, attr, call))["messages"], times


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["pair_roles", "agent_runtime", "dispatcher", "pm_brief", "pm_question",
                                  "rel_verify", "memory_judge", "voice_completeness"])
async def test_path_masks_before_json_and_keeps_the_json_whole(name, monkeypatch):
    messages, times = await _path(name, monkeypatch)
    # Без границы: очередь диспетчера и PM отправляют сообщения как есть.
    assert C not in json.dumps(messages, ensure_ascii=False)
    body = redact_messages(messages)[-1]["content"]
    assert body == messages[-1]["content"], "граница не трогает готовый JSON"
    assert body.count(json.dumps(CLEAN, ensure_ascii=False)) == times and MASK in CLEAN


@pytest.mark.asyncio
async def test_legacy_dispatcher_masks_the_owner_answer(monkeypatch):
    async def packet(_rows):
        return {"inputs": [{"id": 1}]}, {}

    monkeypatch.setattr(dispatch.context, "packet", packet)
    row = {"id": 1, "owner_answer": TEXT, "_policy": SimpleNamespace(prompt="правила")}
    seen = await _sent(monkeypatch, dispatch, "chat_async",
                       lambda: dispatch._decide_project([row], "", None, 1.0, None, ""))
    assert json.loads(redact_messages(seen["messages"])[1]["content"])["inputs"] == [
        {"id": 1, "owner_answer": CLEAN}]


@pytest.mark.asyncio
@pytest.mark.parametrize("agent", ["pair-roles", "rel-verify"])
async def test_saved_template_replaces_the_default_around_masked_values(agent, sqlite_db):
    """Значения уже скрыты, поэтому шаблон в сообщении находится и меняется, а его секрет скрыт."""
    if agent == "pair-roles":
        values = pair_roles_prompt.pair_template_vars(_evidence())
    else:
        values = {"text": json.dumps(CLEAN, ensure_ascii=False), "claim": "x"}
    slots = " ".join("{" + key + "}" for key in values)
    await registry.save_prompt(agent, f"Свой шаблон {KEY} {slots}", 0)
    content = MaskedText(registry.TEMPLATES[agent].format(**values))
    sent = redact_messages([{"role": "user", "content": content}])
    result = await registry.prepare_payload(agent, {"messages": sent}, template_vars=values, redact_input=True)
    text = result["messages"][0]["content"]
    assert f"Свой шаблон {MASK} " in text and C not in text
    assert all(value in text for value in values.values())


# --- Новый сборщик запроса ----------------------------------------------------------------------

ROOT = Path(__file__).resolve().parents[2]
# Модуль говорит с моделью: собирает сообщения, берёт её шаблон или вызывает её.
MODEL = re.compile(r'"role": "(?:user|system|assistant)"|\bchat_async|\bchat_via_broker|\bmemory_chat\b'
                   r"|\bTEMPLATES\b|\bprompt_json\b|\bstudio_broker\.submit\b|\bengine\.send\b")
ENCODERS = {"json.dumps", "dumps", "prompt_json", "repr"}
CONSOLE = "services/dashboard/src/dashboard/console/"
SHARED = "shared/vera_shared/"
MEDIA = "services/media-worker/src/media_worker/repository.py"
SEARCH = "services/brain-search/src/brain_search/agent.py"
# (файл, что кодируется): почему маскировать здесь не надо.
ALLOWED = {
    (SHARED + "llm/prompt_json.py", "value"): "сама функция",
    (SHARED + "llm/nightly_analyst.py", "{'stage': stage, **redact_tree(source.model_dump())}"): "скрыто здесь же",
    (SHARED + "graph/clusters.py", "payload"): "запись в базу",
    (MEDIA, "failure"): "код и время сбоя, пишутся в метаданные события",
    (MEDIA, "facts"): "запись в базу",
    (MEDIA, "extra_meta or {}"): "запись в базу",
    (MEDIA, "carry_meta or {}"): "запись в базу",
    (MEDIA, "carry_meta if keep_job and carry_meta else {}"): "запись в базу",
    (SHARED + "office/agents/vera_runner.py", "payload"): "сервисы его пока не вызывают",
    (SHARED + "graph/rel_verify.py", "[self.event_id, self.subject, self.predicate, self.object]"): "ключ кэша",
    (SHARED + "agent_runtime/prompt.py", "value"): "каталог инструментов из кода",
    (SHARED + "llm/fold.py", "parts"): "ответы модели на уже скрытый текст",
    (SHARED + "hub/connector_reads.py", "spec"): "проверка: описание с секретом отбрасывается",
    (SHARED + "hub/connector_reads.py", "{'source': self.name, 'text': self.text}"): "text скрыт в read_context",
    (SHARED + "hub/connector_reads.py", "{'task': task, 'tools': list(catalog.values())}"): "с секретом не идёт",
    (SHARED + "room/qa_broker.py", "facts"): "поля скрыты в check",
    (SEARCH, "obs"): "execute_tool отдаёт скрытое",
    (SEARCH, "candidate"): "execute_tool отдаёт скрытое",
    (SEARCH, "t.params_schema"): "схема из кода",
    (CONSOLE + "employee_tasks.py", "{'role': job.role, 'tools': tools, 'task': job.task}"): "с секретом не идёт",
    (CONSOLE + "department/decision.py", "[payload.get('room'), payload['task_id']]"): "ключ",
    (CONSOLE + "department/decision.py", "parts"): "ключ",
    (CONSOLE + "studio_team/engine.py", "[key, agent['version'], rev, prompt, priority, previous, run, index, "
                                        "scope.receipt]"): "отпечаток",
    (CONSOLE + "office_pm.py", "(project.casefold(), ' '.join(title.casefold().split()), "
                               "' '.join(goal.casefold().split()), trusted)"): "отпечаток",
    # Ниже маскирования целого запроса не было и раньше: поля отбирает сам модуль.
    (CONSOLE + "department/decision.py", "context"): "событие и документы скрыты при чтении",
    (CONSOLE + "studio_team/engine.py", "context"): "источники Студии",
    (CONSOLE + "financier/agent.py", "catalog"): "каталог из кода",
}


def _raw_json(source: str) -> set[str]:
    """Что модуль, говорящий с моделью, кодирует в JSON без маскирования."""
    if not MODEL.search(source):
        return set()
    found = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and node.args and ast.unparse(node.func) in ENCODERS:
            found.add(ast.unparse(node.args[0]))
        elif isinstance(node, ast.Attribute) and node.attr == "model_dump_json":
            found.add(ast.unparse(node))
        elif isinstance(node, ast.FormattedValue) and isinstance(node.value, ast.Dict | ast.DictComp):
            found.add(ast.unparse(node.value))
    return found


def test_new_model_request_must_mask_before_json():
    found = {(path.relative_to(ROOT).as_posix(), what)
             for top in ("services", "shared") for path in (ROOT / top).rglob("*.py")
             for what in _raw_json(path.read_text(encoding="utf-8"))}
    assert not found - set(ALLOWED), "собирай JSON для модели через masked_json или untrusted_json_message"
    assert not set(ALLOWED) - found, "исключение больше не нужно, убери его"


@pytest.mark.parametrize("line", [
    'chat_async(messages=[{"role": "user", "content": json.dumps({"text": body})}])',
    'chat_async(messages=[{"role": "user", "content": redact_view(prompt_json({"text": body}))}])',
    'body = dumps({"text": body})\nmemory_chat(messages=ask(body))',
    'memory_chat(messages=ask(repr({"text": body})))',
    """memory_chat(messages=ask(f"Данные: {({'text': body})}"))""",
])
def test_the_check_sees_a_raw_builder(line):
    assert _raw_json(line) == {"{'text': body}"}


def test_the_check_sees_a_dumped_model():
    assert _raw_json("memory_chat(messages=ask(event.model_dump_json()))") == {"event.model_dump_json"}


def test_the_check_accepts_a_masked_builder():
    assert not _raw_json('chat_async(messages=[{"role": "user", "content": masked_json({"text": body})}])')
