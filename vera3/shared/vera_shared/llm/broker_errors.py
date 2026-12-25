"""Отказы клиента AIbroker и сжатие тела ошибки для сообщения."""
from __future__ import annotations

from vera_shared.redact_cut import mask_then_cut

#: `code` сбоя связи, после которого запрос мог дойти до Брокера. Когда его можно повторить — `_send_job`.
NETWORK = "network"
#: `code` сбоя связи, когда хост не ответил за срок соединения: запрос не ушёл, ждать ещё раз незачем.
UNREACHABLE = "unreachable"
#: `code` нехватки своих соединений: запрос не ушёл, Брокер ни при чём — не повторяем и сбоем его не считаем.
LOCAL_POOL = "local_pool"


class BrokerCallFailed(Exception):
    """Broker returned non-2xx or all providers exhausted.

    `code` — машинная причина: `error.code`/`error.type` отказа, `error_code` джобы
    или NETWORK/UNREACHABLE/LOCAL_POOL для сбоя связи. Текст сообщения — только для людей и запасного разбора."""

    def __init__(self, message: str = "", status: int | None = None,
                 refusal: dict | None = None, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.refusal = refusal
        if code is None and refusal is not None:
            found = refusal.get("code") or refusal.get("type")
            code = found if isinstance(found, str) else None
        self.code = code


class BrokerJobPending(BrokerCallFailed):
    """The client's poll ceiling passed while the broker still works the job.
    Carries `job_id` so the caller can come back for the result instead of
    resubmitting the same payload."""

    def __init__(self, job_id: int | str, ceiling: float) -> None:
        super().__init__(f"job {job_id} still pending after {ceiling:.0f}s")
        self.job_id = job_id


class BrokerJobGone(BrokerCallFailed):
    """The broker no longer knows this job (404): retention purged it."""

    def __init__(self, job_id: int | str) -> None:
        super().__init__(f"job {job_id} not found on broker")
        self.job_id = job_id


class BrokerJobErrored(BrokerCallFailed):
    """The job reached the terminal `error` state on the broker."""

    def __init__(self, job_id: int | str, error: object, code: object = None) -> None:
        super().__init__(f"job {job_id} failed: {error}", code=code if isinstance(code, str) and code else None)
        self.job_id = job_id


class BrokerJobCancelled(BrokerCallFailed):
    """The job was cancelled at the broker. Not a BrokerJobErrored: callers treat the two differently."""

    def __init__(self, job_id: int | str) -> None:
        super().__init__(f"job {job_id} unexpected status: 'cancelled'")
        self.job_id = job_id


def _short(body: str, limit: int = 200) -> str:
    """Тело ошибки для сообщения: одна строка. HTML-страница Cloudflare
    иначе растекалась многострочником по логам и triage_error. Маска до обрезки."""
    return mask_then_cut(body, lambda text: " ".join(text.split())[:limit])
