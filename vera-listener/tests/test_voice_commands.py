"""Поручения по ходу разговора: чей голос, когда решать, сколько раз отправлять.

Главное свойство — чужой голос командой не становится: ни с дорожки
`system`, ни эхом из динамиков в микрофоне. Остальное — чтобы поручение
владельца не терялось и не приходило дважды.
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest

from vera_listener.command_guard import BLIND_GAP_S, VAD_SLACK_S
from vera_listener.commands import FOLLOWUP_S, CommandWatch

T0 = datetime(2026, 9, 30, 10, 0, tzinfo=UTC)
PHRASE = "Вера, мне нужна помощь, срочно напиши мне что-то в телеграм"


def _watch() -> tuple[CommandWatch, list[dict]]:
    sent: list[dict] = []
    return CommandWatch("s-1", T0, sent.append, app="zoom.exe",
                        window_title="Созвон"), sent


def _hear(watch: CommandWatch, until: float, *, system_speech=()) -> None:
    """Прогнать часы захвата до `until`; system_speech — отрезки речи в динамиках."""
    t = 0.0
    while t < until:
        speaking = any(a <= t < b for a, b in system_speech)
        watch.hear("mic", t, 0.5, False)
        watch.hear("system", t, 0.5, speaking)
        t += 0.5


class TestWhoseVoice:
    def test_owner_alone_is_accepted_right_away(self):
        watch, sent = _watch()
        _hear(watch, 20)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.chunk_done("mic", 11.0)
        assert len(sent) == 1
        assert sent[0]["instruction"] == "срочно напиши мне что-то в телеграм"
        assert sent[0]["spoken_at"] == "2026-09-30T10:00:05+00:00"
        assert sent[0]["command_id"].startswith("vc-")

    def test_system_track_never_gives_a_command(self):
        watch, sent = _watch()
        _hear(watch, 20)
        watch.on_segment("system", 5.0, 9.0, PHRASE)
        watch.close()
        assert sent == []

    def test_echo_of_the_other_side_is_rejected(self):
        """Собеседник сказал фразу, микрофон поймал её из динамиков."""
        watch, sent = _watch()
        _hear(watch, 60, system_speech=[(4.5, 9.5)])
        watch.system.transcribed(4.5, 9.5, [(4.6, PHRASE)])
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.close()
        assert sent == []

    def test_waits_for_system_transcript_instead_of_guessing(self):
        watch, sent = _watch()
        _hear(watch, 60, system_speech=[(4.5, 9.5)])
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.chunk_done("mic", 11.0)
        assert sent == [] and watch.wants_system_text()
        watch.system.transcribed(4.5, 9.5, [(4.6, "да, я тебя слышу, давай дальше")])
        watch.tick()
        assert len(sent) == 1

    def test_unverifiable_on_close_is_not_executed(self):
        """Динамики звучали, а распознанного системного звука нет вовсе —
        доказать, что это владелец, нечем."""
        watch, sent = _watch()
        _hear(watch, 60, system_speech=[(4.5, 9.5)])
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.close()
        assert sent == []

    def test_decision_waits_until_the_window_is_heard(self):
        watch, sent = _watch()
        _hear(watch, 9.5)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.chunk_done("mic", 11.0)
        assert sent == []
        _hear(watch, 20)
        watch.tick()
        assert len(sent) == 1

    def test_ordinary_speech_sends_nothing(self):
        watch, sent = _watch()
        _hear(watch, 20)
        watch.on_segment("mic", 1.0, 3.0, "мне нужна помощь с отчётом")
        watch.on_segment("mic", 4.0, 6.0, "вера сказала, что придёт")
        watch.close()
        assert sent == []


class TestDeadLoopback:
    """Системная дорожка не даёт кадров (устройство отвалилось) — это не тишина."""

    def _mic_only(self, watch: CommandWatch, until: float) -> None:
        t = 0.0
        while t < until:
            watch.hear("mic", t, 0.5, True)
            t += 0.5

    def test_no_system_frames_is_not_owner(self):
        watch, sent = _watch()
        self._mic_only(watch, 30)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.tick()
        assert sent == []

    def test_no_system_frames_goes_to_confirmation_on_close(self):
        watch, sent = _watch()
        self._mic_only(watch, 30)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.close()
        assert len(sent) == 1
        assert "blind" not in sent[0]["doubts"]

    def test_gap_in_system_frames_inside_window_needs_confirmation(self):
        watch, sent = _watch()
        t = 0.0
        while t < 30:
            watch.hear("mic", t, 0.5, False)
            if not 6.0 <= t < 8.0:
                watch.hear("system", t, 0.5, False)
            t += 0.5
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.close()
        assert len(sent) == 1
        assert "blind" not in sent[0]["doubts"]


class TestInstructionInNextLine:
    def test_instruction_comes_with_the_next_mic_line(self):
        watch, sent = _watch()
        _hear(watch, 40)
        watch.on_segment("mic", 5.0, 7.0, "Вера, мне нужна помощь.")
        assert sent == []
        watch.on_segment("system", 8.0, 9.0, "ага")
        watch.on_segment("mic", 9.0, 12.0, "Срочно напиши мне что-то в телеграм")
        watch.chunk_done("mic", 14.0)
        assert [c["instruction"] for c in sent] == ["Срочно напиши мне что-то в телеграм"]

    def test_too_late_next_line_is_not_an_instruction(self):
        watch, sent = _watch()
        _hear(watch, 7 + FOLLOWUP_S + 5)
        watch.on_segment("mic", 5.0, 7.0, "Вера, мне нужна помощь.")
        watch.tick()
        watch.on_segment("mic", 7 + FOLLOWUP_S + 1, 7 + FOLLOWUP_S + 3,
                         "пойду налью кофе")
        watch.close()
        # Не поручение, а «переспроси»: фраза была, а что сделать — нет.
        assert [c["kind"] for c in sent] == ["reprompt"]
        assert sent[0]["instruction"] == ""


class TestOneCommandOneMessage:
    def test_same_line_recognised_twice_is_sent_once(self):
        watch, sent = _watch()
        _hear(watch, 20)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.close()
        assert len(sent) == 1

    def test_repeated_request_shortly_after_is_a_duplicate(self):
        watch, sent = _watch()
        _hear(watch, 60)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.on_segment("mic", 20.0, 24.0, PHRASE.replace(",", ""))
        watch.close()
        assert len(sent) == 1

    def test_different_requests_are_both_sent(self):
        watch, sent = _watch()
        _hear(watch, 60)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.on_segment("mic", 20.0, 24.0,
                         "Вера, мне нужна помощь, найди письмо от Ли про аренду")
        watch.close()
        assert len(sent) == 2
        assert sent[0]["command_id"] != sent[1]["command_id"]


def _frames(watch: CommandWatch, until: float, *, gaps=(), system_from: float = 0.0,
            ) -> None:
    """Кадры по 32 мс на обеих дорожках; `gaps` — (начало, длина) пропуска system."""
    step, t = 0.032, 0.0
    while t < until:
        watch.hear("mic", t, step, False)
        skipped = t < system_from or any(a <= t < a + d for a, d in gaps)
        if not skipped:
            watch.hear("system", t, step, False)
        t += step


class TestCaptureJitter:
    """Дрожание захвата — не слепота; мёртвое устройство — слепота."""

    def test_short_pauses_in_system_frames_are_still_owner(self):
        for pause in (0.1, 0.3, 0.8):
            watch, sent = _watch()
            _frames(watch, 30, gaps=[(4.0, pause), (7.0, pause), (11.0, pause)])
            watch.on_segment("mic", 5.0, 9.0, PHRASE)
            watch.close()
            assert len(sent) == 1, pause

    def test_long_gap_in_system_frames_needs_confirmation(self):
        watch, sent = _watch()
        _frames(watch, 30, gaps=[(7.0, 1.5)])
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.close()
        assert len(sent) == 1
        assert "blind" not in sent[0]["doubts"]

    def test_command_in_first_seconds_of_session(self):
        """Loopback открылся за полсекунды до фразы — окна ±6 с никто не
        видел: слепота (dot #2719), поручение уходит неподтверждённым."""
        watch, sent = _watch()
        _frames(watch, 30, system_from=0.5)
        watch.on_segment("mic", 1.0, 4.0, PHRASE)
        watch.close()
        [command] = sent
        assert command["guard"] == "own" and "blind" not in command["doubts"]
        assert command["confidence"] >= 0.75

    @pytest.mark.parametrize("started_before", [0.0, 2.0, 4.9])
    def test_capture_started_less_than_slack_before_phrase_is_blind(
            self, started_before):
        watch, sent = _watch()
        _frames(watch, 40, system_from=10.0 - started_before)
        watch.on_segment("mic", 10.0, 13.0, PHRASE)
        watch.close()
        [command] = sent
        assert command["guard"] == "own"

    def test_full_window_coverage_is_own(self):
        watch, sent = _watch()
        _frames(watch, 40, system_from=10.0 - VAD_SLACK_S)
        watch.on_segment("mic", 10.0, 13.0, PHRASE)
        watch.chunk_done("mic", 15.0)
        [command] = sent
        assert command["guard"] == "own" and "blind" not in command["doubts"]

    @pytest.mark.parametrize("hole_at", [5.0, 11.0, 17.0])
    def test_hole_inside_window_is_blind(self, hole_at):
        watch, sent = _watch()
        _frames(watch, 40, gaps=[(hole_at, BLIND_GAP_S + 0.2)])
        watch.on_segment("mic", 10.0, 13.0, PHRASE)
        watch.close()
        [command] = sent
        assert command["guard"] == "own"

    def test_system_that_appears_after_the_phrase_needs_confirmation(self):
        """Loopback заработал только через 30 с — фразу на 2-й секунде никто
        не проверял. Раньше окно «от первого кадра» сжималось в пустоту, и
        пустое окно считалось покрытым: выходило «владелец»."""
        watch, sent = _watch()
        _frames(watch, 40, system_from=30.0)
        watch.on_segment("mic", 2.0, 5.0, PHRASE)
        watch.close()
        assert len(sent) == 1
        assert "blind" not in sent[0]["doubts"]

    def test_phrase_that_opened_the_session_goes_to_owner_confirmation(self):
        """Прод 11.10: фраза на 0.0 с открыла сессию, первый кадр loopback —
        на миллисекунды позже. Раньше это молча отбрасывалось как слепота."""
        watch, sent = _watch()
        _frames(watch, 30, system_from=0.01)
        watch.on_segment("mic", 0.0, 4.0, PHRASE)
        watch.chunk_done("mic", 6.0)
        assert len(sent) == 1
        assert sent[0]["instruction"] == "срочно напиши мне что-то в телеграм"
        assert "blind" not in sent[0]["doubts"]
        assert sent[0]["confidence"] >= 0.75

    def test_echo_is_dropped_even_when_blind_elsewhere(self):
        watch, sent = _watch()
        _hear(watch, 60, system_speech=[(4.5, 9.5)])
        watch.system.transcribed(4.5, 9.5, [(4.6, PHRASE)])
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.close()
        assert sent == []

    def test_owner_with_frames_has_no_blind_doubt(self):
        watch, sent = _watch()
        _frames(watch, 30)
        watch.on_segment("mic", 5.0, 9.0, PHRASE)
        watch.chunk_done("mic", 11.0)
        assert len(sent) == 1
        assert "blind" not in sent[0]["doubts"]

class TestSplitWakePhrase:
    @staticmethod
    def _custom():
        sent = []
        watch = CommandWatch("s-split", T0, sent.append, phrase="Вера, проснись")
        _hear(watch, 60)
        return watch, sent

    def test_real_tinyasr_segments_form_one_command(self):
        watch, sent = self._custom()
        for a, e, phrase in (
            (31.8, 32.12, "Вера,"),
            (32.12, 32.6, "проснись,"),
            (32.72, 33.96, "это проверка микрофона,"),
            (33.96, 34.8, "ответь просто слышно."),
        ):
            watch.on_segment("mic", a, e, phrase)
        watch.chunk_done("mic", 35.0)
        assert len(sent) == 1
        assert sent[0]["instruction"] == "это проверка микрофона, ответь просто слышно"
        assert sent[0]["start"] == 31.8
        assert sent[0]["end"] == 34.8
        assert sent[0]["fragment"][0]["text"] == "Вера,"
        assert sent[0]["spoken_at"] == "2026-09-30T10:00:31.800000+00:00"
        assert sent[0]["command_id"].startswith("vc-")

    def test_far_apart_or_system_segments_are_not_joined(self):
        watch, sent = self._custom()
        watch.on_segment("mic", 5, 5.2, "Вера")
        watch.on_segment("system", 5.3, 5.5, "проснись")
        watch.on_segment("mic", 9, 9.5, "проснись")
        watch.on_segment("mic", 9.6, 10, "напиши тест")
        watch.close()
        assert sent == []

    def test_split_across_chunks_and_duplicate_segment(self):
        watch, sent = self._custom()
        watch.on_segment("mic", 5, 5.3, "Вера,")
        watch.chunk_done("mic", 5.4)
        watch.on_segment("mic", 5.6, 6.0, "проснись")
        watch.on_segment("mic", 5.6, 6.0, "проснись")
        watch.on_segment("mic", 6.2, 7, "это тест")
        watch.chunk_done("mic", 7.5)
        assert len(sent) == 1
        assert sent[0]["instruction"] == "это тест"

    def test_split_echo_is_rejected(self):
        sent = []
        watch = CommandWatch("s-split", T0, sent.append, phrase="Вера, проснись")
        _hear(watch, 30, system_speech=[(4.5, 7.5)])
        watch.system.transcribed(4.5, 7.5, [(4.6, "Вера, проснись, это тест")])
        watch.on_segment("mic", 5, 5.3, "Вера,")
        watch.on_segment("mic", 5.3, 6, "проснись")
        watch.on_segment("mic", 6.1, 7, "это тест")
        watch.close()
        assert sent == []

    def test_split_quote_stays_unconfirmed(self):
        watch, sent = self._custom()
        watch.on_segment("mic", 4.5, 5, "Он сказал:")
        watch.on_segment("mic", 5, 5.3, "Вера,")
        watch.on_segment("mic", 5.3, 6, "проснись")
        watch.on_segment("mic", 6.1, 7, "это тест")
        watch.chunk_done("mic", 7.1)
        assert len(sent) == 1
        assert "quoted" in sent[0]["doubts"]

    def test_longer_configured_phrase(self):
        watch, sent = _watch()
        _hear(watch, 40)
        watch.on_segment("mic", 5, 5.3, "Вера,")
        watch.on_segment("mic", 5.3, 5.8, "мне нужна")
        watch.on_segment("mic", 5.8, 6.1, "помощь")
        watch.on_segment("mic", 6.2, 7, "это тест")
        watch.chunk_done("mic", 7.2)
        assert len(sent) == 1
        assert sent[0]["instruction"] == "это тест"
