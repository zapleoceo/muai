"""media_worker — recognition via broker + queue/retry policy.

Env defaults set before import (media_worker reads them at module load).
"""
# ruff: noqa: I001  # env setup intentionally split around imports
from __future__ import annotations

import os

os.environ.setdefault("INTERNAL_SECRET", "test-internal-secret")
os.environ.setdefault("BROKER_URL", "https://aib.zapleo.com")
os.environ.setdefault("BROKER_PROJECT_KEY", "aib_prj_test")

from unittest.mock import AsyncMock, MagicMock, patch  # noqa: E402

import pytest  # noqa: E402

import media_worker.__main__ as mw  # noqa: E402
import media_worker.recognize as rec  # noqa: E402
import media_worker.repository as repo  # noqa: E402


@pytest.fixture(autouse=True)
def broker_address(monkeypatch):
    """Another test file may have imported the module before the defaults above."""
    monkeypatch.setattr(rec, "BROKER_URL", "https://aib.zapleo.com")
    monkeypatch.setattr(rec, "BROKER_PROJECT_KEY", "aib_prj_test")


@pytest.fixture(autouse=True)
def broker_notes(monkeypatch):
    """The notes about the broker job go to the database, which most tests here do not have."""
    monkeypatch.setattr(rec, "_submit_key", AsyncMock(return_value="key-1"))
    monkeypatch.setattr(rec, "_keep_job", AsyncMock())


@pytest.fixture(autouse=True)
def upkeep(monkeypatch):
    """The loop looks after the queue as well, its queries are checked in test_media_requeue."""
    monkeypatch.setattr(mw.media_requeue, "run", run := AsyncMock(return_value=True))
    return run


def test_main_module_wires_up():
    # smoke: the glue module imports cleanly and carries the loop config
    assert mw.POLL_S >= 1
    assert mw.main_loop is not None


# ─── _is_permanent ─────────────────────────────────────────────────────────


def test_permanent_on_client_4xx():
    for e in ("broker vision HTTP 400: bad", "HTTP 401 unauth",
              "http 403 scope", "broker whisper HTTP 413: too big"):
        assert repo._is_permanent(e) is True


def test_transient_on_rate_limit_and_5xx():
    for e in ("broker vision HTTP 429: slow down",
              "broker whisper HTTP 503: no key",
              "broker vision HTTP 502: bad gateway",
              "download: connection reset"):
        assert repo._is_permanent(e) is False


def test_permanent_on_broker_status_format():
    # Регрессия 17.09.2026: брокер отвечает "broker 400: ...", а маркеры знали
    # только литерал "http 400" — ошибка считалась временной, media_permanent
    # оставался false, и media_requeue.top_up возвращал событие в очередь каждые
    # три часа. Замер за 48 часов до фикса: 115 срабатываний broker 400.
    assert repo._is_permanent(
        'broker 400: {"detail":"inline image #1 is an MP4/MOV video container '
        '— the declared image/jpeg cannot be decoded by any vision provider"}'
    ) is True
    assert repo._is_permanent('broker 413: {"detail":"payload too big"}') is True
    assert repo._is_permanent("broker poll 404: job not found") is True


def test_transient_on_broker_status_format():
    # Обратная сторона той же монеты: помеченное постоянным не пробуется НИКОГДА,
    # поэтому темп (429) и отказы провайдера (5xx) обязаны остаться временными.
    for e in ('broker 429: {"detail":"rate limited"}',
              "broker 503: no provider available for capability=vision",
              "broker poll 502: bad gateway",
              "broker 500: internal error",
              "broker network: ConnectTimeout(host=broker, port=8080)"):
        assert repo._is_permanent(e) is False, e


def test_status_not_read_from_arbitrary_numbers():
    # Код читается только рядом со словом-маркером: цифры из текста ошибки
    # (размеры, id) не должны делать событие вечно-недостижимым.
    assert repo._is_permanent("download: connection reset after 404 bytes") is False


def test_permanent_on_misconfig_and_empty():
    assert repo._is_permanent("BROKER_URL/BROKER_PROJECT_KEY not set") is True
    assert repo._is_permanent("broker vision returned empty text") is True


def test_permanent_on_oversize_and_timeout():
    # oversize файл не влезет никогда, зависший — зависнет снова: degrade сразу,
    # не жечь 3 ретрая (2m/15m/60m)
    assert repo._is_permanent("download: too large: 900000000 bytes (>26214400 limit)") is True
    assert repo._is_permanent("download: download timed out after 55s") is True


def test_no_provider_503_is_transient():
    # 503 "no provider available" = all gemini keys momentarily cooled
    # (free-tier churn). They recover in minutes, so this MUST be transient —
    # the backoff retry catches a live key. Degrading would lose the image.
    assert repo._is_permanent(
        "broker vision HTTP 503: no provider available for capability=vision"
    ) is False


# ─── _plan_failure (pure retry/degrade decision) ───────────────────────────


def test_plan_failure_first_transient_schedules_retry():
    plan = repo._plan_failure({}, "broker vision HTTP 503: no provider")
    assert plan["degrade"] is False
    assert plan["retry_count"] == 1
    assert plan["backoff_min"] == repo.BACKOFF_MIN[0]
    assert "retry#1" in plan["action"]


def test_plan_failure_escalates_backoff():
    p2 = repo._plan_failure({"media_retry_count": 1}, "HTTP 429")
    assert p2["retry_count"] == 2
    assert p2["backoff_min"] == repo.BACKOFF_MIN[1]


def test_plan_failure_degrades_after_max_retries():
    plan = repo._plan_failure({"media_retry_count": repo.MAX_MEDIA_RETRIES - 1},
                              "HTTP 503")
    assert plan["degrade"] is True
    assert plan["action"] == "degraded"


def test_plan_failure_degrades_immediately_on_permanent():
    plan = repo._plan_failure({}, "broker vision HTTP 403: scope")
    assert plan["degrade"] is True
    assert plan["action"] == "degraded(permanent)"


def test_plan_failure_handles_none_meta():
    plan = repo._plan_failure(None, "HTTP 503")
    assert plan["retry_count"] == 1


# ─── _claim_limit (pause + rate gate) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_claim_limit_zero_when_paused():
    with patch.object(repo, "is_backfill_paused", AsyncMock(return_value=True)):
        assert await repo._claim_limit() == 0


@pytest.mark.asyncio
async def test_claim_limit_full_batch_when_unlimited():
    with patch.object(repo, "is_backfill_paused", AsyncMock(return_value=False)), \
         patch.object(repo, "reserve_backfill_allowance", AsyncMock(return_value=None)):
        assert await repo._claim_limit() == repo.BATCH


