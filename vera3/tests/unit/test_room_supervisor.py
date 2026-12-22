"""Постоянный слушатель: один ход на сигнал, конечные повторы, выключен по умолчанию, без секретов."""
from __future__ import annotations

import io
import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))

import room_listener_state as memory  # noqa: E402
import room_supervisor as sup  # noqa: E402
import room_turn as turn  # noqa: E402
from executor_state import StateFile  # noqa: E402
from room_limits import SubscriptionLimit  # noqa: E402
from room_mcp_client import ToolError  # noqa: E402
from room_registration import RegistrationError, session_file  # noqa: E402
from room_signal import Signal  # noqa: E402

URL = "https://vera.test/mcp"
HANDLE = "li_1~private-handle"
OFF_KEYS = ("ROOM_LISTENER", "ROOM_LISTENER_CLIENT", "ROOM_LISTENER_WORKSPACE", "ROOM_LISTENER_TURN_S",
            "ROOM_LISTENER_POOL", "ROOM_LISTENER_MAX_HOUR", "ROOM_LISTENER_MAX_DAY",
            "ROOM_MCP_TOKEN", "ROOM_EXECUTOR_MODEL", "ROOM_EXECUTOR_SESSION", "VERA_MCP_URL")
NO_GAP = memory.Limits(hour=60, day=500, gap_s=0.0)


class Office:
    """Room глазами слушателя: все адресные сообщения касаются этой сессии."""

    def __init__(self) -> None:
        self.pages: list[dict[str, Any]] = []
        self.version = 0
        self.cursor = 0

    def select(self, messages: list[dict[str, Any]]) -> list[Signal]:
        return [Signal(message["id"]) for message in messages if message["to"]]

    def page(self, _after: int) -> dict[str, Any]:
        return self.pages.pop(0)

    def trace(self) -> frozenset[int]:
        return frozenset(range(self.version))

    def acknowledged(self) -> int:
        return self.cursor


class Bench:
    """Ответы сервера по списку; когда он исчерпан, сервер отзывает доступ."""

    def __init__(self, path: Path, replies: list[dict[str, Any] | None], codes: list[Any] | None = None,
                 step_s: float = 80.0, limits: memory.Limits = NO_GAP, now: float = 1e9,
                 proof: str = "ack") -> None:
        self.replies, self.codes, self.step_s = list(replies), list(codes or []), step_s
        self.now, self.proof = now, proof
        self.room = Office()
        self.state = memory.ListenerState(path / "state.json", limits, lambda: self.now)
        self.after: list[int | None] = []
        self.wakes: list[turn.Wake] = []
        self.starts: list[float] = []
        self.sleeps: list[float] = []
        self.reports = self.withdrawals = 0

    def wait(self, after: int | None) -> tuple[int, dict[str, Any] | None]:
        self.after.append(after)
        self.now += self.step_s
        if not self.replies:
            return sup.EXIT_AUTH, None
        reply = self.replies.pop(0)
        return (3, None) if reply is None else (sup.EXIT_OK, reply)

    def turn(self, wake: turn.Wake) -> turn.Outcome:
        self.wakes.append(wake)
        self.starts.append(self.now)
        step = self.codes.pop(0) if self.codes else 0
        if isinstance(step, turn.Outcome):
            return step
        code = step
        if code == 0 and self.proof == "ack" and wake.signals:
            self.room.cursor = wake.signals[-1].id
        if code == 0 and self.proof == "card":
            self.room.version += 1
        return turn.Outcome(code)

    def report(self) -> None:
        self.reports += 1

    def withdraw(self) -> None:
        self.withdrawals += 1

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds

    def run(self) -> int:
        return sup.Supervisor(wait=self.wait, turn=self.turn, report=self.report, room=self.room,  # type: ignore[arg-type]
                              state=self.state, withdraw=self.withdraw, sleep=self.sleep).run()


def _message(ident: int, to: str | None = "claude") -> dict[str, Any]:
    return {"id": ident, "to": to, "body": "i"}


def _wake(*idents: int) -> turn.Wake:
    return turn.Wake(tuple(Signal(ident) for ident in idents))


HINT = {"messages": [], "next_step": "room_task_next", "work_hint": "check"}


