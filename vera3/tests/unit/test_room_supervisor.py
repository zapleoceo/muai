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
import room_loop as loop  # noqa: E402
import room_supervisor as sup  # noqa: E402
import room_turn as turn  # noqa: E402
from executor_state import StateFile  # noqa: E402
from room_limits import SubscriptionLimit  # noqa: E402
from room_mcp_client import ToolError  # noqa: E402
from room_poll import EXIT_OK  # noqa: E402
from room_registration import RegistrationError, session_file  # noqa: E402
from room_signal import RoomView, Signal  # noqa: E402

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
        self.cursor = self.probe = 0
        self.renewed: list[tuple[int, int]] = []
        self.skipped: list[int] = []
        self.notices: list[str] = []

    def select(self, messages: list[dict[str, Any]]) -> list[Signal]:
        return [Signal(message["id"]) for message in messages if message["to"]]

    def page(self, _after: int) -> dict[str, Any]:
        return self.pages.pop(0)

    def trace(self) -> frozenset[int]:
        return frozenset(range(self.version))

    def acknowledged(self) -> int:
        return self.cursor

    def prepare(self, first: int, last: int) -> None:
        if self.cursor >= last:
            self.renewed.append((first, last))
            self.cursor = first - 1

    def probe_target(self, ident: int) -> int:
        return max(ident, self.probe + 1)

    def probed(self) -> int:
        return self.probe

    def report_skip(self, item: Signal) -> None:
        self.skipped.append(item.id)

    def announce(self, kind: str, _key: str, _text: str) -> None:
        self.notices.append(kind)


