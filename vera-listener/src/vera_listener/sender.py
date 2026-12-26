"""Отправка готовых сессий в gateway. Нет сети — очередь просто ждёт.

Правило отказа — `gateway_http.is_poison`, одно на сессии и поручения: в
failed/ уезжает только негодное тело.

Любой ответ шлюза, кроме негодного тела, ставит паузу ТОЛЬКО этой сессии:
остальные идут мимо, к ней отправщик вернётся после её паузы. Сбой сети (ответа
нет вовсе, таймаут, `http.client.BadStatusLine`) — тоже пауза этой сессии, но
проход на нём кончается: следующим досталось бы то же самое. Сессии берутся по
сроку повтора, новые первыми, а срок считается от момента сбоя: одна тяжёлая
сессия с таймаутом не держит остальные. 2xx с `accepted` без
`event_id`/`deduped` — тоже повтор (сессия ещё обрабатывается). Повреждённый
файл уезжает в failed/ с причиной; файл, который не прочитать (занят), ждёт
своей паузы — ни то, ни другое проход не останавливает.

Паузы — `disk_queue.RetrySchedule` с `send_interval_s` → `send_backoff_max_s`.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from vera_listener.config import Config
from vera_listener.disk_queue import BrokenQueueFile, RetrySchedule
from vera_listener.gateway_http import (
    http_code,
    is_poison,
    post_json_body,
    reply_kind,
    still_pending,
)
from vera_listener.outbox import Outbox
from vera_listener.session_file import load_payload

log = logging.getLogger("listener.sender")


class Sender:
    def __init__(self, config: Config, outbox: Outbox):
        self.config = config
        self.outbox = outbox
        self.backoff_s = 0.0
        #: Паузы файлов, которые не ушли; ключ — имя файла.
        self.retry = RetrySchedule(config.send_interval_s, config.send_backoff_max_s)
        #: Сколько сессий шлюз отверг как негодное тело с запуска и последний код.
        self.rejected = 0
        self.rejected_kind = ""

    @property
    def endpoint(self) -> str:
        return f"{self.config.gateway_url}/v1/voice/session"

    def post(self, payload: dict) -> tuple[bool, bool, str]:
        """→ (успех, годное ли тело, пояснение).

        «Принято, свёртка идёт» — не успех: файл остаётся в очереди и уходит
        повторно с обычной паузой, пока шлюз не ответит event_id или deduped.
        Иначе падение фоновой свёртки на сервере теряло бы сессию.
        """
        ok, retryable, info, body = post_json_body(
            self.endpoint, self.config.gateway_auth, payload)
        if ok and still_pending(body):
            return (False, True, f"{info} accepted — шлюз ещё обрабатывает")
        return (ok, retryable, info)

    def flush(self) -> tuple[int, int]:
        """Отправить всё готовое. → (отправлено, осталось).

        Порядок — по сроку повтора: сначала новые (ещё не пробованные), потом
        те, чья пауза истекла раньше. Срок считается от момента сбоя, а не от
        начала прохода: минутный таймаут иначе съедал бы паузу, и сбойная
        сессия к следующему проходу снова оказывалась бы первой.
        """
        sent = 0
        offline = False
        order = sorted(self.outbox.ready(),
                       key=lambda p: (self.retry.due(p.name), p.name))
        for path in order:
            if self.retry.waiting(path.name, time.monotonic()):
                continue
            try:
                outcome = self._send_one(path)
            except Exception as e:                          # noqa: BLE001
                # Файл, который не удалось ни прочитать, ни отложить (занят,
                # нет прав), ждёт своей паузы; остальные идут дальше.
                self._pause(path, type(e).__name__)
                continue
            if outcome == "sent":
                sent += 1
            elif outcome == "offline":
                # Ответа нет вовсе — сеть. Остальным сейчас достанется то же.
                offline = True
                break

        now = time.monotonic()
        ready = self.outbox.ready()
        left = len(ready)
        self.retry.keep_only({path.name for path in ready})
        if sent:
            log.info("отправлено сессий: %d, в очереди: %d", sent, left)
        if offline:
            self.backoff_s = self.retry.next_pause(self.backoff_s)
        elif any(path.name not in self.retry for path in ready):
            self.backoff_s = 0.0
        else:
            # Все оставшиеся ждут своих пауз: проснуться к ближайшей.
            self.backoff_s = max(0.0, self.retry.soonest(default=now) - now)
        return sent, left

    def _send_one(self, path: Path) -> str:
        """Одна сессия. → "sent", "parked", "paused" или "offline".

        Файл удаляется только после ответа шлюза «принято»: обрыв между
        ответом и удалением оставляет файл, и он уходит повторно.
        """
        # Пауза забывается после того, как файл ушёл с места: не удалось
        # удалить или отложить — следующая пауза длиннее прежней, как до этапа 8.
        try:
            payload = load_payload(path)
        except BrokenQueueFile as e:
            self.outbox.park(path, f"файл повреждён ({e})")
            self.retry.forget(path.name)
            return "parked"
        if payload is None:
            self.outbox.park(path, "файл пуст")
            self.retry.forget(path.name)
            return "parked"
        ok, _retryable, info = self.post(payload)
        if ok:
            self.outbox.drop(path)
            self.retry.forget(path.name)
            return "sent"
        if is_poison(info):
            self.outbox.park(path, info, code=http_code(info))
            self.retry.forget(path.name)
            self.rejected += 1
            self.rejected_kind = reply_kind(info)
            return "parked"
        self._pause(path, reply_kind(info))
        log.debug("сессия %s: ответ шлюза %s", path.name, info)
        return "offline" if http_code(info) is None else "paused"

    def _pause(self, path: Path, kind: str) -> None:
        """Пауза только этой сессии — от момента сбоя, а не от начала прохода."""
        delay = self.retry.pause(path.name, time.monotonic())
        log.warning("сессия %s не ушла (%s) — повторю через %.0fс",
                    path.name, kind, delay)