def test_addressed_messages_start_one_turn_and_are_not_replayed(tmp_path) -> None:
    bench = Bench(tmp_path, [None, {"messages": [_message(7), _message(8)]}])
    assert bench.run() == sup.EXIT_AUTH
    assert bench.wakes == [_wake(7, 8)] and bench.after == [None, None, 8]
    again = Bench(tmp_path, [])
    again.run()
    assert again.after == [8] and not again.wakes


def test_backlog_is_paged_at_once_into_one_turn(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(1, None), _message(2)], "more": True}])
    # Последняя страница пуста: раньше накопленное ждало бы следующего сообщения.
    bench.room.pages = [{"messages": [_message(3)], "more": True}, {"messages": []}]
    bench.run()
    assert bench.wakes == [_wake(2, 3)] and bench.after == [None, 3]


def test_long_backlog_is_split_and_every_message_is_named(tmp_path) -> None:
    idents = range(1, sup.BATCH + 3)
    bench = Bench(tmp_path, [{"messages": [_message(ident) for ident in idents]}])
    bench.run()
    assert [len(wake.signals) for wake in bench.wakes] == [sup.BATCH, 2]


def test_broadcast_and_passport_request_do_not_spend_a_turn(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(5, None)]},
                             {"messages": [], "passport_request": {"tool": "room_executor_report"}}])
    bench.run()
    assert not bench.wakes and bench.reports == 1 and bench.after == [None, 5, 5]


def test_empty_hint_turns_become_rare_and_a_restart_does_not_reset_them(tmp_path) -> None:
    bench = Bench(tmp_path, [HINT] * 1080)  # сутки подсказок каждые 80 с
    bench.run()
    assert 5 < len(bench.wakes) < 15
    restarted = Bench(tmp_path, [HINT] * 3, now=bench.now)
    restarted.run()
    assert not restarted.wakes
    # Обычное сообщение ход получает сразу, паузу подсказок оно не сбрасывает.
    mixed = Bench(tmp_path, [{"messages": [_message(9)]}, HINT], now=bench.now)
    mixed.run()
    assert mixed.wakes == [_wake(9)]


def test_hint_turn_that_did_work_keeps_the_short_pause(tmp_path) -> None:
    bench = Bench(tmp_path, [HINT] * 4, step_s=memory.HINT_PAUSE_S[0], proof="card")
    bench.run()
    assert len(bench.wakes) == 4


def test_failed_turn_repeats_the_same_wake_then_stops(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(3)]}], codes=[1, turn.EXIT_TIMEOUT, 0])
    assert bench.run() == sup.EXIT_AUTH
    assert bench.wakes == [_wake(3)] * 3 and bench.state.failures == 0
    assert bench.sleeps == list(sup.TURN_BACKOFF_S[:2])


@pytest.mark.parametrize("codes", [[1] * 99, [0] * 99])
def test_bad_message_costs_a_limited_number_of_turns(tmp_path, codes) -> None:
    """Код 0 без отметки и без изменений в карточках — тоже сбой."""
    now, spent = 1e9, 0
    for _ in range(20):  # часовые запуски
        bench = Bench(tmp_path, [{"messages": [_message(3)]}], codes=list(codes), now=now, proof="none")
        if bench.state.parked():
            now += 3600
            continue
        bench.state.unpark()
        assert bench.run() == sup.EXIT_TURNS
        spent += len(bench.wakes)
        now = bench.now + 3600
    assert spent == memory.MAX_FAILURES + 1
    for _ in range(2):
        now += memory.PARK_S
        bench = Bench(tmp_path, [], codes=list(codes), now=now, proof="none")
        if bench.state.after == 3:
            break
        bench.replies = [{"messages": [_message(3)]}]
        bench.state.unpark()
        bench.run()
        spent += len(bench.wakes)
    assert spent == memory.MAX_FAILURES + memory.MAX_PARKS - 1 and bench.state.after == 3


def test_changed_card_proves_the_work_without_an_acknowledgement(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(3)]}], proof="card")
    assert bench.run() == sup.EXIT_AUTH and len(bench.wakes) == 1


def test_turn_limits_hold_across_restarts(tmp_path) -> None:
    limits = memory.Limits(hour=3, day=5, gap_s=60.0)
    now, starts = 1e9, []
    for ident in range(1, 13):
        bench = Bench(tmp_path, [{"messages": [_message(ident)]}], step_s=1.0, limits=limits, now=now)
        bench.run()
        starts += bench.starts
        now = bench.now
    assert len(starts) == 12
    assert all(later - earlier >= 60 for earlier, later in zip(starts, starts[1:], strict=False))
    assert all(starts[i + 3] - starts[i] >= memory.HOUR_S for i in range(9))
    assert all(starts[i + 5] - starts[i] >= memory.DAY_S for i in range(7))