class Bench:
    """Ответы сервера по списку; когда он исчерпан, сервер отзывает доступ."""

    def __init__(self, path: Path, replies: list[dict[str, Any] | None], codes: list[Any] | None = None,
                 step_s: float = 80.0, limits: memory.Limits = NO_GAP, now: float = 1e9,
                 proof: str = "ack", bad: frozenset[int] = frozenset(), cli_works: bool = True) -> None:
        self.replies, self.codes, self.step_s = list(replies), list(codes or []), step_s
        self.now, self.proof, self.bad, self.cli_works = now, proof, bad, cli_works
        self.probes = 0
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
        return (3, None) if reply is None else (EXIT_OK, reply)

    def turn(self, wake: turn.Wake) -> turn.Outcome:
        self.starts.append(self.now)
        if wake.probe:
            self.probes += 1
            if self.cli_works:
                self.room.probe = wake.probe
            return turn.Outcome(0)
        self.wakes.append(wake)
        step = self.codes.pop(0) if self.codes else 0
        if isinstance(step, turn.Outcome):
            return step
        code = step
        if code == 0 and self.proof == "ack" and wake.signals and not self.bad & {s.id for s in wake.signals}:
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
        return loop.Supervisor(wait=self.wait, turn=self.turn, report=self.report, room=self.room,  # type: ignore[arg-type]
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
    idents = range(1, loop.BATCH + 3)
    bench = Bench(tmp_path, [{"messages": [_message(ident) for ident in idents]}])
    bench.run()
    assert [len(wake.signals) for wake in bench.wakes] == [loop.BATCH, 2]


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
    assert bench.sleeps == list(loop.TURN_BACKOFF_S[:2])


def _hourly(path: Path, replies: Any, hours: int, **options: Any) -> list[Bench]:
    """Часовые запуски задачи Windows. replies(позиция) возвращает непрочитанное с сервера."""
    benches, now, cursor, probe = [], 1e9, 0, 0
    for _ in range(hours):
        bench = Bench(path, [], now=now, **options)
        if bench.state.parked():
            now += 3600
            continue
        bench.state.unpark()
        bench.replies = replies(bench.state.after or 0)
        bench.room.cursor, bench.room.probe = cursor, probe
        bench.code = bench.run()
        benches.append(bench)
        now, cursor, probe = bench.now + 3600, bench.room.cursor, bench.room.probe
    return benches


def _skipped(benches: list[Bench]) -> list[int]:
    return [ident for bench in benches for ident in bench.room.skipped]


def _unread(*idents: int) -> Any:
    return lambda after: [{"messages": [_message(i) for i in idents if i > after]}]


@pytest.mark.parametrize("proof", ["none", "card"])
def test_only_the_failing_message_is_skipped_and_its_sender_is_told(tmp_path, proof) -> None:
    """Код 0 без отметки — сбой, даже если карточку за это время кто-то изменил."""
    benches = _hourly(tmp_path, _unread(3), 60, proof=proof)
    assert [bench.code for bench in benches[:3]] == [sup.EXIT_TURNS, sup.EXIT_TURNS, sup.EXIT_AUTH]
    assert sum(len(bench.wakes) for bench in benches) == memory.MAX_FAILURES + memory.MAX_PARKS - 1
    assert [bench.room.skipped for bench in benches[:3]] == [[], [], [3]]
    assert benches[2].probes == 1 and benches[2].state.after == 3


def test_neighbours_of_a_bad_message_are_delivered(tmp_path) -> None:
    benches = _hourly(tmp_path, _unread(1, 2, 3, 4), 80, bad=frozenset({2}))
    assert _skipped(benches) == [2]
    tried = [wake.signals for bench in benches for wake in bench.wakes]
    assert tried[0] == _wake(1, 2, 3, 4).signals and _wake(1).signals in tried
    assert _wake(3).signals in tried and _wake(4).signals in tried
    assert benches[-1].state.after == 4


def test_broken_cli_never_loses_a_message(tmp_path) -> None:
    """Из CLI вышли: сообщения приходят десять суток, ни одно не пропущено, после входа обработаны все."""
    benches = _hourly(tmp_path, _unread(3, 4, 5), 240, proof="none", cli_works=False)
    assert all(bench.code == sup.EXIT_TURNS and not bench.room.skipped for bench in benches)
    assert benches[-1].state.after is None and benches[-1].room.notices == ["cli"]
    fixed = _hourly(tmp_path, _unread(3, 4, 5), 40)
    assert not _skipped(fixed) and fixed[-1].state.after == 5


def test_a_new_message_does_not_inherit_the_stops_of_an_old_one(tmp_path) -> None:
    state = memory.ListenerState(tmp_path / "state.json", NO_GAP, lambda: 1e9)
    for _ in range(memory.MAX_PARKS):
        state.park(3)
    assert state.parks == memory.MAX_PARKS
    state.park(4)
    assert state.parks == 1


def test_a_refused_report_keeps_the_message(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(3)]}], proof="none")
    bench.state.parks, bench.state.parked_on = memory.MAX_PARKS - 1, 3
    bench.state.failures = memory.MAX_FAILURES - 1

    def refuse(_item: Signal) -> None:
        raise RegistrationError("Room is unavailable")

    bench.room.report_skip = refuse  # type: ignore[method-assign]
    with pytest.raises(RegistrationError):
        bench.run()
    saved = memory.ListenerState(tmp_path / "state.json", NO_GAP, lambda: bench.now)
    assert saved.after is None and saved.parked()


def test_a_cursor_that_is_already_ahead_proves_nothing(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(3)]}], proof="none")
    bench.room.cursor = 90
    assert bench.run() == sup.EXIT_TURNS and bench.room.renewed == [(3, 3)]


def test_acknowledged_turn_is_handled_whatever_the_exit_code(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(3)]}])

    def late_error(wake: turn.Wake) -> turn.Outcome:
        bench.wakes.append(wake)
        bench.room.cursor = 3
        return turn.Outcome(turn.EXIT_TIMEOUT)

    bench.turn = late_error  # type: ignore[method-assign]
    assert bench.run() == sup.EXIT_AUTH and len(bench.wakes) == 1 and bench.state.after == 3


