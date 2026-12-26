"""Поток отправки: подбор брошенных сессий и выгрузка очереди на шлюз.

Часть `Listener` (см. app.py). Отдельный поток — чтобы минутный таймаут сети
не вставал поперёк захвата звука. Сама отправка — `sender.py`.
"""
from __future__ import annotations

import logging

log = logging.getLogger("listener")


class Sending:
    """`_send`: цикл потока `sender`."""

    def _send(self) -> None:
        while not self._stop.is_set():
            try:
                # Подбор брошенных сессий — здесь, а не только при старте:
                # перезапуск посреди разговора оставлял файл моложе минуты, и
                # он лежал в open/ до следующего перезапуска (17.09, потеряна
                # была бы отправка 1281 реплики). Свои незакрытые файлы очередь
                # защищает сама — передавать ей сюда нечего.
                self.outbox.recover()
                sent, left = self.sender.flush()
                self.status.note_sent(sent, left)
                self._note_rejected_sessions()
            except Exception as e:
                log.exception("отправщик споткнулся: %s", e)
                self.status.note_error(f"{type(e).__name__}: {e}")
            self._stop.wait(max(self.config.send_interval_s, self.sender.backoff_s))
