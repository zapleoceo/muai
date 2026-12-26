# media-worker

Recognizes photo (vision) and voice/audio (whisper) for events with
`triage_status='media_pending'`.

Code layout (one responsibility per file):
- `recognize.py` — download, vision + whisper via broker, entity-cache
  warm-up (`warm_entity_cache`)
- `repository.py` — claim/lease, success/failure bookkeeping, retry policy
- `__main__.py` — the poll loop gluing the two, lease renewal, periodic upkeep of the queue
- `vera_shared/media_requeue.py` — that upkeep, shared with `scripts/media_requeue.py`

**WhatsApp (26.12.2026).** Картинки личных чатов WhatsApp идут через ту же очередь: их ставит доливка
(`media_requeue.top_up`) раз в три часа, и новые, и несостоявшиеся. Файл отдаёт ingestor-whatsapp через сокет `WA_SOCKET`: 410 — ключей
нет, 404 — WhatsApp файл больше не отдаёт (403, 404 или 410), оба окончательны; 502 — сбой, попытка повторится. WhatsApp удаляет
файлы примерно через 2–4 недели. Включает доливку время в `app_control.media_whatsapp_since` (ISO, UTC): пусто — новых картинок
WhatsApp в очередь не ставит, уже стоящие дочитываются. Что пришло раньше этого времени, то старое: за него не больше
3 $ (`old_allowance` в `vera_shared/media_whatsapp.py`), стоящие в очереди считаются по худшей цене. Время потом не менять, иначе сдвинется граница старых. Картинки групп и аудио WhatsApp в очередь не попадают.
Документы читает отдельный прогон `media_worker.wa_media_run` (`event-money.md`), прочитанное очередью
(`media_text`) он пропускает. `wa_media_run --vision` одновременно с доливкой не запускать: картинка,
которую уже взяли оба, оплачивается дважды.

## Flow

1. ingestor-telegram saves a photo/voice/audio message with placeholder text
   (e.g. `[voice: 12s]`) and `triage_status='media_pending'` plus
   `metadata.media_kind`, `chat_id`, `msg_id`.
2. On startup the worker calls ingestor-telegram `POST /tools/list_dialogs`
   (`warm_entity_cache`, up to 30 tries × 10s): a fresh Telethon session
   resolves rare peers only after seeing them once — without the warm-up,
   `/media/download` on such peers fails with "Could not find the input
   entity". Best-effort: the worker starts either way.
