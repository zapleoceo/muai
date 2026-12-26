"""Запуск и остановка слушателя: порядок потоков и выход без потерь.

Часть `Listener` (см. app.py): поля и очереди создаёт его `__init__`, здесь —
только кто и в каком порядке стартует и чего ждёт остановка.
"""
from __future__ import annotations

import logging
import threading
import time

log = logging.getLogger("listener")

#: Сколько `stop()` ждёт очередь распознавания. Выход из трея не должен
#: висеть минутами, а за несколько секунд успевает закрыться сессия и решиться
#: поручение. Не успело — поручение сохраняется неподтверждённым
#: (`CommandWatch.suspend`), сессию при следующем запуске подберёт `recover`.
STOP_DRAIN_S = 5.0
#: Сколько поток остановки ждёт, пока главный цикл отпустит нарезку.
PUMP_EXIT_S = 2.0
#: Метка конца очереди распознавания: её кладёт `stop()` после хвоста записи.
STOP_JOB: tuple = ("stop",)


class Lifecycle:
    """`run` и `stop` слушателя."""

    def run(self) -> None:
        from vera_listener.device import report

        # Ни подбор, ни возврат из failed не имеют права сорвать запуск:
        # ошибку файла они ловят сами, а это — последний рубеж.
        for step in (self.outbox.recover, self.requeue_failed):
            try:
                step()
            except Exception as e:                      # noqa: BLE001
                log.exception("разбор очереди при запуске споткнулся: %s", e)
        self.capture.start()
        threading.Thread(target=report, args=(self.config.root, self._stop, self.config),
                         kwargs={"status": self.status},
                         name="device-status", daemon=True).start()
        self.start_worker()
        threading.Thread(target=self._send, name="sender", daemon=True).start()
        threading.Thread(target=self.commands.run, args=(self._stop,),
                         name="commands", daemon=True).start()
        log.info("слушаю: микрофон + системный звук, очередь %s", self.config.queue_dir)
        self._pump_thread = threading.current_thread()
        try:
            self._pump()
        except KeyboardInterrupt:
            log.info("остановка по Ctrl+C")
        finally:
            self._pumped.set()
            self.stop()

    def start_worker(self) -> None:
        """Поток распознавания. Отдельно от `run`, чтобы `stop` знал, чего ждать."""
        self._worker = threading.Thread(target=self._work, name="stt", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        """Остановка без потерь: дождаться распознавания, но не дольше
        `STOP_DRAIN_S`; поручение без решения сохранить на диск.

        Зовут дважды — из трея («Выход») и из `run` по выходу цикла. Работает
        только первый вызов. Поток трея сначала ждёт, пока главный цикл
        отпустит нарезку: трогать её из двух потоков разом нельзя.
        """
        self._stop.set()
        pump = self._pump_thread
        if pump is not None and pump is not threading.current_thread():
            self._pumped.wait(PUMP_EXIT_S)
        with self._stop_lock:
            if self._stopped:
                return
            self._stopped = True
            try:
                closed = self.segmenter.flush(time.monotonic())
                if closed:
                    self._finish(closed)
            finally:
                # Метка — после хвоста записи: поток распознавания разбирает
                # очередь до неё и только потом выходит. По одному `_stop` он
                # видел «стоп и пусто» раньше, чем хвост попадал в очередь, и
                # последняя фраза терялась.
                self.jobs.put(STOP_JOB)
            self.capture.stop()
            self._drain(STOP_DRAIN_S)

    def _drain(self, limit_s: float) -> None:
        worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=limit_s)
            if worker.is_alive():
                log.warning("остановка: распознавание не уложилось в %.0fс, "
                            "заданий осталось %d — их звук теряется", limit_s,
                            self.jobs.qsize())
        # Уложилось — слежений уже нет, закрытие сессии их сняло. Нет —
        # поручение сохраняется, а не ждёт процесса, которого сейчас не станет.
        saved = 0
        for watch in list(self._watches.values()):
            try:
                saved += watch.suspend()
            except Exception as e:                      # noqa: BLE001
                # Одно слежение не должно утащить остальные и сорвать выход.
                log.error("остановка: поручения сессии %s не сохранились (%s)",
                          watch.session_id, type(e).__name__)
        if saved:
            log.info("остановка: %d поручений ждут на диске следующего запуска", saved)
