"""Голосовые поручения Вере прямо во время разговора.

Одна `CommandWatch` на сессию. Каждую реплику микрофона проверяем сразу после
распознавания, звонка не ждём: владелец говорит «Вера, мне нужна помощь,
<поручение>», и поручение уходит на сервер, как только ясно, что это его голос
(`command_guard`).

Дорожка `system` командой не бывает никогда: там собеседники, и любой из них
на созвоне сказал бы фразу за владельца. Реплики оттуда идут только в проверку
эха.
"""
from __future__ import annotations

import hashlib
import logging
import threading
from collections.abc import Callable
from datetime import datetime
from difflib import SequenceMatcher
from typing import Any

from vera_listener import codeword
from vera_listener.command_guard import BLIND, ECHO, OWN, SystemTrack
from vera_listener.command_intake import (
    CONTINUE_GAP_S,
    Pending,
    doubts_for,
    payload,
)

log = logging.getLogger("listener.commands")

MIC = "mic"

#: Сколько ждать поручения, если фраза попала на конец куска. Больше — и в
#: поручение уедет посторонняя следующая фраза разговора.
FOLLOWUP_S = 15.0

#: Повтор того же поручения в этом окне — дубль (перераспознавание, «Вера,
#: мне нужна помощь» сказано дважды подряд), а не новая просьба.
DUP_WINDOW_S = 120.0
DUP_RATIO = 0.85

#: Всё, что слышит листенер на микрофоне, — владелец, а кодовую фразу знает
#: только он (решение владельца 2026-10-27). Поэтому BLIND (системную дорожку
#: не проверить) на дорожке mic принимается как OWN; ECHO по-прежнему отбрасывается.
CODEWORD_IS_OWNER = True