def test_hint_turn_does_not_reset_the_failures(tmp_path) -> None:
    bench = Bench(tmp_path, [HINT], proof="card")
    bench.state.failures, bench.state.parks = 3, 2
    bench.run()
    assert len(bench.wakes) == 1 and (bench.state.failures, bench.state.parks) == (3, 2)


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
    assert (state.failures, len(state.turns), state.after, state.pending) == (1, 1, None, 3)


def test_broken_state_file_does_not_free_the_hourly_limit(tmp_path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{", encoding="utf-8")
    assert memory.ListenerState(path, memory.Limits(), lambda: 1e9).wait_s() == memory.HOUR_S


def test_second_copy_replaces_a_corrupt_state_file(tmp_path) -> None:
    path = tmp_path / "state.json"
    state = memory.ListenerState(path, NO_GAP, lambda: 1e9)
    state.begin()
    state.move(7)
    for text in ("{", "[]", '{"after": "x"}'):
        path.write_text(text, encoding="utf-8")
        restored = memory.ListenerState(path, NO_GAP, lambda: 1e9)
        assert (restored.after, restored.failures, restored.turns) == (7, 1, [1e9])


def test_clock_set_back_keeps_every_limit(tmp_path) -> None:
    now = [1e9]
    path, limits = tmp_path / "state.json", memory.Limits(hour=2, day=5, gap_s=0.0)
    state = memory.ListenerState(path, limits, lambda: now[0])
    state.begin()
    state.begin()
    state.park(None)
    state.hint_done(False)
    for back in (600.0, 30 * memory.DAY_S):
        now[0] -= back
        for same in (state, memory.ListenerState(path, limits, lambda: now[0])):
            assert same.wait_s() == memory.HOUR_S and same.parked() and not same.hint_ready()
        state.save()
    now[0] += memory.HOUR_S
    assert state.wait_s() == 0.0


class Journal:
    """Сервер для settle_position: курсоры и хвост комнаты."""

    def __init__(self, cursors: dict[str, int], tail: int = 90) -> None:
        self.cursors, self.tail = cursors, tail

    def __call__(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "room_history":
            return {"messages": [{"id": self.tail}]}
        if name == "room_ack":
            self.cursors[args["consumer"]] = args["up_to_id"]
            return {"ok": True}
        assert name == "room_inbox"
        return {"messages": [], "cursor": self.cursors.get(args["consumer"], 0)}


def _settled(tmp_path: Path, server: Journal, **saved: Any) -> memory.ListenerState:
    state = memory.ListenerState(tmp_path / "state.json", NO_GAP, lambda: 1e9)
    for name, value in saved.items():
        setattr(state, name, value)
    sup.settle_position(RoomView(server, HANDLE, "Acer_Listener"), state)
    return state


def test_lost_position_is_taken_from_the_server_and_not_from_the_tail(tmp_path) -> None:
    base = RoomView(Journal({}), HANDLE, "Acer_Listener").consumer
    state = _settled(tmp_path, Journal({base: 90, f"{base}-1": 41}))
    assert state.after == 41 and state.wait_s() > 0  # и счёт ходов считается выбранным


def test_first_start_records_its_position_on_the_server(tmp_path) -> None:
    server = Journal({})
    assert _settled(tmp_path, server).after == 90 and list(server.cursors.values()) == [90]
    older = Journal({})
    assert _settled(tmp_path, older, after=17).after == 17 and list(older.cursors.values()) == [17]


@pytest.mark.parametrize(("cursor", "after", "failures"), [(20, 20, 0), (18, 17, 2)])
def test_crash_after_the_acknowledgement_does_not_repeat_the_turn(tmp_path, cursor, after, failures) -> None:
    base = RoomView(Journal({}), HANDLE, "Acer_Listener").consumer
    state = _settled(tmp_path, Journal({base: cursor}), after=17, pending=20, failures=2)
    assert (state.after, state.failures) == (after, failures)


@pytest.fixture
def stopped(tmp_path, monkeypatch) -> tuple[memory.ListenerState, list[str], list[dict[str, Any]]]:
    """Слушатель остановлен кодом 4. Читать Room можно только без ожидания и регистрации."""
    monkeypatch.setattr(sup.Path, "home", lambda: tmp_path)
    with StateFile(session_file(URL, "Acer_Listener", ".json")) as held:
        held.save(HANDLE)
    state = memory.ListenerState(tmp_path / "state.json", NO_GAP, lambda: 1e9)
    state.seen, state.failures = 10, memory.MAX_FAILURES
    state.park(None)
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
    assert 'room_ack(up_to_id=42, consumer="listener-x")' in text
    assert "Не отвечай на ответы" in text and "after_id" not in text
    assert 'kind="none"' in text and "Не вызывай room_inbox_wait" in text
    hint = turn.build_prompt(HANDLE, "Acer_Listener", "listener-x", turn.Wake())
    assert "room_message_get" not in hint and "room_ack" not in hint
    assert "room_task_handoff_accept" not in text + hint


def test_prompt_for_a_handoff_names_the_offer() -> None:
    text = turn.build_prompt(HANDLE, "Acer_Listener", "listener-x",
                             turn.Wake((Signal(41, "card-1", "handoff-0a"),)))
    assert "id=41, task_id=card-1, offer_id=handoff-0a." in text
    assert "room_task_handoff_accept(task_id, offer_id, instance, session)" in text


def test_check_turn_asks_for_one_call_and_shows_no_handle() -> None:
    text = turn.build_prompt(HANDLE, "Acer_Listener", "listener-x-probe", turn.Wake(probe=41))
    assert 'room_ack(up_to_id=41, consumer="listener-x-probe")' in text
    assert HANDLE not in text and "room_task_next" not in text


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


LIMITED = turn.Outcome(1, SubscriptionLimit(None))


def test_repeated_limit_stops_with_its_own_code_and_keeps_the_message(tmp_path) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(3)]}], codes=[LIMITED] * 99)
    assert bench.run() == sup.EXIT_LIMIT and len(bench.wakes) == memory.MAX_LIMITS
    assert all(later - earlier == memory.LIMIT_PAUSE_S
               for earlier, later in zip(bench.starts, bench.starts[1:], strict=False))
    assert bench.room.notices == ["limit"] and bench.state.after is None and bench.state.parked()
    # После остановки разрешена одна попытка, затем слушатель снова стоит.
    again = Bench(tmp_path, [{"messages": [_message(3)]}], codes=[LIMITED] * 99,
                  now=bench.now + memory.PARK_S)
    again.state.unpark()
    assert again.run() == sup.EXIT_LIMIT and len(again.wakes) == 1