@pytest.mark.asyncio
async def test_claim_limit_capped_by_allowance():
    with patch.object(repo, "is_backfill_paused", AsyncMock(return_value=False)), \
         patch.object(repo, "reserve_backfill_allowance", AsyncMock(return_value=1)):
        assert await repo._claim_limit() == 1


@pytest.mark.asyncio
async def test_claim_batch_returns_empty_on_zero_limit():
    # limit<=0 short-circuits before touching the DB (both modes)
    assert await repo._claim_batch(0) == []
    assert await repo._claim_batch(0, voice_only=True) == []


def test_claim_batch_voice_only_filters_kind():
    # voice_only=True добавляет фильтр по kind, чтобы при капе vision
    # разбирать только whisper-события; без него — весь Telegram media_pending
    import inspect
    src = inspect.getsource(repo._claim_batch)
    assert "voice_only" in inspect.signature(repo._claim_batch).parameters
    assert "AND metadata->>'media_kind' IN ('voice','audio')" in src


class _FakeClaimSession:
    """Мок-сессия: ловит выполненный SQL, возвращает пустой набор строк."""
    def __init__(self):
        self.sql = ""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, stmt, params=None):
        self.sql = str(stmt)
        from unittest.mock import MagicMock
        res = MagicMock()
        res.mappings.return_value.all.return_value = []
        return res


@pytest.mark.asyncio
@pytest.mark.parametrize("voice_only", [False, True])
async def test_claim_limits_the_sources_before_the_lease(voice_only):
    """Only these two have a receiver that gives the file."""
    sess = _FakeClaimSession()
    with patch.object(repo, "get_session", lambda: sess):
        await repo._claim_batch(1, voice_only=voice_only)
    selection = sess.sql.split("AS died FROM events")[1].split("FOR UPDATE")[0]
    assert "source IN ('telegram', 'whatsapp')" in selection.split("ORDER BY")[0]


@pytest.mark.asyncio
async def test_claim_batch_builds_kind_filter_only_when_voice_only():
    sess = _FakeClaimSession()
    with patch.object(repo, "get_session", lambda: sess):
        assert await repo._claim_batch(5) == []
        assert "media_kind' IN ('voice','audio')" not in sess.sql.split("ORDER BY")[0]
    sess2 = _FakeClaimSession()
    with patch.object(repo, "get_session", lambda: sess2):
        assert await repo._claim_batch(5, voice_only=True) == []
        # фильтр в WHERE (до ORDER BY), не только в ORDER BY
        assert "media_kind' IN ('voice','audio')" in sess2.sql.split("ORDER BY")[0]


def test_lease_is_short_and_outlives_a_voice_without_renewals():
    """Второй вызов whisper, пока идёт первый, — вторая оплата: у голосового нет номера задания."""
    voice_s = 60 + 120   # скачивание и ответ
    assert voice_s < repo.LEASE_MIN * 60 <= 600
    assert repo.RENEW_S * 3 < repo.LEASE_MIN * 60, "одна неудачная запись не должна стоить брони"


def test_vision_deadline_exceeds_the_client_default():
    # дефолт клиента (120с) обрывал джобу, которая ещё ждёт ключ в очереди брокера
    assert rec.VISION_DEADLINE_S >= 300


@pytest.mark.asyncio
async def test_claim_batch_stamps_configured_lease():
    sess = _FakeClaimSession()
    with patch.object(repo, "get_session", lambda: sess):
        await repo._claim_batch(5)
    assert f"make_interval(mins => {repo.LEASE_MIN})" in sess.sql


def test_claim_batch_prioritises_voice_then_newest():
    # voice/audio (быстрый whisper) вперёд фото (медленный vision); внутри
    # класса — newest-first (живые впереди requeue-бэклога)
    import inspect
    src = inspect.getsource(repo._claim_batch)
    assert "IN ('voice','audio')) DESC, id DESC" in src


# ─── _broker_headers ───────────────────────────────────────────────────────


def test_broker_headers_carries_project_key():
    h = rec._broker_headers()
    assert h["X-Project-Key"] == "aib_prj_test"


def test_broker_headers_raises_when_unconfigured(monkeypatch):
    monkeypatch.setattr(rec, "BROKER_URL", "")
    with pytest.raises(RuntimeError, match="BROKER_URL"):
        rec._broker_headers()


# ─── _recognize_photo (broker vision) ──────────────────────────────────────


@pytest.mark.asyncio
async def test_recognize_photo_sends_multimodal_and_returns_text():
    captured = {}

    async def fake_chat_async(*, messages, capability, event_id=None, **kw):
        captured["capability"] = capability
        captured["messages"] = messages
        captured["event_id"] = event_id
        captured["kw"] = kw
        return "на фото кот", {"provider": "gemini"}

    with patch.object(rec, "chat_async", AsyncMock(side_effect=fake_chat_async)):
        txt = await rec._recognize_photo("BASE64DATA", "image/jpeg", event_id=42)

    assert txt == "на фото кот"
    assert captured["capability"] == "vision"
    assert captured["event_id"] == 42
    assert captured["kw"]["queue"] == "agent.media-vision"
    # без явного дедлайна chat_async взял бы 120с из broker_client и бросил
    # бы vision-джобу, которую брокер ещё считает
    assert captured["kw"]["poll_deadline_s"] == rec.VISION_DEADLINE_S
    # Without it a ready answer waits for the end of a 5-10 s sleep between polls.
    assert captured["kw"]["long_poll"] is True
    content = captured["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,BASE64")


@pytest.mark.asyncio
async def test_recognize_photo_raises_on_broker_error():
    with patch.object(rec, "chat_async",
                      AsyncMock(side_effect=rec.LLMCallFailed("no provider"))), \
            pytest.raises(RuntimeError, match="no provider"):
        await rec._recognize_photo("x", "image/png")


@pytest.mark.asyncio
async def test_recognize_photo_raises_on_empty_text():
    with patch.object(rec, "chat_async",
                      AsyncMock(return_value=("   ", {"provider": "gemini"}))), \
            pytest.raises(RuntimeError, match="empty text"):
        await rec._recognize_photo("x", "image/png")


# ─── _recognize_audio (broker whisper) ─────────────────────────────────────


class _FakeResp:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}
        self.text = str(payload)

    def json(self):
        return self._payload


@pytest.mark.asyncio
async def test_recognize_audio_returns_text(sqlite_db):
    async def fake_post(self, url, params=None, files=None, headers=None, **kw):
        assert "transcribe" in url
        assert headers["X-Agent-Id"] == "media_transcribe"
        assert headers["X-Prompt-Version"] == "0"
        assert all(kw["data"][field] for field in ("task", "context", "prompt"))
        assert files is not None
        return _FakeResp(200, {"text": "привет это голосовое"})

    with patch("httpx.AsyncClient.post", fake_post):
        txt = await rec._recognize_audio(b"oggbytes", "audio/ogg")
    assert txt == "привет это голосовое"