def test_interrupted_turn_counts_as_a_failure(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(3)]}])

    def die(_wake: turn.Wake) -> turn.Outcome:
        raise KeyboardInterrupt

    bench.turn = die  # type: ignore[method-assign]
    with pytest.raises(KeyboardInterrupt):
        bench.run()
    state = memory.ListenerState(tmp_path / "state.json", NO_GAP, lambda: bench.now)
    assert (state.failures, len(state.turns), state.after) == (1, 1, None)


def test_broken_state_file_does_not_free_the_hourly_limit(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{", encoding="utf-8")
    assert memory.ListenerState(path, memory.Limits(), lambda: 1e9).wait_s() == memory.HOUR_S


@pytest.fixture
def stopped(tmp_path, monkeypatch) -> tuple[memory.ListenerState, list[str], list[dict[str, Any]]]:
    """Слушатель остановлен кодом 4. Читать Room можно только без ожидания и регистрации."""
    monkeypatch.setattr(sup.Path, "home", lambda: tmp_path)
    with StateFile(session_file(URL, "Acer_Listener", ".json")) as held:
        held.save(HANDLE)
    state = memory.ListenerState(tmp_path / "state.json", NO_GAP, lambda: 1e9)
    state.seen, state.failures = 10, memory.MAX_FAILURES
    state.park()
    names: list[str] = []
    messages: list[dict[str, Any]] = []

    def call(_url: str, _token: str, name: str, args: dict[str, Any], _timeout: float = 30.0) -> dict[str, Any]:
        names.append(name)
        if name == "room_tasks":
            return {"tasks": [{"task_id": "t", "project": "Vera", "status": "open",
                               "responsible": "Acer_Listener"}]}
        assert name == "room_inbox" and args["after_id"] == 10 and args["max_body_chars"] == 1
        return {"messages": list(messages)}

    monkeypatch.setattr(sup, "call_tool", call)
    return state, names, messages


def test_stopped_listener_waits_for_a_new_message(stopped) -> None:
    state, names, messages = stopped
    assert not sup.may_start(URL, "t", "Acer_Listener", state) and state.parked()
    messages.append({"id": 11, "to": "claude", "from": "dot", "status": "request", "task_id": "other"})
    assert not sup.may_start(URL, "t", "Acer_Listener", state)
    messages.append({"id": 12, "to": "claude", "from": "dot", "status": "request", "task_id": "t"})
    assert sup.may_start(URL, "t", "Acer_Listener", state) and not state.parked()
    assert state.failures == memory.MAX_FAILURES - 1  # один новый сбой снова остановит
    assert set(names) == {"room_inbox", "room_tasks"}


def test_crash_before_the_stop_is_saved_still_stops(tmp_path) -> None:
    state = memory.ListenerState(tmp_path / "state.json", NO_GAP, lambda: 1e9)
    state.failures = memory.MAX_FAILURES
    assert not sup.may_start(URL, "t", "Acer_Listener", state) and state.parked()


@pytest.mark.parametrize("client", ["claude", "codex"])
def test_command_has_no_secret_and_no_permission_bypass(monkeypatch, client) -> None:
    monkeypatch.setattr(turn.shutil, "which", lambda name: f"/bin/{name}")
    line = " ".join(turn.build_argv(client))
    assert line.startswith(f"/bin/{client} ") and HANDLE not in line
    assert not any(word in line for word in ("dangerously", "bypass", "yolo", "full-auto"))
    monkeypatch.setattr(turn.shutil, "which", lambda _name: None)
    with pytest.raises(FileNotFoundError):
        turn.build_argv(client)


def test_child_environment_drops_listener_and_api_keys() -> None:
    source = dict.fromkeys(turn.HIDDEN_ENV, "secret") | {"PATH": "p", "VERA_ROOM_TOKEN": "own"}
    assert turn.child_env(source) == {"PATH": "p", "VERA_ROOM_TOKEN": "own"}


def test_prompt_names_messages_and_never_reads_the_common_feed() -> None:
    text = turn.build_prompt(HANDLE, "Acer_Listener", "listener-x",
                             turn.Wake((Signal(41, "card-1"), Signal(42))))
    assert HANDLE in text and "room_task_next" in text
    assert "id=41, task_id=card-1; id=42." in text
    assert 'room_ack(up_to_id=42, consumer="listener-x"' in text
    assert "Не отвечай на ответы" in text and "after_id" not in text
    assert 'kind="none"' in text and "Не вызывай room_inbox_wait" in text
    hint = turn.build_prompt(HANDLE, "Acer_Listener", "listener-x", turn.Wake())
    assert "room_message_get" not in hint and "room_ack" not in hint


def test_turn_gets_the_prompt_on_stdin_and_is_killed_on_timeout(tmp_path) -> None:
    check = "import sys; sys.exit(0 if sys.stdin.buffer.read().decode('utf-8') == 'ход' else 5)"
    seen: list[int] = []
    assert turn.run_turn([sys.executable, "-c", check], "ход", tmp_path, 60, seen.append) == turn.Outcome(0)
    assert len(seen) == 1
    slow = [sys.executable, "-c", "import time; time.sleep(60)"]
    assert turn.run_turn(slow, "", tmp_path, 0.5) == turn.Outcome(turn.EXIT_TIMEOUT)


def test_limit_line_is_found_in_the_real_output_of_a_process(tmp_path) -> None:
    script = ("import sys; sys.stdin.read(); print('work '*20000, file=sys.stderr); "
              "print('5-hour limit reached', file=sys.stderr); sys.exit(1)")
    outcome = turn.run_turn([sys.executable, "-c", script], "x" * 50_000, tmp_path, 60)
    assert outcome == turn.Outcome(1, SubscriptionLimit(None))


def test_subscription_limit_pauses_turns_without_counting_as_a_failure(tmp_path) -> None:
    reset = 1e9 + 4 * 86_400
    bench = Bench(tmp_path, [{"messages": [_message(3)]}],
                  codes=[turn.Outcome(1, SubscriptionLimit(reset)), 0])
    assert bench.run() == sup.EXIT_AUTH
    assert bench.wakes == [_wake(3)] * 2 and bench.withdrawals == 1 and bench.state.failures == 0
    assert bench.starts[1] == reset + memory.LIMIT_MARGIN_S


def test_unknown_reset_time_gives_a_long_pause_and_never_stops_the_listener(tmp_path) -> None:
    limit = turn.Outcome(1, SubscriptionLimit(None))
    bench = Bench(tmp_path, [{"messages": [_message(3)]}], codes=[limit] * 8)
    assert bench.run() == sup.EXIT_AUTH and len(bench.wakes) == 9
    assert all(later - earlier == memory.LIMIT_PAUSE_S
               for earlier, later in zip(bench.starts, bench.starts[1:], strict=False))


def test_limit_pause_survives_a_restart_and_a_wrong_clock(tmp_path) -> None:
    path = tmp_path / "state.json"
    memory.ListenerState(path, NO_GAP, lambda: 1e9).limit(1e9 + 86_400)
    restarted = memory.ListenerState(path, NO_GAP, lambda: 1e9 + 3600)
    assert restarted.limited() and restarted.wait_s() == 86_400 + memory.LIMIT_MARGIN_S - 3600
    assert not memory.ListenerState(path, NO_GAP, lambda: 1e9 - 30 * 86_400).limited()


def test_replaced_instance_stops_the_listener(monkeypatch) -> None:
    def refuse(*_args: Any) -> dict[str, Any]:
        raise ToolError("stale_instance: synthetic")

    monkeypatch.setattr(sup, "call_tool", refuse)
    with pytest.raises(sup.InstanceReplaced):
        sup.guarded_call(URL, "t", "room_inbox_wait", {})


def test_short_outage_is_retried_and_a_long_one_gives_up() -> None:
    replies: list[Any] = [urllib.error.URLError("down"), ToolError("x"), "ok"]
    sleeps: list[float] = []

    def action() -> str:
        reply = replies.pop(0) if replies else TimeoutError()
        if isinstance(reply, Exception):
            raise reply
        return reply

    assert sup.steady(action, sleeps.append) == "ok" and sleeps == [1.0, 2.0]
    with pytest.raises(RegistrationError, match="TimeoutError"):
        sup.steady(action, sleeps.append)


@pytest.fixture
def wired(tmp_path, monkeypatch) -> list[dict[str, Any]]:
    """supervise без сети: регистрация готова, доступ отзывают на втором опросе."""
    calls: list[dict[str, Any]] = []

    def call(_url: str, _token: str, name: str, args: dict[str, Any], _timeout: float = 30.0) -> dict[str, Any]:
        if name == "room_history":
            return {"messages": [{"id": 4}]}
        assert name == "room_inbox_wait" and args["max_body_chars"] == 1
        calls.append(args)
        if len(calls) > 1:
            raise urllib.error.HTTPError(URL, 401, "x", {}, io.BytesIO())  # type: ignore[arg-type]
        return {"messages": [_message(5, None)]}

    monkeypatch.setattr(sup.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sup, "adopt_children", lambda: None)
    monkeypatch.setenv("ROOM_EXECUTOR_SESSION", "Acer_Listener")
    monkeypatch.setattr(sup, "build_argv", lambda _client: ["cli"])
    monkeypatch.setattr(sup, "register_listener", lambda *_args, **_kwargs: (HANDLE, tmp_path / "rules.md"))
    monkeypatch.setattr(sup, "call_tool", call)
    return calls


def test_without_consent_the_server_is_neither_probed_nor_sent_pool(wired, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sup, "tool_parameters", lambda *_args: pytest.fail("no probe when off"))
    assert sup.supervise(URL, "t", "claude", tmp_path, 60) == sup.EXIT_AUTH
    assert len(wired) == 2 and all("pool" not in args for args in wired)
    # Без сохранённого состояния старые сообщения не воспроизводятся.
    assert [args["after_id"] for args in wired] == [4, 5]


def test_limited_listener_waits_before_it_registers(wired, tmp_path, monkeypatch) -> None:
    order: list[str] = []
    monkeypatch.setattr(sup, "hold", lambda *_args: order.append("hold"))
    monkeypatch.setattr(sup, "register_listener",
                        lambda *_args, **_kwargs: order.append("register") or (HANDLE, tmp_path / "rules.md"))
    sup.supervise(URL, "t", "claude", tmp_path, 60)
    assert order[:2] == ["hold", "register"]


@pytest.mark.parametrize("pool", [False, True])
def test_limit_withdraws_the_pool_consent(wired, tmp_path, monkeypatch, pool) -> None:
    sent: list[dict[str, Any]] = []

    class Probe:
        def __init__(self, **parts: Any) -> None:
            self.run = lambda: parts["withdraw"]() or 0

    monkeypatch.setattr(sup, "Supervisor", Probe)
    monkeypatch.setattr(sup, "ensure_pool", lambda *_args: None)
    monkeypatch.setattr(sup, "guarded_call", lambda _url, _token, name, args: sent.append(
        {"name": name, **args}) or {"messages": []})
    memory.ListenerState(session_file(URL, "Acer_Listener", ".listener.json"), NO_GAP).move(1)
    assert sup.supervise(URL, "t", "claude", tmp_path, 60, pool) == 0
    assert [call["name"] for call in sent] == ["room_inbox_wait"] * pool
    assert all("pool" not in call and call["session"] == "Acer_Listener" for call in sent)


def test_passport_refusal_does_not_stop_the_listener(wired, tmp_path, monkeypatch) -> None:
    seen: list[Any] = []

    class Probe:
        def __init__(self, **parts: Any) -> None:
            self._report = parts["report"]

        def run(self) -> int:
            self._report()
            return 0

    def passport(_call: Any, _instance: str) -> None:
        seen.append(errors[0])
        raise errors.pop(0)

    errors: list[Exception] = [RegistrationError("refused"), sup.InstanceReplaced("gone")]
    monkeypatch.setattr(sup, "Supervisor", Probe)
    monkeypatch.setattr(sup, "send_passport", passport)
    assert sup.supervise(URL, "t", "claude", tmp_path, 60) == 0
    with pytest.raises(sup.InstanceReplaced):
        sup.supervise(URL, "t", "claude", tmp_path, 60)


def test_consent_goes_with_instance_and_session_in_every_poll(wired, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sup, "tool_parameters", lambda *_args: frozenset({"pool"}))
    assert sup.supervise(URL, "t", "claude", tmp_path, 60, True) == sup.EXIT_AUTH
    assert len(wired) == 2
    assert all((args["pool"], args["instance"], args["session"]) == (True, HANDLE, "Acer_Listener")
               for args in wired)


def test_old_server_stops_before_registration(wired, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(sup, "tool_parameters", lambda *_args: frozenset({"to"}))
    monkeypatch.setattr(sup, "register_listener", lambda *_args, **_kwargs: pytest.fail("must not register"))
    with pytest.raises(sup.PoolUnsupported):
        sup.supervise(URL, "t", "claude", tmp_path, 60, True)
    assert not wired


@pytest.mark.parametrize("text", ["Error executing tool room_inbox_wait", "unknown parameter: pool"])
def test_refusal_after_a_server_rollback_stops_instead_of_retrying(wired, tmp_path, monkeypatch, text) -> None:
    schemas = [frozenset({"pool"}), frozenset({"to"})]
    calls: list[str] = []

    def refuse(_url: str, _token: str, name: str, *_args: Any) -> dict[str, Any]:
        if name == "room_history":
            return {"messages": []}
        calls.append(name)
        raise ToolError(text)

    monkeypatch.setattr(sup, "tool_parameters", lambda *_args: schemas.pop(0))
    monkeypatch.setattr(sup, "call_tool", refuse)
    with pytest.raises(sup.PoolUnsupported):
        sup.supervise(URL, "t", "claude", tmp_path, 60, True)
    assert calls == ["room_inbox_wait"] and not schemas


def test_other_refusal_stays_a_retryable_tool_error(monkeypatch) -> None:
    def refuse(*_args: Any) -> dict[str, Any]:
        raise ToolError("connection pool timeout")

    monkeypatch.setattr(sup, "call_tool", refuse)
    monkeypatch.setattr(sup, "tool_parameters", lambda *_args: frozenset({"pool"}))
    with pytest.raises(ToolError):
        sup.pool_call(URL, "t", "room_inbox_wait", {"pool": True})
    monkeypatch.setattr(sup, "tool_parameters", lambda *_args: pytest.fail("no probe when off"))
    with pytest.raises(ToolError):
        sup.pool_call(URL, "t", "room_inbox_wait", {})


def test_enrollment_waits_for_the_network_but_not_for_a_refusal(monkeypatch) -> None:
    replies: list[Any] = [urllib.error.URLError("down"), (HANDLE, Path("rules.md"))]
    sleeps: list[float] = []

    def register(_url: str, _token: str, *, recover: bool, refuse: frozenset[str]) -> Any:
        assert recover and "dot" in refuse
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(sup, "register_listener", register)
    assert sup.enroll(URL, "t", sleeps.append) == (HANDLE, Path("rules.md"))
    assert sleeps == [1.0]
    replies.append(urllib.error.HTTPError(URL, 401, "x", {}, io.BytesIO()))  # type: ignore[arg-type]
    with pytest.raises(RegistrationError, match="401"):
        sup.enroll(URL, "t", sleeps.append)
    assert sleeps == [1.0]


@pytest.fixture
def settings(tmp_path, monkeypatch) -> Path:
    for key in OFF_KEYS:
        # setenv before delenv: monkeypatch then also removes what load_env adds.
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    monkeypatch.setattr(sup.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sup.logging, "basicConfig", lambda **_kwargs: None)
    path = tmp_path / "room.env"
    path.write_text(f"ROOM_MCP_TOKEN=secret-token\nROOM_EXECUTOR_MODEL=test-model-1\n"
                    f"ROOM_EXECUTOR_SESSION=Acer_Listener\nVERA_MCP_URL={URL}\n"
                    f"ROOM_LISTENER_CLIENT=claude\nROOM_LISTENER_WORKSPACE={tmp_path}\n",
                    encoding="utf-8")
    return path


def test_listener_is_off_by_default(settings, monkeypatch) -> None:
    monkeypatch.setattr(sup, "supervise", lambda *_args: pytest.fail("must stay off"))
    assert sup.main(["--env-file", str(settings)]) == 0


def test_enabled_listener_runs_once_per_session(settings, monkeypatch, capsys) -> None:
    settings.write_text(settings.read_text(encoding="utf-8") + "ROOM_LISTENER=on\n", encoding="utf-8")
    calls: list[tuple[Any, ...]] = []

    def supervise(*args: Any) -> int:
        calls.append(args)
        return sup.EXIT_TURNS

    monkeypatch.setattr(sup, "supervise", supervise)
    assert sup.main(["--env-file", str(settings)]) == sup.EXIT_TURNS
    assert calls[0][2] == "claude" and len(calls) == 1
    with StateFile(session_file(URL, "Acer_Listener", ".supervisor.json")):
        assert sup.main(["--env-file", str(settings)]) == sup.EXIT_BUSY
    assert len(calls) == 1
    output = capsys.readouterr()
    assert "secret-token" not in output.out + output.err


@pytest.mark.parametrize("line", ["ROOM_LISTENER_CLIENT=other", "ROOM_LISTENER_WORKSPACE=/missing-folder",
                                  "ROOM_LISTENER_MAX_HOUR=0", "ROOM_LISTENER_MAX_DAY=many"])
def test_wrong_setting_is_logged_before_exit(settings, monkeypatch, caplog, line) -> None:
    settings.write_text(settings.read_text(encoding="utf-8") + f"ROOM_LISTENER=on\n{line}\n", encoding="utf-8")
    monkeypatch.setattr(sup, "supervise", lambda *_args: pytest.fail("must not start"))
    with pytest.raises(SystemExit):
        sup.main(["--env-file", str(settings)])
    assert line.partition("=")[0] in caplog.text and "secret-token" not in caplog.text


@pytest.mark.parametrize(("error", "code", "reason"), [
    (RegistrationError("HTTP 401"), sup.EXIT_AUTH, "HTTP 401"),
    (ToolError("registration_conflict: private text"), sup.EXIT_AUTH, "registration_conflict"),
    (ToolError("private text"), sup.EXIT_AUTH, "ToolError"),
    (sup.GuardError("the turn did not stop"), sup.EXIT_GUARD, "the turn did not stop"),
    (PermissionError("private path"), sup.EXIT_GUARD, "PermissionError")])
def test_stop_reason_is_logged_without_server_text(settings, monkeypatch, caplog, error, code, reason) -> None:
    settings.write_text(settings.read_text(encoding="utf-8") + "ROOM_LISTENER=on\n", encoding="utf-8")

    def supervise(*_args: Any) -> int:
        raise error

    monkeypatch.setattr(sup, "supervise", supervise)
    assert sup.main(["--env-file", str(settings)]) == code
    assert reason in caplog.text and "private" not in caplog.text


@pytest.mark.parametrize(("line", "expected"), [("", False), ("ROOM_LISTENER_POOL=off\n", False),
                                                ("ROOM_LISTENER_POOL=on\n", True)])
def test_pool_consent_is_off_unless_the_setting_is_on(settings, monkeypatch, line, expected) -> None:
    settings.write_text(settings.read_text(encoding="utf-8") + "ROOM_LISTENER=on\n" + line, encoding="utf-8")
    seen: list[bool] = []

    def supervise(*args: Any) -> int:
        seen.append(args[5])
        return sup.EXIT_AUTH

    monkeypatch.setattr(sup, "supervise", supervise)
    assert sup.main(["--env-file", str(settings)]) == sup.EXIT_AUTH
    assert seen == [expected]


def test_mistyped_pool_setting_does_not_start(settings, monkeypatch) -> None:
    settings.write_text(settings.read_text(encoding="utf-8") + "ROOM_LISTENER=on\nROOM_LISTENER_POOL=yes\n",
                        encoding="utf-8")
    monkeypatch.setattr(sup, "supervise", lambda *_args: pytest.fail("must not start"))
    with pytest.raises(SystemExit, match="ROOM_LISTENER_POOL"):
        sup.main(["--env-file", str(settings)])


def test_unsupported_pool_has_its_own_exit_code_and_reason(settings, monkeypatch, capsys) -> None:
    settings.write_text(settings.read_text(encoding="utf-8") + "ROOM_LISTENER=on\nROOM_LISTENER_POOL=on\n",
                        encoding="utf-8")

    def supervise(*_args: Any) -> int:
        raise sup.PoolUnsupported

    monkeypatch.setattr(sup, "supervise", supervise)
    assert sup.main(["--env-file", str(settings)]) == sup.EXIT_POOL
    output = capsys.readouterr()
    assert "pool_unsupported" in output.err and "secret-token" not in output.out + output.err