def test_successful_turn_restarts_the_count_of_limit_pauses(tmp_path) -> None:
    few = [LIMITED] * (memory.MAX_LIMITS - 1)
    bench = Bench(tmp_path, [{"messages": [_message(3)]}, {"messages": [_message(4)]}],
                  codes=[*few, 0, *few, 0])
    assert bench.run() == sup.EXIT_AUTH and bench.state.after == 4


@pytest.mark.parametrize(("code", "paused"), [(0, False), (1, True)])
def test_acknowledgement_is_checked_before_the_limit_text(tmp_path, code, paused) -> None:
    bench = Bench(tmp_path, [{"messages": [_message(3)]}])

    def answer(wake: turn.Wake) -> turn.Outcome:
        bench.wakes.append(wake)
        bench.room.cursor = 3
        return turn.Outcome(code, SubscriptionLimit(None))

    bench.turn = answer  # type: ignore[method-assign]
    bench.run()
    assert len(bench.wakes) == 1 and bench.state.after == 3 and bool(bench.withdrawals) is paused


def test_hourly_starts_after_a_clock_set_back_do_not_renew_the_pause(tmp_path) -> None:
    path, now = tmp_path / "state.json", 1e9
    memory.ListenerState(path, NO_GAP, lambda: now).park(3)
    now -= 10 * memory.DAY_S
    assert memory.ListenerState(path, NO_GAP, lambda: now).parked()
    now += memory.PARK_S - 1
    assert memory.ListenerState(path, NO_GAP, lambda: now).parked()
    now += 1
    assert not memory.ListenerState(path, NO_GAP, lambda: now).parked()


