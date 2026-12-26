"""Строки меню значка о разговорах, которые лежат в failed/.

Часть `Listener` (см. app.py). Состояние значка — `status.py`, сам значок —
`tray.py`; здесь только то, что слушатель туда пишет о failed/.
"""
from __future__ import annotations

from vera_listener.gateway_http import ACCESS_CODES

#: Имена строк в меню слушателя (`Status.note_problem`).
SESSIONS_REJECTED = "sessions_rejected"
FAILED_UNKNOWN = "sessions_failed_unknown"


class MenuLines:
    """Строки `Status.note_problem` про отложенные разговоры."""

    def requeue_failed(self) -> tuple[int, int]:
        """Разговоры, отложенные в failed/ из-за отказа доступа, — снова в очередь.

        Один раз при запуске: новое правило (`gateway_http.is_poison`) с такими кодами
        в failed/ больше не кладёт. Без сохранённой причины файл остаётся, а
        их число видно в меню. → (вернули, без причины).
        """
        back, unknown = self.outbox.requeue_failed(ACCESS_CODES)
        self.status.note_problem(
            FAILED_UNKNOWN,
            f"разговоров в failed без сохранённой причины: {unknown}, оставлены "
            "на месте" if unknown else None)
        return back, unknown

    def _note_rejected_sessions(self) -> None:
        """Строка в меню: число и код, без тела ответа и без реплик."""
        if self.sender.rejected:
            self.status.note_problem(
                SESSIONS_REJECTED,
                f"сервер не принял разговоров: {self.sender.rejected} "
                f"({self.sender.rejected_kind}), они в failed")