@pytest.mark.asyncio
async def test_recognize_audio_placeholder_on_silence(sqlite_db):
    async def fake_post(self, url, params=None, files=None, headers=None, **kw):
        return _FakeResp(200, {"text": ""})

    with patch("httpx.AsyncClient.post", fake_post):
        txt = await rec._recognize_audio(b"ogg", "audio/ogg")
    assert txt == rec._EMPTY_TRANSCRIPT


@pytest.mark.asyncio
async def test_recognize_audio_raises_on_http_error(sqlite_db):
    async def fake_post(self, url, params=None, files=None, headers=None, **kw):
        return _FakeResp(503, {"detail": "no key"})

    with patch("httpx.AsyncClient.post", fake_post), \
            pytest.raises(RuntimeError, match="broker whisper HTTP 503"):
        await rec._recognize_audio(b"ogg", "audio/ogg")


@pytest.mark.asyncio
async def test_recognize_audio_rejects_oversize(sqlite_db):
    big = b"x" * (rec._MAX_AUDIO_BYTES + 1)
    with pytest.raises(RuntimeError, match="413"):
        await rec._recognize_audio(big, "audio/ogg")


# ─── warm_entity_cache ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_warm_entity_cache_ok_first_try():
    async def fake_post(self, url, json=None, headers=None, **kw):
        assert url.endswith("/tools/list_dialogs")
        assert headers["X-Internal-Secret"] == "test-internal-secret"
        return _FakeResp(200, {"dialogs": [], "count": 42})

    with patch("httpx.AsyncClient.post", fake_post):
        assert await rec.warm_entity_cache(attempts=1) is True


@pytest.mark.asyncio
async def test_warm_entity_cache_gives_up_but_does_not_raise():
    async def fake_post(self, url, **kw):
        return _FakeResp(503, {})

    with patch("httpx.AsyncClient.post", fake_post):
        assert await rec.warm_entity_cache(attempts=2, delay_s=0) is False


# ─── _process_one routing ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_process_one_missing_metadata():
    seg, extra, err = await rec._process_one(
        {"id": 1, "content_text": "", "metadata": {}})
    assert seg == ""
    assert extra == {}
    assert "missing" in err