def test_limit_pause_survives_a_restart_and_a_wrong_clock(tmp_path) -> None:
    path = tmp_path / "state.json"
    memory.ListenerState(path, NO_GAP, lambda: 1e9).limit(1e9 + 86_400)
    restarted = memory.ListenerState(path, NO_GAP, lambda: 1e9 + 3600)
    assert restarted.limited() and restarted.wait_s() == 86_400 + memory.LIMIT_MARGIN_S - 3600
    moved_back = memory.ListenerState(path, NO_GAP, lambda: 1e9 - 30 * 86_400)
    assert moved_back.limited() and moved_back.wait_s() == 86_400 + memory.LIMIT_MARGIN_S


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
        if name in ("room_inbox", "room_ack"):
            return {"messages": [], "cursor": 0}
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
    sent = [call for call in sent if call["name"] == "room_inbox_wait"]
    assert len(sent) == pool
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
        if name in ("room_history", "room_inbox"):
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


def test_two_labels_in_one_folder_are_refused(settings, tmp_path, monkeypatch, caplog) -> None:
    settings.write_text(settings.read_text(encoding="utf-8") + "ROOM_LISTENER=on\n", encoding="utf-8")
    monkeypatch.setattr(sup, "supervise", lambda *_args: pytest.fail("must not start"))
    same = tmp_path / "sub" / ".."
    (tmp_path / "sub").mkdir()
    with sup.only_listener_in(same):
        assert sup.main(["--env-file", str(settings)]) == sup.EXIT_BUSY
        with sup.only_listener_in(tmp_path / "sub"):  # другая папка свободна
            pass
    assert "ROOM_LISTENER_WORKSPACE" in caplog.text


def test_resume_ends_a_pause_and_keeps_the_messages(settings, capsys) -> None:
    path = session_file(URL, "Acer_Listener", ".listener.json")
    state = memory.ListenerState(path, NO_GAP)
    state.move(7)
    state.seen, state.pending = 9, 9
    state.begin(9)
    for _ in range(memory.MAX_LIMITS):
        state.limit(None)
    with StateFile(session_file(URL, "Acer_Listener", ".supervisor.json")):
        assert sup.main(["--env-file", str(settings), "--resume"]) == sup.EXIT_BUSY
    assert memory.ListenerState(path, NO_GAP).parked()
    assert sup.main(["--env-file", str(settings), "--resume"]) == 0
    resumed = memory.ListenerState(path, NO_GAP)
    assert not resumed.parked() and not resumed.limited() and resumed.limits == 0
    assert (resumed.after, resumed.seen, len(resumed.turns)) == (7, 9, 1)
    assert "secret-token" not in capsys.readouterr().out


def test_stop_after_repeated_limits_keeps_its_code_on_the_next_start(wired, tmp_path) -> None:
    state = memory.ListenerState(session_file(URL, "Acer_Listener", ".listener.json"), NO_GAP)
    state.move(7)
    for _ in range(memory.MAX_LIMITS):
        state.limit(None)
    assert sup.supervise(URL, "t", "claude", tmp_path, 60) == sup.EXIT_LIMIT and not wired


def test_changed_label_is_announced(wired, tmp_path, monkeypatch, caplog, capsys) -> None:
    notices: list[tuple[str, str]] = []
    monkeypatch.setattr(sup, "bound_session", lambda *_args: "Acer_Listener-0a1b2c")
    monkeypatch.setattr(RoomView, "announce", lambda _self, kind, _key, text: notices.append((kind, text)))
    sup.supervise(URL, "t", "claude", tmp_path, 60)
    assert [kind for kind, _text in notices] == ["label"] and "Acer_Listener" in notices[0][1]
    assert "Acer_Listener-0a1b2c" in caplog.text and "reassign" in capsys.readouterr().err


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