class CommandWatch:
    def __init__(self, session_id: str, started_wall: datetime,
                 deliver: Callable[[dict[str, Any]], None], *,
                 phrase: str = codeword.DEFAULT_PHRASE,
                 app: str | None = None, window_title: str | None = None,
                 clock: Callable[[], float] | None = None):
        self.session_id = session_id
        self.started_wall = started_wall
        self.deliver = deliver
        self.phrase = phrase
        self.app = app
        self.window_title = window_title
        self.system = SystemTrack()
        #: Часы сессии в тех же секундах, что и `at` реплик. Без внешних —
        #: часы захвата: в тестах кадры идут быстрее настоящего времени.
        self.clock = clock or (lambda: self.system.heard_until)
        self._pending: list[Pending] = []
        self._sent: list[tuple[float, str]] = []
        self._seen: set[tuple[float, str]] = set()
        self._last_mic: tuple[float, str] | None = None
        # Unmatched neighbouring mic segments only; TinyASR often splits a wake phrase.
        self._mic_tail: list[tuple[float, float, str]] = []
        self.codeword_hits = 0
        self.commands_queued = 0
        #: Поток распознавания и `suspend` из потока остановки: без замка одно
        #: поручение могло бы уйти и проверенным, и неподтверждённым.
        self._lock = threading.RLock()
        self._suspended = False
        #: Поручений, которые `suspend` не смог записать на диск.
        self.unsaved = 0

    def hear(self, track: str, at: float, duration: float, speech: bool) -> None:
        # Микрофон двигает только часы: речь в нём эхом не бывает источником.
        self.system.hear(at, duration, speech, system=track != MIC)

    def on_segment(self, track: str, at: float, end: float, text: str) -> None:
        with self._lock:
            if not self._suspended:
                self._on_segment(track, at, end, text)

    def _on_segment(self, track: str, at: float, end: float, text: str) -> None:
        if track != MIC or not text.strip():
            return
        key = (round(at, 1), text.strip())
        if key in self._seen:
            return
        self._seen.add(key)
        previous, self._last_mic = self._last_mic, (end, text)
        if self._continue(at, end, text) or self._attach_followup(at, end, text):
            self._mic_tail.clear()
            self.tick()
            return
        parts = [(at, end, text)]
        hit = codeword.find(text, self.phrase)
        if hit is None:
            split = self._split_codeword(at, end, text)
            if split is None:
                return
            hit, prefix, parts, fragment = split
            at = parts[0][0]
        else:
            prefix = text[:hit.start]
            fragment = [(at, end, text[hit.start:])]
        self._mic_tail.clear()
        self.codeword_hits += 1
        quoted = hit.quoted or (not codeword.words(prefix) and previous is not None
                                and at - previous[0] <= CONTINUE_GAP_S
                                and codeword.quote_intro(previous[1].rstrip(" :")))
        if quoted:
            # Не отбрасываем молча: «я говорю, Вера…» бывает и своей просьбой.
            # Сервер откроет задачу с пометкой «источник не подтверждён».
            log.info("кодовая фраза на %.1fс похожа на пересказ — уйдёт как "
                     "неподтверждённое", at)
        pending = Pending(at=at, parts=parts, fragment=fragment,
                          instruction=hit.instruction, score=hit.score,
                          split_phrase=len(parts) > 1,
                          doubts=doubts_for(prefix, hit.instruction, quoted=quoted))
        if not hit.instruction:
            pending.followup_until = end + FOLLOWUP_S
        pending.detected_at = self.clock()
        self._pending.append(pending)
        log.info("кодовая фраза на %.1fс сессии %s%s", at, self.session_id,
                 "" if hit.instruction else " — поручение жду следующей репликой")
        self.tick()

    def _split_codeword(self, at: float, end: float, text: str):
        """Try a bounded suffix of uninterrupted mic segments, never system audio.

        Each earlier segment was already checked and did not start a command.
        Keep the actual fragment timestamps so the clip starts at the wake phrase.
        """
        tail = self._mic_tail
        if tail and (at - tail[-1][1] > CONTINUE_GAP_S or at < tail[-1][0]):
            tail.clear()
        tail[:] = [(a, e, t) for a, e, t in tail if at - e <= 4.0]
        # Enough segments for a configured phrase, with a hard memory/time bound.
        limit = min(12, max(2, len(codeword.words(self.phrase)) + 2))
        tail.append((at, end, text))
        del tail[:-limit]
        if len(tail) < 2:
            return None
        joined = " ".join(t for _, _, t in tail)
        hit = codeword.find(joined, self.phrase)
        # A complete phrase in the current segment was handled by the caller.
        if hit is None or hit.start >= len(joined) - len(text):
            return None
        offset = hit.start
        for i, (a, e, t) in enumerate(tail):
            if offset < len(t):
                parts = tail[i:]
                fragment = [(a, e, t[offset:]), *parts[1:]]
                return hit, joined[:hit.start], parts, fragment
            offset -= len(t) + 1
        return None

    def _continue(self, at: float, end: float, text: str) -> bool:
        """Продолжение поручения дописывается; любая другая реплика его закрывает."""
        for pending in self._pending:
            if not pending.instruction or pending.closed is not None:
                continue
            if pending.continues(at, text):
                pending.extend(at, end, text)
                return True
            pending.closed = True
        return False

    def chunk_done(self, track: str, end: float) -> None:
        """Кусок микрофона распознан целиком: он режется на паузе, значит за
        последней репликой куска — пауза, и поручение в нём закрыто."""
        if track != MIC:
            return
        with self._lock:
            if self._suspended:
                return
            for pending in self._pending:
                if pending.instruction and pending.closed is None:
                    pending.closed = True
            self.tick()

    def _attach_followup(self, at: float, end: float, text: str) -> bool:
        for pending in self._pending:
            if pending.instruction or pending.followup_until is None:
                continue
            if at > pending.followup_until:
                # Срок судим по времени следующей РЕПЛИКИ, а не по часам захвата:
                # следующий кусок микрофона распознаётся через минуту и позже,
                # и по часам поручение истекало бы, ещё не дойдя до распознавания.
                pending.followup_until = None
                pending.reprompt = True
                log.info("кодовая фраза на %.1fс без поручения — переспрошу",
                         pending.at)
                continue
            # Следующая реплика сама может начинаться с фразы — тогда поручение
            # то, что после неё, а не обращение целиком.
            hit = codeword.find(text, self.phrase)
            pending.parts.append((at, end, text))
            pending.fragment.append((at, end, text[hit.start:] if hit else text))
            if hit is not None and not hit.instruction:
                pending.followup_until = end + FOLLOWUP_S
                return True
            pending.instruction = hit.instruction if hit else text.strip()
            pending.followup_until = None
            return True
        return False

    def tick(self, *, final: bool = False) -> None:
        with self._lock:
            if not self._suspended:
                self._tick(final=final)

    def _tick(self, *, final: bool) -> None:
        still: list[Pending] = []
        for pending in self._pending:
            if not pending.instruction and not pending.reprompt:
                if pending.followup_until is None:
                    # На закрытии фраза так и осталась без поручения.
                    pending.reprompt = True
                elif not final:
                    still.append(pending)
                    continue
                else:
                    pending.reprompt = True
            if pending.instruction and pending.closed is None and not final:
                still.append(pending)
                continue
            verdicts = self._verdicts(pending, final=final)
            if ECHO in verdicts:
                log.warning("кодовая фраза на %.1fс похожа на голос собеседника "
                            "из динамиков — не исполняю", pending.at)
                continue
            if verdicts <= {OWN, BLIND} and BLIND in verdicts:
                if CODEWORD_IS_OWNER:
                    log.info("кодовая фраза на %.1fс: системную дорожку не проверить, "
                             "но источник — владелец (кодовая фраза) — принимаю",
                             pending.at)
                else:
                    # Слепота — не улика против владельца: отбросить — потерять
                    # просьбу молча; с сомнением `blind` сервер откроет задачу с
                    # пометкой «источник не подтверждён» и ничего не исполнит.
                    log.info("кодовая фраза на %.1fс: звук с динамиков не проверить "
                             "— уйдёт как неподтверждённое", pending.at)
                    if "blind" not in pending.doubts:
                        pending.doubts.append("blind")
                if not self._try_accept(pending):
                    still.append(pending)
            elif verdicts == {OWN}:
                if not self._try_accept(pending):
                    still.append(pending)
            else:
                still.append(pending)
        self._pending = still

    def _verdicts(self, pending: Pending, *, final: bool) -> set[str]:
        verdicts = {self.system.verdict(a, e, t, final=final)
                    for a, e, t in pending.parts}
        if pending.split_phrase and len(pending.parts) > 1:
            # TinyASR may split mic words while the system transcript is a whole
            # sentence. Check the whole phrase too, not just isolated short words.
            verdicts.add(self.system.verdict(
                pending.parts[0][0], pending.parts[-1][1],
                " ".join(t for _, _, t in pending.parts), final=final))
        return verdicts

    def _try_accept(self, pending: Pending) -> bool:
        """`_accept`, не роняющий остальные поручения. → записано ли (или дубль).

        Не записалось (полный диск) — поручение остаётся ждать и пробуется
        снова на следующем такте: отметка «отправлено» ставится только после
        успешной записи, так что повтор дублем не считается.
        """
        try:
            self._accept(pending)
        except Exception as e:                              # noqa: BLE001
            log.error("поручение на %.1fс не записалось в очередь (%s) — "
                      "попробую снова", pending.at, type(e).__name__)
            return False
        return True

    def wants_system_text(self) -> bool:
        """Есть ли поручение, которому для решения нужен распознанный системный звук."""
        return any(p.instruction for p in self._pending)

    def close(self) -> None:
        self.tick(final=True)

    def suspend(self) -> int:
        """Слушатель останавливается, а решение по эху ещё не принято.

        Распознать нужный системный звук уже не успеть, а отбросить — потерять
        просьбу владельца. Поручение уходит в очередь на диске как
        неподтверждённое (`guard=blind`, сомнение `blind`): сервер заведёт
        задачу с пометкой «источник не подтверждён» и спросит владельца.
        Уже доказанное эхо отбрасывается, как и в `tick`; уже решённое «свой
        голос» уходит как обычно. После вызова слежение молчит: поток
        распознавания, ещё дорабатывающий кусок, второй копии не отправит.
        Не записалось одно (полный диск) — остальные всё равно пробуются, а
        исключение наружу не выходит: `stop()` обязан дойти до конца.
        Незаписанные остаются в `_pending` и считаются в `unsaved`.
        → сколько поручений сохранено.
        """
        with self._lock:
            if self._suspended:
                return 0
            self._suspended = True
            pending, self._pending = self._pending, []
            saved = 0
            for item in pending:
                if not item.instruction:
                    item.reprompt = True
                verdicts = self._verdicts(item, final=False)
                if ECHO in verdicts:
                    log.warning("кодовая фраза на %.1fс похожа на голос собеседника "
                                "из динамиков — не исполняю", item.at)
                    continue
                if verdicts != {OWN} and "blind" not in item.doubts:
                    item.doubts.append("blind")
                before = self.commands_queued
                if not self._try_accept(item):
                    self._pending.append(item)
                    self.unsaved += 1
                    continue
                saved += self.commands_queued - before
            if saved:
                log.info("остановка: поручений без решения по эху сохранено "
                         "неподтверждёнными: %d", saved)
            if self.unsaved:
                log.error("остановка: поручений не записано на диск: %d",
                          self.unsaved)
            return saved

    def _accept(self, pending: Pending) -> None:
        norm = " ".join(codeword.words(pending.instruction))
        for at, prev in self._sent if norm else ():
            if (abs(at - pending.at) <= DUP_WINDOW_S
                    and SequenceMatcher(None, norm, prev).ratio() >= DUP_RATIO):
                log.info("поручение на %.1fс — повтор предыдущего, второй раз "
                         "не отправляю", pending.at)
                return
        digest = hashlib.sha1(
            f"{self.session_id}|{round(pending.at, 1)}".encode()).hexdigest()[:16]
        silent = "blind" not in pending.doubts and all(
            self.system.speakers_silent(a, e) for a, e, _ in pending.parts)
        command = payload(pending, command_id=f"vc-{digest}",
                          session_id=self.session_id,
                          started=self.started_wall, app=self.app,
                          window_title=self.window_title, speakers_silent=silent,
                          guard=BLIND if "blind" in pending.doubts else OWN)
        log.info("поручение принято (%.1fс, %s, %d симв., уверенность %.2f) — "
                 "в очередь отправки", pending.at, command["kind"],
                 len(command["instruction"]), command["confidence"])
        log.debug("поручение: %s", command["instruction"])
        now, phrase_end = self.clock(), pending.fragment[-1][1]
        log.info("задержка %s: конец фразы→распознано %d мс, →в очередь %d мс",
                 command["command_id"], (pending.detected_at - phrase_end) * 1000,
                 (now - phrase_end) * 1000)
        self.deliver(command)
        # Отметка — только после успешной записи: иначе поручение, которое не
        # легло на диск, при повторе отбрасывалось бы как собственный дубль.
        self._sent.append((pending.at, norm))
        self.commands_queued += 1
