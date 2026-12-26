"""Разделение dispatcher.py: состав и порядок шагов те же, что в цельном файле до этапа 8.

Эталон снят со старого `bot_telegram/dispatcher.py` (456 строк): список функций, для
каждой асинхронной — по порядку в тексте, какие асинхронные шаги диспетчера она
вызывает, с какими статусами отпускает карточку и в каком порядке выбирает очереди.
"""
from __future__ import annotations

import ast
import inspect

import pytest
from bot_telegram import dispatch_delivery, dispatch_handoff, dispatch_state, dispatcher

MODULES = (dispatcher, dispatch_state, dispatch_delivery, dispatch_handoff)

OLD_FUNCTIONS = [
    "_ref_value", "recipient_of", "_is_fallback", "_dispatch_recipient", "_fast_public_voice",
    "dispatch_body", "fallback_body", "_with", "_without", "_post", "backoff_s", "_delivered",
    "_newest_reply", "_attempt", "_switch_to_voice_fallback", "_settle_fallback", "_offer",
    "_offer_lapsed", "_settle", "_retry_or_block", "_pending", "_settle_pending",
    "dispatch_one", "_dispatch_one", "run_forever",
]

# Асинхронные шаги и шаги, которые каждый из них вызывает, по порядку в тексте.
OLD_STEPS = {
    "_fast_public_voice": [],
    "_post": [],
    "_delivered": [],
    "_newest_reply": [],
    "_attempt": ["_fast_public_voice", "_post"],
    "_switch_to_voice_fallback": ["_attempt"],
    "_settle_fallback": ["_retry_or_block", "_newest_reply", "_offer"],
    "_offer": ["_fast_public_voice", "_fast_public_voice"],
    "_offer_lapsed": ["_fast_public_voice", "_switch_to_voice_fallback"],
    "_settle": ["_settle_fallback", "_offer_lapsed", "_delivered", "_newest_reply", "_offer",
                "_fast_public_voice", "_switch_to_voice_fallback", "_retry_or_block"],
    "_retry_or_block": ["_attempt"],
    "_pending": [],
    "_settle_pending": ["_pending", "_settle"],
    "dispatch_one": ["_dispatch_one"],
    "_dispatch_one": ["_settle_pending", "_attempt"],
    "run_forever": ["dispatch_one"],
}

# Статусы `tasks.release` в каждом шаге, по порядку в тексте.
OLD_RELEASES = {
    "_attempt": ["blocked", "blocked", "blocked"],
    "_switch_to_voice_fallback": ["done"],
    "_settle_fallback": ["blocked"],
    "_offer": ["open", "blocked", "blocked"],
    "_offer_lapsed": ["blocked"],
    "_settle": ["open"],
    "_retry_or_block": ["blocked"],
}

# Новое место каждой функции.
PLACEMENT = {
    dispatch_state: ["_ref_value", "recipient_of", "_is_fallback", "_dispatch_recipient",
                     "_with", "_without", "backoff_s"],
    dispatch_delivery: ["_fast_public_voice", "dispatch_body", "fallback_body", "_post",
                        "_delivered", "_newest_reply", "_attempt", "_retry_or_block"],
    dispatch_handoff: ["_switch_to_voice_fallback", "_settle_fallback", "_offer", "_offer_lapsed"],
    dispatcher: ["_settle", "_pending", "_settle_pending", "dispatch_one", "_dispatch_one",
                 "run_forever"],
}


def _functions(module) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    tree = ast.parse(inspect.getsource(module))
    return {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)}


def _all_functions() -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    found: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for module in MODULES:
        for name, node in _functions(module).items():
            assert name not in found, f"{name} определена дважды"
            found[name] = node
    return found


def _in_order(node: ast.AST) -> list[ast.AST]:
    return sorted((n for n in ast.walk(node) if hasattr(n, "lineno")),
                  key=lambda n: (n.lineno, n.col_offset))


def test_same_functions_no_more_no_less():
    assert sorted(_all_functions()) == sorted(OLD_FUNCTIONS)


def test_each_function_in_its_module():
    assert {m.__name__: sorted(_functions(m)) for m in MODULES} == {
        m.__name__: sorted(names) for m, names in PLACEMENT.items()}


def test_async_steps_and_their_order_unchanged():
    found = _all_functions()
    steps = {name: node for name, node in found.items() if isinstance(node, ast.AsyncFunctionDef)}
    assert sorted(steps) == sorted(OLD_STEPS)
    for name, node in steps.items():
        called = [n.id for n in _in_order(node) if isinstance(n, ast.Name) and n.id in OLD_STEPS]
        assert called == OLD_STEPS[name], name


@pytest.mark.parametrize("name", sorted(OLD_STEPS))
def test_release_statuses_unchanged(name):
    node = _all_functions()[name]
    statuses = [ast.literal_eval(k.value) for n in _in_order(node)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "release"
                for k in n.keywords if k.arg == "status"]
    assert statuses == OLD_RELEASES.get(name, [])


def test_queue_order_veranda_then_vera():
    node = _all_functions()["_dispatch_one"]
    projects = [ast.unparse(k.value) for n in _in_order(node)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                and n.func.attr == "next_task"
                for k in n.keywords if k.arg == "project"]
    assert projects == ["'Veranda'", "DEFAULT_PROJECT"]


def test_owner_check_before_loop():
    first = _all_functions()["run_forever"].body[0]
    assert isinstance(first, ast.If) and ast.unparse(first.test) == "owner_id == 0"


def test_constants_unchanged():
    s = dispatch_state
    assert (s.DISPATCHED_PREFIX, s.ATTEMPTS_PREFIX, s.NEXT_AT_PREFIX, s.OWNER_OFFICE_REF,
            s.OFFERED_PREFIX, s.OFFER_ID_PREFIX, s.OFFER_RETRY_PREFIX, s.REPLY_SEEN_PREFIX,
            s.RECIPIENT_PREFIX) == (
        "dispatched:", "dispatch_attempts:", "dispatch_next_at:", "owner_dispatch: dot",
        "handoff_offered:", "handoff_offer_id:", "offer_retry:", "voice_reply_seen:",
        "result_recipient:")
    assert (s.MAX_ATTEMPTS, s.LEASE_S, s.PASS_IDLE_S, s.RECEIPT_WAIT_S, s.FALLBACK_WAIT_S,
            s.JITTER, s.TITLE_CHARS) == (3, 60, 300, 600, 4200, 0.2, 120)
    assert s.BLOCKED_NOTE == "получатель не подтвердил получение"
    assert s.OFFER_BLOCKED_NOTE == "получатель не принял передачу задачи"
    assert s.UNVERIFIED_OFFICE_NOTE == "маршрут Office не подтверждён сохранённым origin"


def test_journal_keeps_the_old_logger_name():
    assert {m.log.name for m in (dispatcher, dispatch_delivery, dispatch_handoff)} == {
        "bot_telegram.dispatcher"}


@pytest.mark.parametrize("module", MODULES, ids=lambda m: m.__name__)
def test_module_is_at_most_200_lines(module):
    assert len(inspect.getsource(module).splitlines()) <= 200