@pytest.mark.asyncio
async def test_process_one_photo_happy():
    row = {"id": 1, "content_text": "[photo]",
           "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "photo"}}
    with patch.object(rec, "_download",
                      AsyncMock(return_value=(b"img", "image/jpeg", None))), \
         patch.object(rec, "_recognize_photo",
                      AsyncMock(return_value="кот на диване")):
        seg, extra, err = await rec._process_one(row)
    assert err is None
    # метка успеха — иначе замер остатка считает фото несделанным вечно
    assert extra == {"media_recognition": "ok_broker"}
    assert "кот на диване" in seg


def _whatsapp_row():
    return {"id": 1, "content_text": "[image]", "source": "whatsapp", "source_event_id": "wa:1", "account": "wa:a",
            "metadata": {"chat_id": "1@test", "message_id": "m", "media_kind": "image",
                         "media_meta": {"mime": "image/png"}}}


@pytest.mark.asyncio
async def test_a_whatsapp_image_is_read_through_its_receiver(monkeypatch):
    monkeypatch.setattr(rec, "download_whatsapp", fetch := AsyncMock(return_value=b"img"))
    monkeypatch.setattr(rec, "_submit_key", AsyncMock(return_value="key"))
    monkeypatch.setattr(rec, "_recognize_photo", read := AsyncMock(return_value="TOTAL"))
    seg, extra, err = await rec._process_one(_whatsapp_row())
    fetch.assert_awaited_once_with("wa:1", "wa:a")
    assert read.await_args.args[1] == "image/png"
    assert (seg, err) == ("\n--- recognized photo ---\nTOTAL", None)
    assert extra == {"media_recognition": "ok_broker", "media_text": "ok"}


@pytest.mark.asyncio
@pytest.mark.parametrize("status,permanent", [(410, True), (404, True), (502, False)])
async def test_a_deleted_whatsapp_file_is_final_and_a_failed_download_is_not(monkeypatch, status, permanent):
    import httpx

    answer = httpx.Response(status, request=httpx.Request("POST", "http://receiver/media"))
    monkeypatch.setattr(rec, "download_whatsapp", AsyncMock(
        side_effect=httpx.HTTPStatusError("x", request=answer.request, response=answer)))
    monkeypatch.setattr(rec, "_recognize_photo", read := AsyncMock())
    _, _, err = await rec._process_one(_whatsapp_row())
    read.assert_not_awaited()
    assert repo._is_permanent(err) is permanent and repo.failure_code(err) == f"download_http_{status}"


@pytest.mark.asyncio
async def test_process_one_download_fail_returns_err():
    row = {"id": 1, "content_text": "[photo]",
           "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "photo"}}
    with patch.object(rec, "_download",
                      AsyncMock(return_value=(None, None, "deleted"))):
        seg, extra, err = await rec._process_one(row)
    assert seg == ""
    assert "download" in err


@pytest.mark.asyncio
async def test_process_one_sticker_goes_through_vision():
    """Stickers (static webp) are recognized via vision, labelled distinctly."""
    row = {"id": 1, "content_text": "[sticker: 😂]",
           "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "sticker"}}
    with patch.object(rec, "_download",
                      AsyncMock(return_value=(b"webp", "image/webp", None))), \
         patch.object(rec, "_recognize_photo",
                      AsyncMock(return_value="смеющийся персонаж")):
        seg, extra, err = await rec._process_one(row)
    assert err is None
    assert "смеющийся персонаж" in seg
    assert "recognized sticker" in seg


@pytest.mark.asyncio
async def test_process_one_voice_marks_source():
    row = {"id": 1, "content_text": "[voice: 5s]",
           "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "voice"}}
    with patch.object(rec, "_download",
                      AsyncMock(return_value=(b"ogg", "audio/ogg", None))), \
         patch.object(rec, "_recognize_audio",
                      AsyncMock(return_value="привет")):
        seg, extra, err = await rec._process_one(row)
    assert err is None
    assert "привет" in seg
    assert "voice transcription" in seg
    assert extra == {"media_recognition": "ok_broker"}


@pytest.mark.asyncio
async def test_process_one_voice_fail_returns_err():
    row = {"id": 1, "content_text": "[voice: 5s]",
           "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "voice"}}
    with patch.object(rec, "_download",
                      AsyncMock(return_value=(b"ogg", "audio/ogg", None))), \
         patch.object(rec, "_recognize_audio",
                      AsyncMock(side_effect=RuntimeError("broker whisper HTTP 503"))):
        seg, extra, err = await rec._process_one(row)
    assert seg == ""
    assert "whisper" in err


# ─── _on_success / _on_failure (DB mocked) ─────────────────────────────────


class _FakeResult:
    def __init__(self, rowcount: int):
        self.rowcount = rowcount


class _FakeSession:
    """Async-ctx session whose execute() just records calls — no real DB."""
    def __init__(self, rowcount: int = 1):
        self.calls = []
        self.rowcount = rowcount

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def execute(self, stmt, params=None):
        self.calls.append((str(stmt), params))
        return _FakeResult(self.rowcount)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
async def test_download_recovers_after_twenty_transient_failures(monkeypatch, status):
    sess = _FakeSession()
    monkeypatch.setattr(repo, "get_session", lambda: sess)
    monkeypatch.setattr(mw, "try_wake", wake := AsyncMock())
    monkeypatch.setattr(rec, "_download", AsyncMock(side_effect=[
        *[(None, None, f"HTTP {status}: unavailable")] * 20, (b"img", "image/jpeg", None),
    ]))
    monkeypatch.setattr(rec, "_recognize_photo", recognize := AsyncMock(return_value="TOTAL"))
    meta = {"media_kind": "photo", "chat_id": 1, "msg_id": 2}
    row = {"id": 5, "metadata": meta}
    for count, delay in enumerate([2, 4, 8] + [15] * 17, 1):
        await mw._handle_row(row)
        sql, params = sess.calls[-1]
        assert "media_next_retry_at" in sql
        assert (params["cnt"], params["backoff"]) == (count, delay)
        meta["media_retry_count"] = params["cnt"]
    recognize.assert_not_awaited()
    wake.assert_not_awaited()
    await mw._handle_row(row)
    recognize.assert_awaited_once()
    wake.assert_awaited_once()
    sql, params = sess.calls[-1]
    assert "triage_status = 'pending'" in sql and params["app"].endswith("TOTAL")


@pytest.mark.parametrize("err", [
    "download: HTTP 403: Could not find the input entity",
    "download: HTTP 503: access denied",
    "download: HTTP 503: permission denied",
])
def test_access_refusal_never_retries_even_on_a_cold_cache_or_gateway_failure(err):
    assert repo._plan_failure({}, err)["permanent"]


@pytest.mark.parametrize("err,notes", [
    ("download: HTTP 403", {}),
    ("download: HTTP 503: message not found", {}),
    ("download: error HTTP 503", {}),
    ("download: HTTP 503", {"media_submit_key": "unknown"}),
    ("download: HTTP 503", {"media_job_id": 77}),
    ("whisper: broker whisper HTTP 503", {}),
    ("vision: broker vision: broker poll 502", {"media_job_id": 77}),
    ("unexpected: HTTP 502", {}),
])
def test_only_fresh_transient_downloads_escape_the_attempt_limit(err, notes):
    assert repo._plan_failure({"media_retry_count": 20, **notes}, err)["degrade"]


@pytest.mark.asyncio
async def test_on_success_merges_extra_meta():
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        await repo._on_success(9, {}, "\n--- voice transcription ---\nтекст",
                               {"media_recognition": "ok_local"})
    sql, params = sess.calls[0]
    assert "content_text" in sql
    assert params["id"] == 9
    assert params["extra"] == '{"media_recognition": "ok_local"}'


@pytest.mark.asyncio
async def test_on_success_without_extra_meta_merges_empty():
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        await repo._on_success(9, {}, "text", {})
    _sql, params = sess.calls[0]
    assert params["extra"] == "{}"


@pytest.mark.asyncio
async def test_on_success_guards_double_append():
    # rowcount=0: the row is finished or belongs to another worker, the caller must stop.
    sess = _FakeSession(rowcount=0)
    with patch.object(repo, "get_session", lambda: sess), pytest.raises(repo.LeaseLost):
        await repo._on_success(9, {}, "text", {})
    sql, _params = sess.calls[0]
    assert "triage_status = 'media_pending'" in sql


@pytest.mark.asyncio
async def test_on_failure_degrade_branch_runs_sql():
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        action = await repo._on_failure(42, {}, "broker vision HTTP 403: scope")
    assert action == "degraded(permanent)"
    sql, params = sess.calls[0]
    assert "media_recognition" in sql
    assert params["id"] == 42
    assert params["perm"] == "true"


def test_download_failures_are_permanent_and_degrade_at_once():
    """Файла нет — ни ретраить, ни доливать. 12.09.2026: 307 попыток за 4 часа
    на «Could not find the input entity», ноль успехов — три круга на каждое
    такое фото это чистый простой очереди. Один предикат на оба решения."""
    for err in ("download: message not found",
                "download: no media on this message",
                "download: download returned None (deleted?)",
                "download: too large: 90000000 bytes (>25MB)",
                "broker vision HTTP 413: payload too large"):
        assert repo._is_permanent(err), err
        plan = repo._plan_failure({}, err)
        assert plan["degrade"] is True and plan["action"] == "degraded(permanent)", err


def test_missing_entity_gets_exactly_one_retry_for_a_cold_cache():
    """warm_entity_cache — best-effort: если ингестор ещё грузится, воркер
    через 5 минут идёт клеймить с холодным кэшем, и «нет пира» в этом окне —
    не приговор. Первая осечка → ретрай через 2 мин, вторая → permanent."""
    err = "download: ValueError: Could not find the input entity for PeerUser(1)"
    first = repo._plan_failure({}, err)
    assert first["degrade"] is False
    assert first["action"] == "retry#1 in 2m"
    second = repo._plan_failure({"media_retry_count": 1}, err)
    assert second["degrade"] is True
    assert second["action"] == "degraded(permanent)"
    # удалённое сообщение кэшем не лечится — permanent сразу
    assert repo._plan_failure({}, "download: message not found")["degrade"] is True


def test_transient_failures_stay_recoverable():
    # 503/429 лечатся временем — такое ретраим и доливаем обратно
    for err in ("vision: broker vision HTTP 503: no provider available",
                "broker vision HTTP 429: rate limit",
                "job still pending after 900s"):
        assert not repo._is_permanent(err), err


def test_number_from_the_message_body_is_not_a_status_code():
    """Число в ТЕКСТЕ ошибки — не код ответа, и хоронить по нему нельзя.

    Обычный длинный войс даёт `whisper: file is 413 seconds long`. Пока зазор
    между маркером и цифрами был широким, 413 читалось как HTTP 413, событие
    уезжало в `media_permanent` и терялось навсегда.
    """
    for err in ("whisper: file is 413 seconds long",
                "broker: upload of 404 files started",
                "vision returned after 500 ms of waiting"):
        assert not repo._is_permanent(err), err


def test_status_code_right_after_the_marker_is_still_caught():
    """Все четыре живых формата кода читаются — и 5xx среди них остаётся 5xx."""
    for err, code in (("http 413: audio > 25MB", 413),
                      ('broker 400: {"detail":"bad request"}', 400),
                      ("broker poll 502: gateway", 502),
                      ("broker whisper HTTP 413: too big", 413)):
        got = repo._STATUS_RE.search(err)
        assert got is not None and int(got.group(1)) == code, err
    # хоронится только 4xx кроме 429
    assert repo._is_permanent("http 413: audio > 25MB")
    assert repo._is_permanent('broker 400: {"detail":"bad request"}')
    assert not repo._is_permanent("broker poll 502: gateway")


@pytest.mark.asyncio
@pytest.mark.parametrize("err,code", [
    ("download: message not found", "download_message_gone"),
    ("download: ValueError: Could not find the input entity for PeerUser(1)", "download_peer_unknown"),
    ("download: HTTP 502: secret words", "download_http_502"),
    ("vision: broker vision: broker 503: secret words", "vision_http_503"),
    ("vision: job 5 still pending after 900s", "vision_job_pending"),
    ("whisper: secret words", "whisper_error"),
    ("the attempt was cut off, its lease ran out", "interrupted"),
    ("missing chat_id/msg_id/media_kind in metadata", "no_reference"),
    ("unexpected: ValueError: secret words", "error"),
])
@pytest.mark.parametrize("retries", [0, 2])
async def test_failure_leaves_a_short_code_and_the_time_in_metadata(err, code, retries):
    import json

    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        await repo._on_failure(42, {"media_retry_count": retries}, err)
    sql, params = sess.calls[0]
    kept = json.loads(params["failure"])
    assert "CAST(:failure AS jsonb)" in sql and kept.pop("media_failed_at")
    assert kept == {"media_failure_code": code}


@pytest.mark.asyncio
@pytest.mark.parametrize("err", ["whisper: broker whisper HTTP 503", "vision: broker vision HTTP 503: no provider"])
async def test_on_failure_never_resubmits_an_unconfirmed_paid_call(err):
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        action = await repo._on_failure(43, {"media_submit_key": "obsolete"}, err, {})
    assert action == "degraded(permanent)"
    _sql, params = sess.calls[0]
    assert params["perm"] == "true"


@pytest.mark.asyncio
async def test_on_failure_retry_branch_runs_sql():
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        action = await repo._on_failure(7, {}, "broker vision HTTP 503: busy")
    assert "retry#1" in action
    sql, params = sess.calls[0]
    assert "media_next_retry_at" in sql
    assert "make_interval" in sql
    assert params["cnt"] == 1
    assert params["backoff"] == repo.BACKOFF_MIN[0]
    assert params["id"] == 7


# ─── возобновление джобы брокера (media_job_id) ────────────────────────────


@pytest.mark.asyncio
async def test_process_one_carries_job_id_when_broker_is_still_working():
    """Дедлайн вышел, брокер считает — job_id уезжает в carry_meta, а не
    теряется: следующая попытка вернётся за результатом."""
    from vera_shared.llm.client import LLMJobPending
    row = {"id": 1, "content_text": "[photo]",
           "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "photo"}}
    with patch.object(rec, "_download",
                      AsyncMock(return_value=(b"img", "image/jpeg", None))), \
         patch.object(rec, "_recognize_photo",
                      AsyncMock(side_effect=LLMJobPending(482778, "job 482778 still pending"))):
        seg, extra, err = await rec._process_one(row)
    assert seg == ""
    assert extra == {"media_job_id": 482778, "media_submit_key": "key-1"}
    assert "still pending" in err
    assert not repo._is_permanent(err)


@pytest.mark.asyncio
async def test_process_one_resumes_the_remembered_job():
    row = {"id": 1, "content_text": "[photo]",
           "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "photo",
                        "media_job_id": 482778}}
    with patch.object(rec, "_download",
                      AsyncMock(return_value=(b"img", "image/jpeg", None))), \
         patch.object(rec, "_recognize_photo",
                      AsyncMock(return_value="кот")) as vision:
        _seg, _extra, err = await rec._process_one(row)
    assert err is None
    assert vision.await_args.kwargs["resume_job_id"] == 482778


@pytest.mark.asyncio
async def test_recognize_photo_forwards_resume_id_and_lets_pending_through():
    from vera_shared.llm.client import LLMJobPending
    captured = {}

    async def fake_chat_async(**kw):
        captured.update(kw)
        raise LLMJobPending(5, "job 5 still pending")

    with patch.object(rec, "chat_async", AsyncMock(side_effect=fake_chat_async)), \
         pytest.raises(LLMJobPending):
        await rec._recognize_photo("b64", "image/jpeg", resume_job_id=5)
    assert captured["resume_job_id"] == 5


@pytest.mark.asyncio
async def test_on_failure_retry_persists_carry_meta():
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        await repo._on_failure(7, {}, "vision: job 5 still pending after 900s",
                               carry_meta={"media_job_id": 5})
    sql, params = sess.calls[0]
    assert "CAST(:carry AS jsonb)" in sql
    assert params["carry"] == '{"media_job_id": 5}'
    # старая ссылка стирается до слияния: жива, только если carry принёс её заново
    assert "- 'media_job_id' - 'media_submit_key') || CAST(:carry AS jsonb)" in sql


@pytest.mark.asyncio
async def test_giving_up_forgets_the_broker_job():
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        await repo._on_failure(9, {"media_retry_count": 2}, "vision: x", {"media_submit_key": "key-1"})
    sql, params = sess.calls[0]
    assert "- 'media_job_id' - 'media_submit_key')" in sql and params["kept"] == "{}"


@pytest.mark.asyncio
async def test_on_success_forgets_the_job_id():
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        await repo._on_success(9, {}, "text", {"media_recognition": "ok_broker"})
    sql, _params = sess.calls[0]
    assert "- 'media_job_id'" in sql


# ─── параллельная обработка батча ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_batch_rows_are_processed_concurrently():
    """Последовательная обработка упирает темп в одно фото за раз. Проверяем именно ОДНОВРЕМЕННОСТЬ: второй ряд стартует, не дожидаясь
    первого."""
    import asyncio

    started: list[int] = []
    release = asyncio.Event()

    async def slow_process(row):
        started.append(row["id"])
        if row["id"] == 1:
            await release.wait()          # первый «зависает» на распознавании
        return "txt", {}, None

    with patch.object(mw, "_process_one", slow_process), \
         patch.object(mw, "_on_success", AsyncMock()), \
         patch.object(mw, "_on_failure", AsyncMock()):
        gathered = asyncio.gather(
            *(mw._handle_row({"id": i, "metadata": {}}) for i in (1, 2, 3)))
        await asyncio.sleep(0)            # дать очереди событий провернуться
        await asyncio.sleep(0)
        assert started == [1, 2, 3], "строки 2 и 3 ждут первую — обработка последовательная"
        release.set()
        await gathered


@pytest.mark.asyncio
async def test_one_bad_row_does_not_sink_its_neighbours():
    """gather без изоляции уронил бы весь батч на одном исключении, и соседние
    строки остались бы захваченными до истечения лиза."""
    import asyncio

    async def boom_for_two(row):
        if row["id"] == 2:
            raise RuntimeError("нежданное")
        return "txt", {}, None

    ok = AsyncMock()
    fail = AsyncMock(return_value="degraded")
    with patch.object(mw, "_process_one", boom_for_two), \
         patch.object(mw, "_on_success", ok), \
         patch.object(mw, "_on_failure", fail):
        await asyncio.gather(
            *(mw._handle_row({"id": i, "metadata": {}}) for i in (1, 2, 3)))

    assert {c.args[0] for c in ok.await_args_list} == {1, 3}
    assert fail.await_args.args[0] == 2
    assert "unexpected: RuntimeError" in fail.await_args.args[2]


@pytest.mark.asyncio
@pytest.mark.parametrize("err,action,woken", [
    (None, "", True), ("vision", "degraded", True), ("vision", "retry#1 in 2m", False)])
async def test_dispatcher_is_woken_only_when_the_text_is_final(monkeypatch, err, action, woken):
    from unittest.mock import AsyncMock

    from media_worker import __main__ as worker
    from vera_shared.inbox import wake as inbox_wake

    wake = AsyncMock(side_effect=RuntimeError("db"))
    monkeypatch.setattr(worker, "_process_one", AsyncMock(return_value=("text", {}, err)))
    monkeypatch.setattr(worker, "_on_success", AsyncMock())
    monkeypatch.setattr(worker, "_on_failure", AsyncMock(return_value=action))
    monkeypatch.setattr(inbox_wake, "wake", wake)
    await worker._handle_row({"id": 7, "metadata": {}})
    assert wake.await_count == int(woken)


@pytest.mark.asyncio
async def test_slow_row_does_not_hold_the_other_lane(monkeypatch):
    """2026-12-23: one photo took 900 s, and voices of that time were claimed 10-15 minutes later."""
    import asyncio

    queue = [1, 2]
    done: list[int] = []

    async def claim(limit, **_):
        return [{"id": queue.pop(0), "metadata": {}} for _ in range(min(limit, len(queue)))]

    async def process(row):
        if row["id"] == 1:
            await asyncio.Event().wait()
        done.append(row["id"])
        return "text", {}, None

    monkeypatch.setattr(mw, "POLL_S", 0)
    monkeypatch.setattr(mw, "_claim_batch", claim)
    monkeypatch.setattr(repo, "is_backfill_paused", AsyncMock(return_value=False))
    monkeypatch.setattr(repo, "reserve_backfill_allowance", AsyncMock(return_value=None))
    monkeypatch.setattr("vera_shared.llm.circuit.llm_cooldown_remaining_s", AsyncMock(return_value=0))
    monkeypatch.setattr(mw, "llm_cooldown_remaining_s", AsyncMock(return_value=0), raising=False)
    monkeypatch.setattr(mw, "_process_one", process)
    for name in ("init_engine", "warm_entity_cache", "_on_success", "try_wake"):
        monkeypatch.setattr(mw, name, AsyncMock())
    worker = asyncio.create_task(mw.main_loop())
    try:
        async with asyncio.timeout(3):
            while done != [2]:
                await asyncio.sleep(0)
            # Arrives while the first row is still being recognized.
            queue.append(3)
            while done != [2, 3]:
                await asyncio.sleep(0)
    finally:
        worker.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize("cooldown,voice_only", [(0, False), (30, True), (500, True)])
async def test_idle_lane_claims_what_it_may(monkeypatch, cooldown, voice_only):
    claim = AsyncMock(return_value=[])
    monkeypatch.setattr(mw, "_claim_batch", claim)
    monkeypatch.setattr(mw, "_claim_limit", AsyncMock(return_value=1))
    monkeypatch.setattr(mw, "llm_cooldown_remaining_s", AsyncMock(return_value=cooldown))
    assert await mw._turn() == mw.POLL_S
    claim.assert_awaited_once_with(1, voice_only=voice_only)


@pytest.mark.asyncio
async def test_voice_arriving_during_vision_cooldown_is_claimed_on_the_next_poll(monkeypatch):
    """An idle lane slept up to 60 s of the cooldown, and a voice message received meanwhile waited."""
    import asyncio

    clock, cooldown_ends = 0.0, 500.0
    queue = [{"id": 1, "kind": "photo", "at": 0.0}, {"id": 2, "kind": "voice", "at": 1.0}]
    claimed: dict[int, float] = {}

    async def cooldown(_capability):
        return max(0.0, cooldown_ends - clock)

    async def claim(_limit, *, voice_only):
        for row in queue:
            if row["at"] <= clock and (row["kind"] == "voice" or not voice_only):
                queue.remove(row)
                claimed[row["id"]] = clock
                return [{"id": row["id"], "metadata": {}}]
        return []

    async def pause(waiter, seconds):
        nonlocal clock
        waiter.close()
        clock += seconds
        if not queue:
            raise asyncio.CancelledError
        raise TimeoutError

    monkeypatch.setattr(mw, "llm_cooldown_remaining_s", cooldown)
    monkeypatch.setattr(mw, "_claim_limit", AsyncMock(return_value=1))
    monkeypatch.setattr(mw, "_claim_batch", claim)
    monkeypatch.setattr(mw, "_handle_row", AsyncMock())
    monkeypatch.setattr(mw.asyncio, "wait_for", pause)
    with pytest.raises(asyncio.CancelledError):
        await mw._lane(asyncio.Event())

    assert claimed[2] == mw.POLL_S, "the voice message waited for the vision cooldown"
    assert cooldown_ends <= claimed[1] < cooldown_ends + mw.POLL_S, "the photo was claimed outside its time"


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [
    "llm_cooldown_remaining_s", "_claim_limit", "_claim_batch", "_process_one", "_on_success", "_on_failure", "wake"])
async def test_error_in_one_lane_does_not_interrupt_the_other(monkeypatch, broken):
    import asyncio

    from vera_shared.inbox import wake as inbox_wake

    queue = [11]
    failed = 0
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

    def step(name, result):
        async def run(*args, **_):
            nonlocal failed
            # Only the other lane meets the error, and only while row 11 is being recognized.
            first = bool(args) and (args[0] == 11 or isinstance(args[0], dict) and args[0]["id"] == 11)
            if name == broken and started.is_set() and not first:
                failed += 1
                raise RuntimeError("db")
            return await result(*args) if result else None
        return run

    async def claim(_limit):
        return [{"id": queue.pop(0), "metadata": {}}] if queue else []

    async def process(row):
        if row["id"] == 11:
            started.set()
            await release.wait()
            finished.set()
        return "text", {}, "vision" if broken == "_on_failure" and row["id"] != 11 else None

    monkeypatch.setattr(mw, "POLL_S", 0)
    monkeypatch.setattr(mw, "llm_cooldown_remaining_s", step("llm_cooldown_remaining_s", AsyncMock(return_value=0)))
    monkeypatch.setattr(mw, "_claim_limit", step("_claim_limit", AsyncMock(return_value=1)))
    monkeypatch.setattr(mw, "_claim_batch", step("_claim_batch", claim))
    monkeypatch.setattr(mw, "_process_one", step("_process_one", process))
    monkeypatch.setattr(mw, "_on_success", step("_on_success", None))
    monkeypatch.setattr(mw, "_on_failure", step("_on_failure", AsyncMock(return_value="degraded")))
    monkeypatch.setattr(inbox_wake, "wake", step("wake", None))
    for name in ("init_engine", "warm_entity_cache"):
        monkeypatch.setattr(mw, name, AsyncMock())
    worker = asyncio.create_task(mw.main_loop())
    try:
        async with asyncio.timeout(3):
            await started.wait()
            queue.extend((12, 13))
            while failed < 2 and not worker.done():
                await asyncio.sleep(0)
            assert not worker.done(), "the error ended the worker"
            release.set()
            await finished.wait()
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_photo_answer_is_taken_as_soon_as_the_broker_has_it(monkeypatch):
    """Through the real client: the first poll goes at once and holds the request open, nothing sleeps."""
    import httpx
    from vera_shared.llm import broker_client as bc
    from vera_shared.llm import broker_job_calls, broker_jobs, client

    polls, pauses = [], []

    async def submit(*_a, **_kw):
        return {"job_id": 1, "poll_after_s": 5}

    async def get(url, params=None):
        polls.append(params)
        return httpx.Response(200, json={"status": "done", "text": "чек", "provider": "gemini", "model": "m"})

    async def sleep(seconds):
        pauses.append(seconds)

    monkeypatch.setattr(client, "_require_broker", lambda: None)
    monkeypatch.setattr(client, "_circuit_precheck", AsyncMock())
    monkeypatch.setattr(client, "_circuit_reset", AsyncMock())
    monkeypatch.setattr(bc, "prepare_payload", AsyncMock(return_value={"labels": {"prompt_version": "1"}}))
    monkeypatch.setattr(bc, "_submit_job", submit)
    monkeypatch.setattr(bc, "_client", AsyncMock(return_value=AsyncMock(get=get)))
    monkeypatch.setattr(broker_job_calls, "_log_usage", AsyncMock())
    monkeypatch.setattr(broker_jobs.asyncio, "sleep", sleep)
    assert await rec._recognize_photo("b64", "image/jpeg") == "чек"
    assert polls == [{"wait": broker_jobs.LONG_POLL_S}]
    assert sum(pauses) == 0


@pytest.mark.asyncio
async def test_sigterm_lets_rows_finish_and_gives_back_the_rest(monkeypatch):
    """Row 1 is answered within the grace, row 2 is stuck, row 3 waits for the next worker."""
    import asyncio
    import signal

    queue, started, done, released = [1, 2, 3], [], [], []
    answer = asyncio.Event()

    async def claim(_limit, *, voice_only):
        return [{"id": queue.pop(0), "metadata": {}}] if queue else []

    async def process(row):
        started.append(row["id"])
        await (answer if row["id"] == 1 else asyncio.Event()).wait()
        return "text", {}, None

    async def success(ident, *_):
        done.append(ident)

    async def release(row):
        released.append(row["id"])
        raise RuntimeError("db")   # a failed release must not break the stop

    monkeypatch.setattr(mw, "STOP_GRACE_S", 0.3)
    monkeypatch.setattr(mw, "llm_cooldown_remaining_s", AsyncMock(return_value=0))
    monkeypatch.setattr(mw, "_claim_limit", AsyncMock(return_value=1))
    monkeypatch.setattr(mw, "_claim_batch", claim)
    monkeypatch.setattr(mw, "_process_one", process)
    monkeypatch.setattr(mw, "_on_success", success)
    monkeypatch.setattr(mw, "_release", release)
    for name in ("init_engine", "warm_entity_cache", "try_wake"):
        monkeypatch.setattr(mw, name, AsyncMock())
    worker = asyncio.create_task(mw.main_loop())
    try:
        async with asyncio.timeout(3):
            while len(started) < 2:
                await asyncio.sleep(0)
            signal.raise_signal(signal.SIGTERM)
            await asyncio.sleep(0.05)
            signal.raise_signal(signal.SIGTERM)   # the second one does not shorten the grace
            await asyncio.sleep(0.05)
            assert not worker.done() and not released
            answer.set()
            await worker
    finally:
        worker.cancel()
        asyncio.get_running_loop().remove_signal_handler(signal.SIGTERM)
    assert (done, released, queue) == ([1], [2], [3])


@pytest.mark.asyncio
async def test_submitted_job_is_noted_before_the_first_poll(monkeypatch):
    from vera_shared.llm import broker_client as bc
    from vera_shared.llm import client

    order = []

    async def keep(row, job_id):
        order.append(("kept", row["id"], job_id))

    async def poll(*_a, **_kw):
        order.append("poll")
        return "чек", {}

    monkeypatch.setattr(rec, "_download", AsyncMock(return_value=(b"img", "image/jpeg", None)))
    monkeypatch.setattr(rec, "_keep_job", keep)
    monkeypatch.setattr(client, "_require_broker", lambda: None)
    monkeypatch.setattr(client, "_circuit_precheck", AsyncMock())
    monkeypatch.setattr(client, "_circuit_reset", AsyncMock())
    monkeypatch.setattr(bc, "prepare_payload", AsyncMock(return_value={"labels": {"prompt_version": "1"}}))
    submit = AsyncMock(return_value={"job_id": 77})
    monkeypatch.setattr(bc, "_submit_job", submit)
    monkeypatch.setattr(bc, "_client", AsyncMock())
    monkeypatch.setattr(bc, "_poll_job", poll)
    _, _, err = await rec._process_one(
        {"id": 5, "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "photo"}})
    assert err is None and order == [("kept", 5, 77), "poll"]
    assert submit.await_args.kwargs == {"idempotency_key": "key-1"}


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted,cause,carry", [
    (False, None, {"media_job_id": 7, "media_submit_key": "key-1"}),
    (True, None, {"media_job_id": 77, "media_submit_key": "key-1"}),
    (True, "errored", {}), (True, "cancelled", {}), (True, "empty", {})])
async def test_only_a_job_known_to_be_over_gets_a_new_key(monkeypatch, accepted, cause, carry):
    from vera_shared.llm import broker_errors as be
    from vera_shared.llm.client import LLMCallFailed

    async def chat(*_a, on_submitted, **_kw):
        if accepted:
            await on_submitted(77, "1")
        if cause == "empty":
            return " ", {}
        reason = {None: be.BrokerCallFailed("broker poll 403"), "errored": be.BrokerJobErrored(77, "x"),
                  "cancelled": be.BrokerJobCancelled(77)}[cause]
        raise LLMCallFailed("broker") from reason

    monkeypatch.setattr(rec, "_download", AsyncMock(return_value=(b"img", "image/jpeg", None)))
    monkeypatch.setattr(rec, "chat_async", chat)
    _, got, err = await rec._process_one(
        {"id": 5, "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "photo", "media_job_id": 7}})
    assert err and got == carry


@pytest.mark.asyncio
async def test_failed_download_keeps_the_broker_job(monkeypatch):
    notes = {"media_job_id": 7, "media_submit_key": "key-1"}
    monkeypatch.setattr(rec, "_download", AsyncMock(return_value=(None, None, "timeout")))
    _, carry, err = await rec._process_one(
        {"id": 5, "metadata": {"chat_id": 1, "msg_id": 2, "media_kind": "photo", **notes}})
    assert err and carry == notes


@pytest.mark.asyncio
async def test_unsaved_job_id_does_not_break_the_recognition(monkeypatch):
    def broken():
        raise RuntimeError("db")

    monkeypatch.setattr(repo, "get_session", broken)
    await repo._keep_job({"id": 5, "metadata": {}}, 77)


# --- lease renewal, cut off attempts, upkeep of the queue ---


@pytest.fixture
def one_row(monkeypatch):
    row = {"id": 5, "metadata": {"media_lease_id": "mine"}}
    monkeypatch.setattr(mw, "RENEW_S", 0.01)
    monkeypatch.setattr(mw, "llm_cooldown_remaining_s", AsyncMock(return_value=0))
    monkeypatch.setattr(mw, "_claim_limit", AsyncMock(return_value=1))
    monkeypatch.setattr(mw, "_claim_batch", AsyncMock(return_value=[row]))
    return row


@pytest.mark.asyncio
async def test_lease_is_renewed_while_the_row_is_in_work(monkeypatch, one_row):
    import asyncio

    renewed, enough = [], asyncio.Event()

    async def renew(row):
        renewed.append(row)
        if len(renewed) == 1:
            raise RuntimeError("db")   # one failed renewal must not be the last one
        if len(renewed) == 3:
            enough.set()

    async def handle(_row):
        await asyncio.wait_for(enough.wait(), 3)

    monkeypatch.setattr(mw, "_renew", renew)
    monkeypatch.setattr(mw, "_handle_row", handle)
    assert await mw._turn() == 0
    assert renewed == [one_row] * 3
    await asyncio.sleep(0.05)
    assert len(renewed) == 3, "a finished row is still held"


@pytest.mark.asyncio
async def test_renewal_ends_when_the_lease_is_lost(monkeypatch, one_row):
    import asyncio

    monkeypatch.setattr(mw, "_renew", renew := AsyncMock(side_effect=repo.LeaseLost("5")))
    monkeypatch.setattr(mw, "_handle_row", lambda _row: asyncio.sleep(0.1))
    assert await mw._turn() == 0
    assert renew.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("rowcount", [0, 1])
async def test_renew_checks_the_owner(monkeypatch, rowcount):
    sess = _FakeSession(rowcount)
    monkeypatch.setattr(repo, "get_session", lambda: sess)
    row = {"id": 5, "metadata": {"media_lease_id": "mine"}}
    if rowcount:
        await repo._renew(row)
    else:
        with pytest.raises(repo.LeaseLost):
            await repo._renew(row)
    sql, params = sess.calls[0]
    assert "metadata->>'media_lease_id' = :lease" in sql and params == {"id": 5, "lease": "mine"}


@pytest.mark.asyncio
@pytest.mark.parametrize("spent,action", [(0, "retry#1 in 2m"), (1, "retry#2 in 15m"), (2, "degraded")])
async def test_a_cut_off_attempt_is_spent_without_a_new_call(monkeypatch, spent, action):
    """The worker died with the row. The limit is the same as for failures, and the broker job stays known."""
    import json

    notes = {"media_job_id": 7, "media_submit_key": "key-1"}
    sess = _FakeSession()
    monkeypatch.setattr(repo, "get_session", lambda: sess)
    monkeypatch.setattr(mw, "_process_one", process := AsyncMock())
    monkeypatch.setattr(mw, "try_wake", wake := AsyncMock())
    monkeypatch.setattr(mw.log, "warning", said := MagicMock())
    await mw._handle_row({"id": 5, "died": True, "metadata": {
        "media_lease_id": "new", "media_retry_count": spent, **notes}})
    process.assert_not_awaited()
    [(_, params)] = sess.calls
    assert params["lease"] == "new" and "cut off" in params["err"]
    assert json.loads(params.get("kept") or params["carry"]) == notes
    assert said.call_args.args[-1] == action
    assert wake.await_count == (action == "degraded")
    if action == "degraded":
        assert params["perm"] == "false"
    else:
        assert params["cnt"] == spent + 1


@pytest.mark.asyncio
async def test_failed_write_does_not_put_the_text_into_the_log(monkeypatch, caplog):
    monkeypatch.setattr(mw, "_process_one", AsyncMock(return_value=("secret words", {}, None)))
    monkeypatch.setattr(mw, "_on_success", AsyncMock(side_effect=RuntimeError("[parameters: secret words]")))
    await mw._handle_row({"id": 5, "metadata": {}})
    assert "finalize event 5 failed" in caplog.text and "secret" not in caplog.text


@pytest.mark.asyncio
async def test_worker_looks_after_the_queue_until_the_stop(monkeypatch, upkeep):
    import asyncio

    stop = asyncio.Event()

    async def run(**kwargs):
        assert kwargs == {"only_if_due": True}
        if upkeep.await_count == 1:
            raise RuntimeError("db")   # the next check comes all the same
        stop.set()

    upkeep.side_effect = run
    monkeypatch.setattr(mw, "REQUEUE_CHECK_S", 0)
    await asyncio.wait_for(mw._upkeep(stop), 3)
    assert upkeep.await_count == 2


@pytest.mark.asyncio
async def test_lost_vision_response_reuses_original_submit_key():
    sess = _FakeSession()
    with patch.object(repo, "get_session", lambda: sess):
        action = await repo._on_failure(43, {}, "vision: HTTP 502", {"media_submit_key": "key-1"})
    assert "retry#1" in action
    assert sess.calls[0][1]["carry"] == '{"media_submit_key": "key-1"}'