3. media-worker polls pending events (every 3s, one row per free lane), **voice/audio
   first, then newest** (`ORDER BY (media_kind IN ('voice','audio')) DESC,
   id DESC`). Speech goes through the fast, cheap whisper pool and is the
   most valuable content, so a free lane takes it before any photo;
   within each class, live media (highest id) is claimed ahead of re-processed
   backlog (lower id), so a bulk requeue of old recognition failures can't
   starve fresh incoming messages — see "Re-recognising the backlog" below.
   While the **vision** circuit is open (budget cap / no provider), the loop
   claims `voice_only=True` — photos wait for vision to recover, but voice/audio
   keep transcribing through the separate whisper pool (which isn't capped), so
   a vision cap no longer stalls speech. An idle lane polls every `MEDIA_POLL_S`
   during the cooldown too: until 2026-12-24 it slept up to 60 s of it, and a
   voice message received meanwhile waited. This covers only the wait for a free
   lane's next poll: two slow rows can still hold both lanes (step 4), and with a
   `backfill_max_per_hour` cap a spent minute budget holds voice as well. With such
   a cap every idle poll reserves one unit of the budget shared with triage,
   in a cooldown as at any other time. `_claim_batch`
   does the claim as ONE atomic `UPDATE ... FOR UPDATE SKIP LOCKED ...
   RETURNING` that stamps the selected rows with a lease: its end
   (`media_next_retry_at`, `MEDIA_LEASE_MIN` = 5 minutes ahead) and its owner
   (`media_lease_id`, new for every claim) — a plain `SELECT ... FOR UPDATE` in its own transaction
   released the lock the moment the `SELECT` closed, before the row was
   actually processed, so a second worker instance (or the next poll
   tick, if finalize crashed) could re-claim and double-process the same
   event.
4. Rows are processed in `MEDIA_BATCH` **lanes** (`_lane`). A lane claims its next
   row as soon as it has finished the previous one and never waits for its
   neighbour. Until 2026-12-24 two rows were claimed together, and the next claim
   waited for the slower one: on 2026-12-23 one photo ran into the 900 s ceiling,
   and three voices received meanwhile were claimed after 635, 803 and 877 s. The
   dispatcher waits for the text, so that wait makes the input late. That photo
   was slow on the broker's local model, which is gone since AIbroker #327
   (2026-12-23). Two slow rows can still hold both lanes.
   `_handle_row` swallows its own exceptions so one bad row cannot sink its
   neighbours and leave them claimed until the lease expires.
   **`MEDIA_BATCH` is the concurrency limit**: two lanes, not three, for two reasons:
   *memory* — the per-photo peak (raw 25 + b64 33 + data-URI in the JSON 33 +
   httpx body 33 ≈ 124 MB at the 25 MB download cap) is simultaneous, so
   `BATCH × 124 + 50 MB runtime` must fit `mem_limit` (2 × 124 + 50 = 298 MB
   under 384m; three would be 422 MB, over it — asserted by
   `test_batch_fits_the_container_memory_ceiling`); and *pressure* — free cloud
   keys answered 429 even under one-at-a-time submission. The lease does not
   depend on the number of lanes.
   **The lease is short and renewed.** While a row is in work, `_renewed` moves the end of its
   lease every `RENEW_S` = 60 s (`_renew`), however long the photo waits. A failed renewal is
   repeated a minute later. The owner stays the same, and every write (`_on_success`,
   `_on_failure`, `_note`, `_release`, `_renew`) checks it, so a worker that lost the row changes nothing.
   **A death spends an attempt.** A finished, failed or released row has no `media_lease_id`. An expired
   lease that still has one belongs to an attempt that was cut off: SIGKILL, out of memory, power, or a result that
   the database did not take. The next claim gets the row with `died`, calls no model and records a failed attempt: the same pauses
   and the same limit of three as for any failure, `triage_error` says "the attempt was cut off", the
   last one degrades the row with `media_recognition='failed'` and wakes the dispatcher. The row is taken again
   about 7 minutes after the first death (the lease and the 2-minute pause); until 2026-12-26 it was 50 minutes, without a limit.
   **A stop gives the rows back.** On SIGTERM (every deploy) `main_loop` claims nothing
   more and waits up to `STOP_GRACE_S` = 5.5 s for the rows in work: Docker kills after 10 s,
   the rest is left for the release. Then the lanes are cancelled and `_release` drops the
   lease, so the next worker takes the rows right after its start. The release has `STOP_RELEASE_S` = 2 s:
   a row locked by somebody else, or a silent database, keeps its lease instead of holding the stop past 10 s, and such a row counts as cut off. Otherwise no attempt is spent, a second
   SIGTERM changes nothing. A claim that is already running is finished first (`_claim`): cancelled
   during its commit, it kept the lease in 81 of 1000 stops. Until 2026-12-24 the process, being
   PID 1, ignored SIGTERM and was killed with the lease on: on 17–21.12.2026 five photos
   without a failed attempt were claimed 3001–3011 s after arrival, which is one lease.
   **An interrupted photo is not paid for twice.** `_submit_key` writes `metadata.media_submit_key`
   before the submit and sends it as the broker's `Idempotency-Key`; `_keep_job` writes
   `media_job_id` as soon as the job is accepted. The next worker polls the noted job, or, when the
   answer to the submit was lost, submits with the same key and gets the same job. A new job
   is made only when the broker no longer has the old one, the old one failed or was cancelled, or the prompt or
   route changed in between. While the outcome is unknown (a lost answer, a failed poll), both notes go to the
   next attempt; only a job that is over without a text (`PhotoJobEnded`) drops them, so the retry gets a new one.
   A cut off attempt keeps them too, even when it was the last one: the refill then takes the answer of the same job.
   Both notes need the own lease: a worker that lost it (`LeaseLost`) submits nothing and writes no result.
   Voice is recognised in one synchronous call without a job: an unfinished one is recognised again.
5. For each: POST to ingestor-telegram `/media/download` → bytes + mime.
   That endpoint downloads through `ingestor_telegram.media_download.
   download_capped()`, which enforces the 25 MB cap **before** any bytes
   move (via `msg.file.size` from message metadata, raising `MediaTooLarge`)
   and bounds the transfer with a 55 s timeout (`MediaDownloadTimeout`).
   Before this (2026-07-19) the file was buffered whole into RAM and the
   size checked afterward — a large Telegram audio (podcasts run to
   hundreds of MB, the format allows up to 2 GB) OOM-killed the ingestor,
   and because media-worker gives up after 60 s the server-side download
   was left orphaned, buffering into memory nothing was reading. Oversize
   / timeout now come back as errors classified **permanent** by
   `_is_permanent`, so the event degrades immediately instead of burning
   three pointless retries.
6. Photo → **broker `POST /v1/chat?capability=vision`** with OpenAI-style
   multimodal content (`text` block + `image_url` data-URI) and an
   OCR/caption prompt (Russian, 1-3 sentences + verbatim text under
   `Текст:` if readable). The broker picks a vision key: free cloud
   keys first (gemini, then the other pools), a paid key only on the final retry
   (AIbroker #327) — no provider keys live in media-worker.
   The poll deadline for one photo is `MEDIA_VISION_DEADLINE_S`
   (default 900 s), not the client-wide 120 s: while the free keys are busy, the
   job waits in the broker's queue, and an abandoned job is worse than a slow one:
   the work is lost and the photo burns a retry. The value was measured in
   September 2026 for the broker's local model (median 120–180 s, 57 jobs a day
   over the earlier 420 s ceiling). That model was removed on 2026-12-23
   (AIbroker #327), and the ceiling has not been measured again since.
   The answer is taken with `long_poll=True` ([`llm-broker.md`](llm-broker.md)). Until
   2026-12-24 the worker slept between polls, and a ready text lay at the broker: over
   16 photos of that day the model took 2.7 s (median), while claim to text took 5.7 s
   longer than the model (p90 8.4 s): the download and the sleeps.
   And even past 900 s the job is no longer lost: the deadline surfaces as
   `LLMJobPending(job_id)`, `_process_one` hands the id back as
   `carry_meta={"media_job_id": …}`, `_on_failure` persists it on the retry
   path, and the next attempt calls `_recognize_photo(resume_job_id=…)` —
   which polls the *same* broker job instead of resubmitting the image
   (`chat_async(resume_job_id=)`, see [`llm-broker.md`](llm-broker.md)).
   `_on_success` strips both notes, and so does the last failed attempt; only a cut off one
   leaves them for the refill (step 4). Measured 2026-09-12: three
   jobs waited 1 500 s in the broker's queue, were abandoned at 900 s and
   recomputed from scratch on retry.
   The lease does not have to cover this wait: it is renewed. It has to cover a whole voice
   (download up to 60 s, answer up to 120 s), because a voice has no job id, and a second call beside
   the first would be paid again if the database took no renewals
   (`test_lease_is_short_and_outlives_a_voice_without_renewals`).
7. Voice/audio → **broker `POST /v1/transcribe`** (multipart upload).
   Whisper is hosted broker-side since 2026-07-18 (the local `asr-local`
   experiment was removed the same day — the backlog of ~3.3k failed
   voices had been cleared by a one-off local faster-whisper run,
   `media_recognition=ok_local`). Empty transcription (silence) becomes
   `(тишина/неразборчиво)`.
8. On success: append `\n--- recognized photo ---\n<text>` (or
   `voice transcription` / `audio transcription`) to `content_text`,
   set `triage_status='pending'` so normal triage takes over. For
   voice/audio the source is recorded in
   `metadata.media_recognition='ok_broker'`. Finalize SQL guards on
   `triage_status='media_pending'` and on the own lease, for success and failure: a worker
   that outlived its lease changes nothing, wakes nobody and leaves the row to its new holder.
9. After a final result (text or degrade, not a retry) `try_wake()` from
   `vera_shared.inbox.wake` makes the waiting inbox job due at once, so the
   dispatcher judges the photo by its text. A failed wake-up only logs a warning:
   the job keeps its own check time. See [server-dispatcher.md](server-dispatcher.md).

## Retry + degrade (no more queue stalls)

Recognition failures used to keep the event in `media_pending`; because
the claim is `ORDER BY id`, the same first-N events looped forever while
the rest of the queue (87k events at peak) never advanced.

Now each failure is tracked in metadata:
- `metadata.media_retry_count` — incremented per attempt, a cut off one included
- `metadata.media_next_retry_at` — claim skips events whose window hasn't
  elapsed (backoff 2m, 15m, 60m), so the queue advances past failures

Outcomes:
| Kind | Result |
|---|---|
| Success | append recognized text, `triage_status='pending'` |
| Transient fail (broker 5xx/429, network) | `media_pending` + backoff, up to 3 tries |
| Permanent (4xx scope/bad-req, 413 oversize, empty text) | **degrade now** |
| After 3 transient tries | **degrade** |

**Degrade** = keep the placeholder (`[photo]`/`[voice: Ns]`), set
`triage_status='pending'` + `metadata.media_recognition='failed'`. The
event still enters the brain — recognition is best-effort, media is never
lost. When keys are added later, re-seed degraded events if desired.

## Env

- `INTERNAL_SECRET` — required, used to call ingestor-telegram
- `TELEGRAM_TOOLS_URL` — default `http://ingestor-telegram:8000`
- `BROKER_URL` — broker base, e.g. `https://aib.zapleo.com`
- `BROKER_PROJECT_KEY` — `aib_prj_…`; project must hold `llm:vision` +
  `llm:audio` scopes (set on the `vera` project)
- `MEDIA_POLL_S` (default 3), `MEDIA_BATCH` (default 2, lanes)
- `MEDIA_VISION_DEADLINE_S` (default 900) — per-photo broker poll ceiling
- `MEDIA_LEASE_MIN` (default 5) — claim lease, renewed every minute; must cover a voice (3 minutes)
- `VERA_MEDIA_QUEUE_TARGET` (default 800) — up to how many rows the upkeep fills the queue

No provider keys here — vision/whisper keys live in the broker. Whisper
audio is capped at 25 MB (mirrors the broker's limit); larger files degrade.

## Cost

Goes through the broker's free-first chains:
- Vision: free keys first (gemini, then the other pools), a paid key only on the final retry
- Whisper: broker-hosted whisper → provider fallback (см. конфиг брокера)

## Media kinds

| Kind | Recognized? | How |
|---|---|---|
| photo / image (личка) | ✅ | vision |
| photo / image (группа, владелец в ней пишет) | ✅ | vision |
| photo / image (группа, владелец молчит) | ❌ | заглушка `[photo]`, причина `no_participation` |
| photo / image (вещательный канал) | ❌ | заглушка `[photo]`, причина `channel` |
| sticker | ❌ | заглушка `[sticker: <emoji>]`, причина `kind` |
| voice / audio | ✅ | whisper у брокера — отдельный дешёвый пул, работает везде |
| video / video_note / document | ❌ | причина `kind` |

Решение принимает одна чистая функция —
`media_policy.media_skip_reason(media_kind, chat_kind, own_messages=…,
min_own_messages=…)`; `should_recognize_media` — та же проверка одним булевым
ответом. Данные для неё приносит `chat_activity.own_message_count(chat_id)`
(кэш на час, `forget()` сбрасывает), порог — `chat_activity.min_own_messages()`,
то есть настройка `media_min_own_messages`, а не константа в коде. Тип чата
даёт `media_policy.classify_chat_kind(chat_type, is_megagroup)`: супергруппа
приходит от Telethon как Channel, и без второго аргумента её приняли бы за
вещательный канал.

Отфильтрованное всё равно попадает в мозг: событие сохраняется с заглушкой,
причина пишется в `media_skip_reason`, а признак участия — в
`owner_participates` (его же читает `should_extract_relations` из `graph/rel_policy.py`, чтобы не
строить граф связей по чужой публичной болтовне).

### Почему участие, а не список названий (2026-08-27)

С 2026-07-29 группы фильтровались денилистом по началу названия чата. Он
оказался и неверным, и дорогим в поддержке:

- **не поймал главного.** «Быть Или» — публичный канал (3 650 сообщений от
  одного автора) плюс его группа-обсуждение (27 748 сообщений от 1 792
  авторов). Владелец не написал там ни одного сообщения, а фото оттуда
  занимали 196 мест в очереди — четверть всей очереди. Фильтр каналов их не
  ловил: группа-обсуждение это megagroup, то есть `chat_kind == "group"`.
- **жил в трёх копиях**: список в Python, он же условиями SQL в кроне доливки,
  и третий в тестах. Комментарий «держать в синхроне» — признак, что
  синхронизировать нечего.

Замер очереди 2026-08-27 (782 фото): 65% из чатов, где владелец писал; **33%
из чатов, где он не написал ни разу**; 2% где почти не писал. Порог участия
по умолчанию — 5 своих сообщений: «Кайфушники Нячанга» (3 своих из 1735 при
235 авторах) отсекается, «Jakarta sales» (16), «BEER AI Нячанг» (17) и
«JAKARTA <> MARKETING HQ TEAM» (30) проходят.

Порог — настройка в дашборде, 0 означает «распознавать фото из всех групп».

### Два пути загрузки, одна политика

До 2026-08-27 `backfill.py` политику вообще не применял: своя захардкоженная
логика (любое фото → распознавать, статичный webp-стикер → в vision, хотя
политика говорит «стикеры никогда») и ни одного `chat_kind` в метаданных.
Отсюда 679 записей в очереди, про которые нельзя было сказать, из канала они
или из лички. Теперь оба пути — живой юзербот и бэкфилл — зовут одну функцию.

## Re-recognising the backlog

When recognition fails, the event **still lands in the brain** — `_on_failure`
degrades it to `triage_status='pending'` keeping the placeholder
(`[photo]`/`[voice: Ns]`) + metadata, and normal triage embeds/entity-extracts
it. Only the *recognised text* is missing; the message is never lost.

History left a large pile of such degradations (audited 2026-07-19): ~87.7k
events with `metadata.media_recognition='failed'`, ~79.5k of them recoverable
— they failed on transient capacity errors (`vision 503 no provider`,
`whisper 503`, `GEMINI_API_KEY not set`, transient 502s), which are now fixed
by the LLM circuit breaker + broker-hosted whisper. The unrecoverable tail
(~8.1k) is `Could not find the input entity` (peer not in session cache),
`message not found` (deleted), and `too large`.

Разгребает это `vera_shared.media_requeue` — той же политикой, что и загрузка.
Ручной SQL ниже оставлен как справка о том, что считается восстановимым
провалом; сам проход делает три шага и замер (уборка `sweep`, пересмотр
`revisit`, доливка `top_up`):

```sql
UPDATE events e SET
  triage_status='media_pending', triage_error=NULL,
  metadata = (e.metadata - 'media_recognition' - 'media_retry_count' - 'media_next_retry_at')
WHERE e.metadata->>'media_recognition'='failed' AND e.triage_status='done'
  AND COALESCE(e.metadata->>'media_permanent','false') <> 'true';
```

**Почему признак живёт в метаданных, а не в `triage_error` (02.09.2026).**
Раньше фильтр стоял на `triage_error LIKE`, и он не работал ни дня.
Деградированное событие уходит в обычный триаж, а тот на успехе ставит
`triage_error = NULL` ([`brain_triage/worker.py`](../services/brain-triage/src/brain_triage/worker.py)).
К моменту доливки признака уже не было, фильтр видел пустую строку и
пропускал всё. Замер за 12 часов: **468 событий**, файлов которых физически
нет (сообщение удалено, пир не резолвится), брались по три попытки каждые три
часа — бесконечно, съедая около четверти пропускной способности воркера.
Теперь `_on_failure` пишет `metadata.media_permanent` по предикату
`_is_permanent`, а метаданные триаж не трогает. Предикат один на оба
решения — «сдаваться ли сразу» и «возвращать ли потом» — и с 12.09.2026
включает ошибки скачивания (`Could not find the input entity`, `message
not found`, `no media on this message`, `download returned None`). До этого
они намеренно ретраились («разовая осечка Telethon мыслима»): замер за 4
часа после доливки дал 307 попыток и ноль успехов — три круга на каждое
такое фото это чистый простой очереди. Исключение — `Could not find the
input entity`: на холодном кэше Telethon (воркер стартовал, а ингестор ещё
грузился, `warm_entity_cache` best-effort и сдаётся через 5 минут) она
выглядит так же, как на удалённом сообщении, поэтому получает ровно одну
повторную попытку через 2 минуты и только потом становится permanent
(`_is_cold_cache`). Легаси-провалы, у которых текст
ошибки ещё сохранился, помечены одним UPDATE (5 143 строки); 720 без текста
получат ровно один проход и будут помечены на нём.

**Причина сбоя (26.12.2026).** `triage_error` стирает разбор, поэтому `_on_failure` пишет в метаданные
`media_failure_code` и `media_failed_at` (UTC): код последней неудачной попытки из постоянного набора
(`failure_code`: `vision_http_503`, `download_message_gone`, `interrupted`), без текста ошибки. Успешное
распознавание убирает оба поля. У сбоев до этой правки их нет.

**Код ответа читается смыслом, а не написанием (17.09.2026).** Список
маркеров держал литералы `http 400`/`http 401`/`http 403`/`http 404`/`http
413`, но брокер отвечает в другом формате — `broker 400: {"detail":…}`
([`shared/vera_shared/llm/broker_client.py`](../shared/vera_shared/llm/broker_client.py)),
а ещё есть `broker poll 502:` и `broker whisper HTTP 413:`. Подстрока не
совпадала, `_is_permanent` возвращала False, событие деградировало как
**временный** провал, `media_permanent` оставался `false` — и `top_up`
возвращал его в очередь каждые три часа. Замер за 48 часов: 4 события, 115
срабатываний `broker 400`, 1 `broker 413`, 39 деградаций. Типичный текст:
`broker 400: … inline image #1 is an MP4/MOV video container — the declared
image/jpeg cannot be decoded by any vision provider`. Теперь `_is_permanent`
дополнительно достаёт трёхзначный код регуляркой `_STATUS_RE` (слово-маркер →
код ВПЛОТНУЮ за ним, через пробел/двоеточие), и постоянным считается **4xx
кроме 429**: 4xx — это плохой запрос, повтор его не исправит; 429 — темп, а не
запрос; 5xx (включая 503 «no provider», где ключи выходят из кулдауна за
минуты) остаются временными. Четвёртый формат записи кода поймается тем же
правилом.

Зазор между маркером и кодом намеренно узкий. Широкий («любые не-цифры в
пределах 20 символов») цеплял число из ТЕЛА сообщения: `whisper: file is 413
seconds long` — обычный длинный войс — читался как HTTP 413 и уезжал в
`media_permanent` навсегда. Во всех четырёх реальных форматах код стоит
вплотную к маркеру, в тексте сообщения — никогда; на это есть тест
`test_number_from_the_message_body_is_not_a_status_code`.

**Уже застрявшие события чинятся сами, отдельного UPDATE нет.** У четырёх
событий из замера `media_permanent` остался `false` — то есть они не
похоронены. `media_requeue.top_up` берёт ровно такие строки: `media_recognition
= 'failed'`, `triage_status = 'done'`, `media_permanent <> 'true'`, не канал и
проходящие политику участия владельца (`vera_shared/media_requeue.py`). Именно
этот цикл и гонял их по кругу все 48 часов замера, так что подхват доказан
самим багом. На ближайшем проходе они пойдут в работу, получат ту же ошибку и
деградируют уже правильно — как постоянные.

Проверка 17.09.2026 перед мерджем: строк с `media_recognition = 'failed'`,
`media_permanent <> 'true'` и кодом брокера в тексте ошибки на проде **ноль** —
цикл успел прокрутить их ещё раз. Всего в восстановимом состоянии 2 950 строк
(против 7 942 уже помеченных постоянными), все с `triage_status = 'done'`.
Ручной бэкфилл дал бы тот же результат на три часа раньше и поэтому не
делался.

The bottleneck is **vision-pool capacity** — free-tier vision clears only
~130 photos/day, so the 72k photo tail drains over months. This is safe and
non-disruptive because of the claim order (step 3): voice/audio drain first
through the fast whisper pool (~5.3k clear in days), live media always jumps
the queue within its class, the photo backlog chips away on spare vision
capacity, the circuit breaker paces it under the daily budget cap, and every
download is size-capped (no OOM). Раз в 3 часа (`EVERY`) `media_requeue.run` держит
очередь на ~800 (`VERA_MEDIA_QUEUE_TARGET`):

1. `sweep` — выкидывает из очереди то, что политика больше не пропускает
   (каналы, стикеры, группы без участия). Событие остаётся в мозге с
   заглушкой, освобождается место в дефицитной очереди.
2. `revisit` — возвращает пропущенное по `no_participation`, если владелец в
   этом чате уже пишет: решение принимается по данным, а данные меняются.
3. `top_up` — доливает из восстановимых провалов, голосовые вперёд, дальше
   свежие фото, и только то, что политика пропускает. Политика стоит уже
   **в SQL** кандидатов (тип чата + участие владельца через тот же предикат,
   что `chat_activity.own_message_count`), а `_verdicts` остаётся
   окончательным судьёй. До 12.09.2026 запрос брал самые свежие провалы без
   разбора, а свежие — почти сплошь из чатов, где владелец не пишет: из
   2 184 кандидатов отсеивалось 2 149, доливалось 11–35 вместо 546, очередь
   стояла на ~250 при цели 800, воркер простаивал — при 8 457 подходящих
   провалах глубже окна.
   **С 23.09.2026 берёт и то, что распознавать не пытались вовсе** —
   `media_recognition` отсутствует, а `media_skip_reason` пуст. До этого
   запрос начинался с `media_recognition = 'failed'`, и непробованное было
   невидимо в принципе: очередь стояла на нуле, доливка добирала 0, а 499
   подходящих медиа (396 фото, 102 голосовых, 1 аудио) лежали месяцами. Пустой
   `media_skip_reason` обязателен: уборка (шаг 1) метит выкинутое именно им,
   и без условия доливка тянула бы выкинутое обратно тем же проходом. Вид
   медиа в SQL берётся из `media_policy.RECOGNIZED_MEDIA_KINDS`, а не
   перечисляется заново: иначе стикеры и документы без метки забили бы окно.
   Это не теоретически: среди непробованного было ещё 1 166 записей видов,
   которые не распознаются вовсе (кружки `video_note` 754, опросы 225,
   геометки 148, контакты), — ручной подсчёт, отсекавший лишь четыре вида,
   сначала и дал завышенные 1 665 вместо настоящих 499.
   Успех у фото теперь тоже помечается `media_recognition=ok_broker` (раньше
   только у голосовых): по этой метке `top_up` отличает провал от
   сделанного, а `measure` считает прогресс. Без неё распознанное фото
   навсегда числилось несделанным — сайт показывал 20 612 при настоящих
   10 517. Исторические 9 130 фото с текстом, но без метки, добиты одним
   UPDATE по маркеру `--- recognized photo ---`.
4. `measure` — считает, сколько медиа политика пропускает ВСЕГО и сколько из
   них ещё не распознано, и кладёт оба числа в `app_control`
   (`media_backlog_total` / `media_backlog_left`). Агрегация идёт по ЧАТУ, а не
   по событию — политика решает по чату, поэтому это сотня строк, а не десятки
   тысяч.

   **Остаток дашборд считает сам, вживую** — `vera_shared.media_backlog`
   (`unrecognized_left`), тем же кодом, каким его считает `measure`, с кэшем на
   30 секунд. Запись прохода осталась запасным вариантом на случай ошибки запроса.
   Раньше страница показывала только запись трёхчасового прогона, и 26.09.2026
   это дало «1 осталось» при пустой очереди: файл распознали, а число ждало
   следующего прохода. Считается только НЕраспознанное — это тысячи строк, под
   которые стоит частичный индекс `ix_events_media_unrecognized`
   (миграция 034); предикат индекса обязан совпадать с запросом в модуле.
   `media_backlog_total` по-прежнему от прохода: полный проход по `events` стоит
   4 секунды, а число меняется медленно.
   **Остаток не включает `media_permanent`** — медиа, которых больше нет в
   Telegram. До 23.09.2026 включал: дашборд показывал 6 511, из них 6 012
   распознать нельзя никогда, и число не могло опуститься ниже ~6 000 —
   при пустой очереди это выглядело как вечный затык.

**Кто запускает.** Сам media-worker: `_upkeep` каждые 10 минут (`REQUEUE_CHECK_S`) проверяет, не настал ли
срок. `scripts/media_requeue.py` — ручной запуск той же функции, срок он не смотрит; `--dry-run`
показывает все четыре шага, ничего не меняя. Два прохода сразу не идут: advisory-замок
`REQUEUE_LOCK_KEY` (`vera_shared.db.advisory.try_advisory_lock`), второй пишет в журнал и выходит. Время
последнего прохода общее (`app_control`, ключ `media_requeue_at`), поэтому службе нужен
полный срок после любого прохода, в том числе ручного, и перезапуск службы новых проходов не добавляет.

На сервере до выпуска 26.12.2026 проход запускал крон (`/usr/local/bin/vera-media-requeue.sh`, 17-я минута
каждого третьего часа, в репозитории его нет). После выпуска эту строку можно снять. Пока она стоит,
вреда нет: крон запускает тот же проход, а служба видит его время и своего не добавляет, так что провалы
возвращаются в очередь не чаще прежнего.

**Очередь — это рабочее окно, а не остаток.** Число в `media_pending`
пилит между ~235 и 800, потому что проход доливает его до цели каждые три
часа. Настоящий остаток — `media_backlog_left` (замер 02.09.2026: 19 101
фото при 442 в окне). Дашборд до этой правки показывал именно размер окна и
подписывал его «В очереди на триаж» — см. [`deploy-ops.md`](deploy-ops.md).

## Защита очереди от повторной обработки

media_requeue при записи повторно проверяет источник (telegram или whatsapp) и исходный статус. Для добавления нужен done, для вывода из очереди нужен media_pending. Занятые строки пропускаются до следующего прохода. Счётчики рабочего запуска учитывают только изменённые строки. Воркер проверяет источник и статус также при сохранении результата и ошибки.
