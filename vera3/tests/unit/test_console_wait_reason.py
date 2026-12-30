"""Почему ждёт карточка доски: основание с сервера, короткий блок и полная причина (docs/office-wait-reason.md)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import test_console_browser as browser
from dashboard.console.pages import STATIC_VERSION
from dashboard.console.queue_view import board_view
from playwright.async_api import expect
from vera_shared.db.models_console import ConsoleStudioItemRow
from vera_shared.db.models_room import RoomTaskRow
from vera_shared.room.owner_actions import pause_by_owner
from vera_shared.timeutil import utc_naive_now

served = browser.served
chromium = browser.chromium
pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
LONG = ("Замер RAM на сервере: пик 7,1 ГБ при сборке, своп 1,2 ГБ, после перезапуска воркеров 5,4 ГБ. "
        "Подробности по каждому процессу ниже.\n"
        "Ждёт: замер Codex после сброса лимита 27.12\n"
        "Проверка: 27.12 после сброса\n" + "Строка отчёта. " * 40)
REPORT_LEAD = "Замер RAM на сервере: пик 7,1 ГБ при сборке."
REPORT = (REPORT_LEAD + " ") * 12
PLAIN_WAIT = "Ожидаем подтверждённый результат внешней проверки. " + "Дополнительные сведения о проверке. " * 12
# Обычный отчёт со строками «Проверка:» и «Разблокирует:», но без «Ждёт:» — меток в нём нет.
STRAY = ("Сборка прошла, тесты зелёные.\nПроверка: pytest 412 passed\nРазблокирует: никто, всё готово\n"
         + "Строка отчёта. " * 20)
# «Ждёт:» есть, но «Проверка:» стоит далеко, в теле отчёта: это не метка ожидания.
# Служебный текст: на лицевой стороне карточки его быть не должно, в раскрытии он целиком.
CODED = {
    "path": "/opt/vera/releases/current", "win": "D:\\Projects\\muai", "file": "обновить queue-view.py",
    "json": '{"state": "waiting", "question": 812}', "list": '["ci", "deploy"]', "pair": '"state": "waiting"',
    "mark": "question=812", "flag": "запуск с --force", "limit": "EXECUTOR_QUOTA",
}
OBSTACLE = "Нет свободного исполнителя"
FAR = "Ждёт: доступ к стенду\nРазблокирует: админ стенда\n\nОтчёт.\nПроверка: линтер чистый"


async def test_server_names_a_wait_without_basis(sqlite_db):
    now = utc_naive_now()
    until = now + timedelta(hours=2)
    async with sqlite_db() as db:
        for key, reason in (("missing", None), ("quota", "executor_quota"), ("stated", "Ждём окно релиза"),
                            ("mixed", "Сброс лимита подписки codex и ответ DOT по CI")):
            db.add(RoomTaskRow(room="main", task_id=key, title=key, created_by="codex", status="open",
                               waiting_until=until, waiting_reason=reason))
        db.add(RoomTaskRow(room="main", task_id="paused", title="paused", created_by="codex", status="in_progress",
                           lease_holder="claude", holder_session="s-1", lease_until=now + timedelta(minutes=15),
                           last_progress_at=now, waiting_until=until))
        db.add(RoomTaskRow(room="main", task_id="plain", title="plain", created_by="codex", status="open"))
    await pause_by_owner(room="main", task_id="paused", reason="Подожди меня")
    board = {item.task_id: item for item in (await board_view(utc_naive_now())).items}
    assert board["missing"].wait_basis == "missing"
    assert board["missing"].attention_reason == "Причина ожидания не указана"
    assert board["quota"].wait_basis == "quota"
    # Сложная причина с лимитом остаётся зависимостью: основание есть.
    assert board["stated"].wait_basis is None and board["mixed"].wait_basis is None
    assert board["paused"].wait_basis is None and board["plain"].wait_basis is None
    assert "wait_basis" not in board["stated"].model_dump()


async def test_written_reason_outlives_its_deadline(sqlite_db):
    now = utc_naive_now()
    past = now - timedelta(hours=1)
    async with sqlite_db() as db:
        for key, reason, live in (("held", "Ждём окно релиза", True), ("free", "Ждём окно релиза", False),
                                  ("bare", None, False),
                                  ("quota", "executor_quota", True), ("empty", None, True)):
            db.add(RoomTaskRow(room="main", task_id=key, title=key, created_by="codex",
                               status="in_progress" if live else "open", waiting_until=past, waiting_reason=reason,
                               **({"lease_holder": "codex", "holder_session": "s-1", "last_progress_at": now,
                                   "lease_until": now + timedelta(minutes=15)} if live else {})))
        for key in ("free", "bare"):
            db.add(ConsoleStudioItemRow(kind="inbox_delivery", id=f"d-{key}", body={
                "room": "main", "task": key, "state": "waiting_executor", "reason": OBSTACLE, "at": now.isoformat()}))
    board = {item.task_id: item for item in (await board_view(now)).items}
    assert all(item.wait_elapsed and item.waiting_until == past for item in board.values())
    assert (board["held"].attention_reason, board["held"].wait_basis) == ("Ждём окно релиза", None)
    # Нынешняя помеха не теряется.
    assert (board["free"].attention_reason, board["free"].wait_obstacle) == ("Ждём окно релиза", OBSTACLE)
    # Без записанной причины помеха остаётся помехой и за причину ожидания не выдаётся.
    assert (board["bare"].attention_reason, board["bare"].wait_obstacle) == (None, OBSTACLE)
    assert board["bare"].wait_basis == "missing" and board["held"].wait_obstacle is None
    assert "wait_obstacle" not in board["held"].model_dump()
    assert (board["quota"].attention_reason, board["quota"].wait_basis) == ("executor_quota", "quota")
    assert (board["empty"].attention_reason, board["empty"].wait_basis) == (None, "missing")


async def test_facts_of_every_kind(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async ({long, report, stray, far, plainWait}) => {
          const {waitFacts, shortReason} = await import('./static/js/views/wait-facts.js');
          const at = '2026-12-27T10:00:00';
          const base = {state: 'waiting', waiting_until: at, wait_elapsed: false};
          const of = (item) => waitFacts({...base, ...item});
          return {
            none: waitFacts({state: 'in_progress'}),
            answered: waitFacts({state: 'answered'}),
            owner: of({owner_signal: 'question', asks_owner: true, attention_reason: 'Какой домен?'}),
            pause: of({owner_signal: 'deferred', state: 'paused', waiting_until: null, attention_reason: 'Подожди меня'}),
            snooze: of({owner_signal: 'deferred', snoozed_until: at, waiting_until: null}),
            pm: of({question_with: 'PM'}),
            agent: of({waits_for: {kind: 'agent', agent: 'dot'}, attention_reason: 'Ждём ответ по ревью'}),
            external: of({board_stage: 'waiting', waits_for: {kind: 'external', agent: 'dot'},
              attention_reason: 'Старое техническое ожидание', wait_elapsed: true,
              next_step: 'Ждёт: первый обычный кадр\\nРазблокирует: появление фото\\nПроверка: при сохранении'}),
            // Open holder-to-agent question can coexist with an older external next_step.
            staleAgentStep: of({board_stage: 'waiting', question_with: null, waits_for: {kind: 'agent', agent: 'dot'},
              next_step: 'Ждёт: первый обычный кадр\\nРазблокирует: появление фото\\nПроверка: при сохранении'}),
            staleCiStep: of({board_stage: 'waiting', waits_for: {kind: 'ci', check: '#1148'},
              next_step: 'Ждёт: первый обычный кадр\\nРазблокирует: появление фото\\nПроверка: при сохранении'}),
            externalUnmarked: of({waits_for: {kind: 'external', agent: 'dot'}, attention_reason: 'Появление обычного кадра'}),
            task: of({waits_for: {kind: 'task', task_id: 'T-42', task_room: 'main', task_number: 902,
                                 task_title: 'Проверка данных', task_status: 'blocked'}}),
            hidden: of({waits_for: {kind: 'task'}}),
            decision: of({waits_for: {kind: 'owner'}, attention_reason: 'выбор тарифа'}),
            time: of({waits_for: {kind: 'time'}, attention_reason: 'Ждём окно релиза'}),
            missing: of({attention_reason: 'Причина ожидания не указана', wait_basis: 'missing'}),
            quota: of({attention_reason: 'executor_quota', wait_basis: 'quota'}),
            bare: of({}),
            marked: of({waits_for: {kind: 'time'}, attention_reason: long, next_checkpoint_at: '2026-12-26T09:00:00'}),
            report: of({waits_for: {kind: 'time'}, attention_reason: report}),
            plainWait: of({waits_for: {kind: 'time'}, attention_reason: plainWait}),
            milestone: of({waits_for: {kind: 'time'}, attention_reason:
              'Прошлая проверка завершена. Ждём подтверждения нового результата. ' + report}),
            actualExternal: of({board_stage: 'waiting', waits_for: {kind: 'external', agent: 'pm'},
              attention_reason: 'Ждём разрешённый доступ; затем проверить к обеду.',
              next_step: 'Ждёт: Проверить к обеду\\nРазблокирует: старое условие\\nПроверка: старая дата'}),
            redactClause: of({waits_for: {kind: 'time'}, attention_reason:
              'Прошлая проверка завершена. Ждём /opt/secret/file. Потом контроль.'}),
            holderPause: of({state: 'paused', board_stage: 'paused', owner_signal: null,
              waiting_until: null, attention_reason: plainWait, waits_for: {kind: 'time'}}),
            uncut: of({attention_reason: 'Согласование ' + 'проверки '.repeat(30)}),
            elapsed: of({waits_for: {kind: 'time'}, attention_reason: 'Ждём окно', wait_elapsed: true}),
            // После срока сервер `waits_for` вида time уже не отдаёт.
            elapsedAlone: of({attention_reason: 'Ждём окно', wait_elapsed: true}),
            elapsedAgent: of({waits_for: {kind: 'agent', agent: 'dot'}, wait_basis: 'missing', wait_elapsed: true}),
            basisOwner: of({waits_for: {kind: 'owner'}, wait_basis: 'missing'}),
            mark: of({waits_for: {kind: 'task', task_id: 'T-42'}, attention_reason: 'depends_on=T-42'}),
            markLong: of({waits_for: {kind: 'task', task_id: 'T-42'}, attention_reason: 'depends_on=T-42\\n' + report}),
            markLost: of({waits_for: {kind: 'time'}, attention_reason: 'depends_on=T-9'}),
            badDate: of({waiting_until: 'скоро', attention_reason: 'Ждём окно'}),
            // Срок без текста, но сервер знает, кого ждут: известное сильнее пустого текста.
            basisAgent: of({waits_for: {kind: 'agent', agent: 'dot'}, wait_basis: 'missing',
                            attention_reason: 'Причина ожидания не указана'}),
            basisTask: of({waits_for: {kind: 'task', task_id: 'T-42'}, wait_basis: 'missing',
                           attention_reason: 'Причина ожидания не указана'}),
            basisQuota: of({waits_for: {kind: 'agent', agent: 'dot'}, wait_basis: 'quota',
                            attention_reason: 'executor_quota'}),
            basisQuotaTask: of({waits_for: {kind: 'task', task_id: 'T-42'}, wait_basis: 'quota',
                                attention_reason: 'executor_quota'}),
            basisTime: of({waits_for: {kind: 'time'}, wait_basis: 'missing',
                           attention_reason: 'Причина ожидания не указана'}),
            stray: of({waits_for: {kind: 'time'}, attention_reason: stray, next_checkpoint_at: null}),
            far: of({waits_for: {kind: 'time'}, attention_reason: far, waiting_until: null,
                     next_checkpoint_at: null}),
            shorts: [shortReason(null), shortReason('Ждём окно.'), shortReason('ждём: доступ к БД\\nдальше отчёт')],
          };
        }""", {"long": LONG, "report": REPORT, "stray": STRAY, "far": FAR, "plainWait": PLAIN_WAIT})
        assert found["none"] is None and found["answered"] is None
        assert found["owner"]["kind"] == "owner" and found["owner"]["waits"] == "ответа Дмитрия: Какой домен?"
        assert found["owner"]["unblocks"] == "Ответ Дмитрия на вопрос в карточке"
        assert found["pause"]["kind"] == "pause" and found["pause"]["waits"] == "снятия паузы: Подожди меня"
        assert found["snooze"]["unblocks"].startswith("Срок ") and found["snooze"]["next"].startswith("До ")
        assert (found["pm"]["kind"], found["pm"]["waits"], found["pm"]["unblocks"]) == ("agent", "ответа PM", "Ответ PM")
        assert found["external"]["waits"] == "первый обычный кадр"
        assert found["external"]["unblocks"] == "появление фото"
        assert "Контроль был" in found["external"]["next"]
        for name in ("staleAgentStep", "staleCiStep"):
            assert all(text not in _face(found[name]) for text in ("первый обычный кадр", "появление фото", "при сохранении"))
        assert found["staleAgentStep"]["kind"] == "agent"
        assert found["staleAgentStep"]["waits"].startswith("ответа ")
        assert found["staleAgentStep"]["unblocks"].startswith("Ответ ")
        assert found["staleAgentStep"]["unblocks"].split(maxsplit=1)[1].upper() in ("DOT", "ДОТ")
        assert (found["staleCiStep"]["kind"], found["staleCiStep"]["waits"], found["staleCiStep"]["unblocks"]) == (
            "ci", "успешного результата CI #1148", "Успешный результат CI #1148")
        assert found["externalUnmarked"]["waits"] == "Появление обычного кадра"
        assert found["externalUnmarked"]["unblocks"].startswith("Условие подтверждает ")
        assert found["agent"]["waits"] == "Ждём ответ по ревью"
        assert found["agent"]["unblocks"].startswith("Ответ ") and "другого" not in found["agent"]["unblocks"]
        assert found["task"]["waits"] == "закрытия карточки №902" and found["task"]["unblocks"] == "Закрытие карточки №902"
        assert found["task"]["dependency"] == {"href": "#task:main:T-42", "number": 902,
                                               "title": "Проверка данных", "status": "Заблокирована"}
        assert found["hidden"]["unblocks"] == "Закрытие другой карточки"
        assert "dependency" not in found["hidden"]
        assert found["decision"]["kind"] == "decision" and found["decision"]["unblocks"] == "Решение Дмитрия"
        assert found["time"]["waits"] == "Ждём окно релиза" and found["time"]["full"] is None
        assert found["time"]["unblocks"] == "Событие не привязано: снимет срок или шаг исполнителя"
        assert found["time"]["next"].startswith("Срок ")
        assert found["task"]["kind"] == "task" and found["task"]["review"] is None
        for name in ("missing", "quota", "bare"):
            assert (found[name]["kind"], found[name]["waits"], found[name]["unblocks"]) == (
                "missing", "Причина не указана", "Неизвестно"), name
            assert found[name]["review"].startswith(("Нужен разбор", "Записан только лимит")), name
        assert "лимит исполнителя" in found["quota"]["review"] and found["quota"]["full"] == "executor_quota"
        assert found["missing"]["full"] is None
        marked = found["marked"]
        assert marked["waits"] == "замер Codex после сброса лимита 27.12" and marked["full"] == LONG
        assert marked["next"].startswith("27.12 после сброса · Следующая проверка ") and " · Срок " in marked["next"]
        # Целая первая фраза записанной причины и полный исходный текст.
        assert found["report"]["waits"] == REPORT_LEAD
        assert found["plainWait"]["waits"] == "Ожидаем подтверждённый результат внешней проверки."
        assert found["plainWait"]["full"] == PLAIN_WAIT
        assert found["milestone"]["waits"] == "Ждём подтверждения нового результата."
        assert found["milestone"]["full"].startswith("Прошлая проверка завершена.")
        assert found["actualExternal"]["waits"] == "Ждём разрешённый доступ"
        assert found["actualExternal"]["unblocks"].startswith("Условие подтверждает")
        assert "старая дата" not in found["actualExternal"]["next"]
        assert found["actualExternal"]["full"] == "Ждём разрешённый доступ; затем проверить к обеду."
        assert "Прошлая проверка" not in _face(found["redactClause"])
        assert "/opt/secret/file" not in _face(found["redactClause"])
        assert "/opt/secret/file" in found["redactClause"]["full"]
        assert found["holderPause"]["kind"] == "pause"
        assert found["holderPause"]["waits"] == "снятия паузы: Ожидаем подтверждённый результат внешней проверки."
        assert found["holderPause"]["unblocks"] == "Снятие паузы"
        assert found["holderPause"]["full"] == PLAIN_WAIT
        assert found["uncut"]["waits"] == "Коротко не записано, полная причина ниже"
        assert found["uncut"]["full"].startswith("Согласование ")
        assert found["report"]["full"] == REPORT
        assert found["elapsed"]["next"].startswith("Срок вышел ")
        alone = found["elapsedAlone"]
        assert (alone["kind"], alone["waits"], alone["review"]) == ("time", "Ждём окно", None)
        assert alone["next"].startswith("Срок вышел ") and "нужен шаг исполнителя" in alone["unblocks"]
        assert found["elapsedAgent"]["unblocks"].startswith("Ответ ")
        assert found["elapsedAgent"]["next"].startswith("Срок вышел ")
        assert (found["basisOwner"]["kind"], found["basisOwner"]["unblocks"]) == ("decision", "Решение Дмитрия")
        # Служебная метка не выдаётся за полную причину.
        assert found["mark"]["full"] is None and found["markLong"]["full"] == REPORT
        assert found["markLost"]["full"] == "depends_on=T-9"
        assert "Нужен разбор" in found["markLost"]["review"] and "=" not in found["markLost"]["review"]
        assert found["badDate"]["next"].startswith("Срок ")
        for name in ("basisAgent", "basisQuota"):
            facts = found[name]
            assert facts["kind"] == "agent" and facts["review"] is None, name
            assert facts["waits"].startswith("ответа ") and facts["unblocks"].startswith("Ответ "), name
            assert "Причина не указана" not in facts["waits"] and "executor_quota" not in facts["waits"], name
        for name in ("basisTask", "basisQuotaTask"):
            assert (found[name]["kind"], found[name]["waits"], found[name]["unblocks"], found[name]["review"]) == (
                "task", "закрытия другой карточки", "Закрытие другой карточки", None), name
            assert "dependency" not in found[name]
        assert found["basisQuota"]["full"] == "executor_quota"  # полный текст всё равно в раскрытии
        # Срок без события и без текста — по-прежнему «Причина не указана».
        assert (found["basisTime"]["kind"], found["basisTime"]["unblocks"]) == ("missing", "Неизвестно")
        # «Проверка:» и «Разблокирует:» без «Ждёт:» — обычный отчёт, в блок не попадают.
        stray = found["stray"]
        assert stray["waits"] == "Сборка прошла, тесты зелёные." and stray["full"] == STRAY
        assert stray["unblocks"] == "Событие не привязано: снимет срок или шаг исполнителя"
        assert "pytest" not in stray["next"] and stray["next"].startswith("Срок ")
        # Метки берутся только подряд со строкой «Ждёт:», далёкая «Проверка:» из отчёта не берётся.
        far = found["far"]
        assert (far["waits"], far["unblocks"], far["next"]) == ("доступ к стенду", "админ стенда", None)
        assert found["shorts"] == [None, "Ждём окно.", "доступ к БД"]
        assert errors == []
    finally:
        await page.context.close()


def _face(facts: dict) -> str:
    """Всё, что видно без раскрытия."""
    return " | ".join(facts[key] or "" for key in ("waits", "unblocks", "next", "now", "review"))


async def test_obstacle_after_the_deadline_has_its_own_line(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    reasons = {"stated": LONG, "long": REPORT, "mark": "depends_on=T-9", "short": "Ждём окно", "none": None,
               **{f"coded-{key}": f"Ждёт: {text}" for key, text in CODED.items()}}
    obstacles = {"plain": OBSTACLE, "long": OBSTACLE + " уже второй день. " + "Подробности доставки. " * 20, **CODED}
    task = {"kind": "task", "task_id": "T-9"}
    try:
        found = await page.evaluate("""async ({reasons, obstacles, task}) => {
          const {waitFacts} = await import('./static/js/views/wait-facts.js');
          const out = {};
          for (const [r, reason] of Object.entries(reasons)) for (const [o, text] of Object.entries(obstacles))
            for (const waits_for of [undefined, task]) out[[r, o, waits_for ? 'task' : 'time']] = waitFacts({
              state: 'unassigned', waiting_until: '2026-12-24T10:00:00', wait_elapsed: true, waits_for,
              attention_reason: reason, wait_obstacle: text, ...(reason ? {} : {wait_basis: 'missing'})});
          return out;
        }""", {"reasons": reasons, "obstacles": obstacles, "task": task})
        assert len(found) == len(reasons) * len(obstacles) * 2
        for name, facts in found.items():
            reason, obstacle, kind = name.split(",")
            face = _face(facts)
            for text in CODED.values():
                assert text not in face, name
            assert "depends_on" not in face and "question=" not in face, name
            if obstacle == "plain":
                assert facts["now"] == OBSTACLE, name
            elif obstacle == "long":
                assert facts["now"] == OBSTACLE + " уже второй день.", name
            else:
                assert facts["now"] == "Есть другая помеха, она описана ниже в раскрытии", name
            if obstacle != "plain":  # показано не всё, остальное целиком в раскрытии
                assert facts["full"].endswith("Сейчас: " + obstacles[obstacle]), name
            # Помеха не занимает место причины.
            assert OBSTACLE not in facts["waits"], name
            waits = {"stated": "замер Codex после сброса лимита 27.12", "short": "Ждём окно"}.get(reason)
            if waits is None and kind == "task":
                waits = "закрытия другой карточки"
            elif waits is None:
                waits = {"long": REPORT_LEAD}.get(
                    reason, "Причина не указана" if reason in ("mark", "none")
                    else "Записано служебным текстом, он ниже в раскрытии")
            assert facts["waits"] == waits, name
            if reason.startswith("coded-") or reason in ("stated", "long"):
                assert reasons[reason] in facts["full"], name
        assert errors == []
    finally:
        await page.context.close()


async def test_coded_text_stays_off_the_face(served, chromium):
    page, errors = await browser.open_console(chromium, served, 1280)
    try:
        found = await page.evaluate("""async (coded) => {
          const {waitFacts} = await import('./static/js/views/wait-facts.js');
          const base = {state: 'waiting', waiting_until: '2026-12-27T10:00:00', wait_elapsed: false};
          const out = {};
          for (const [key, text] of Object.entries(coded)) {
            const all = {bare: text, stated: 'Ждёт: ' + text,
              report: 'Сборка прошла.\\nЖдёт: ' + text + '\\nРазблокирует: ' + text + '\\nПроверка: ' + text};
            for (const [shape, attention_reason] of Object.entries(all)) {
              out[key + ',' + shape] = waitFacts({...base, attention_reason});
              out[key + ',' + shape + ',owner'] = waitFacts({...base, attention_reason, owner_signal: 'question'});
            }
          }
          out.plain = waitFacts({...base, attention_reason: 'Ждёт: доступ к БД (код 0a1b2c3)\\nРазблокирует: админ'});
          // Номер PR это событие, а не код.
          out.pr = waitFacts({...base, attention_reason: 'Ждёт: ревью PR #927'});
          out.release = waitFacts({...base, attention_reason: 'Ждёт выпуска #948'});
          out.blocked = waitFacts({...base, wait_elapsed: true, wait_obstacle: 'Не прошёл CI PR #948'});
          return out;
        }""", CODED)
        for name, facts in found.items():
            if name in ("plain", "pr", "release", "blocked"):
                continue
            key = name.split(",")[0]
            face = _face(facts)
            assert CODED[key] not in face and "Сборка прошла" not in face, name
            # Одна метка при известном событии ничего не добавляет.
            assert (facts["full"] is None if name == "mark,bare,owner" else CODED[key] in facts["full"]), name
        assert (found["plain"]["waits"], found["plain"]["unblocks"]) == ("доступ к БД", "админ")
        assert (found["pr"]["waits"], found["pr"]["review"]) == ("ревью PR #927", None)
        assert (found["release"]["waits"], found["release"]["full"]) == ("Ждёт выпуска #948", None)
        assert (found["blocked"]["now"], found["blocked"]["full"]) == ("Не прошёл CI PR #948", None)
        assert found["mark,bare"]["review"].startswith("Записана только служебная метка")
        assert errors == []
    finally:
        await page.context.close()


def _item(key: str, **more) -> dict:
    until = (NOW + timedelta(hours=5)).replace(tzinfo=None).isoformat()
    return {"room": "main", "task_id": key, "title": f"Карточка {key}", "area": "work", "project": "Demo",
            "state": "waiting", "state_label": "ждёт до срока", "age_s": 60, "waiting_until": until,
            "wait_elapsed": False, **more}


#: Блоки ожидания всех карточек сразу, из тех же «Подробностей», что в открытой карточке.
DETAILS = """async (items) => {
  const {taskDetails} = await import(`./static/${window.build}/js/views/task-details.js`);
  let host = document.querySelector('#wait-details');
  if (!host) {
    host = Object.assign(document.createElement('div'), {id: 'wait-details', className: 'page'});
    document.querySelector('[data-view=tasks]').append(host);
  }
  host.replaceChildren(...items.map(item => {
    const card = {item, events: [], performed: [], performers: [], questions: [], actions: [], estimate: null, holding: null};
    const row = document.createElement('div'), details = taskDetails(card, item, null);
    row.dataset.waits = item.task_id;
    details.open = true;
    row.append(details);
    return row;
  }));
}"""


@pytest.mark.parametrize("width", [375, 1280])
async def test_board_shows_why_each_card_waits(served, chromium, width):
    page, errors = await browser.open_console(chromium, served, width)
    late = [("o-stated", LONG, OBSTACLE), ("o-long", REPORT, OBSTACLE), ("o-mark", "depends_on=T-9", OBSTACLE),
            ("o-path", "Ждёт: " + CODED["path"], OBSTACLE), ("o-json", "Ждёт: " + CODED["json"], CODED["json"]),
            ("o-question", "question=812", OBSTACLE)]
    items = [
        _item("w-long", attention_reason=LONG, waits_for={"kind": "time"}),
        _item("w-report", attention_reason=REPORT, waits_for={"kind": "time"}),
        _item("w-plain", attention_reason=PLAIN_WAIT, waits_for={"kind": "time"}),
        _item("w-holder-pause", state="paused", board_stage="paused", owner_signal=None, waiting_until=None,
              attention_reason="Не начинать до согласованной даты.", waits_for={"kind": "time"}),
        _item("w-none", board_stage="waiting", attention_reason="Причина ожидания не указана", wait_basis="missing"),
        _item("w-real-released", board_stage="waiting", attention_reason="Ждём обычный кадр",
              waits_for={"kind": "external", "agent": "dot"}),
        _item("o-external", state="unassigned", board_stage="waiting", wait_elapsed=True,
              waiting_until="2026-12-25T08:00:00", attention_reason="Ждём обычный кадр",
              waits_for={"kind": "external", "agent": "dot"}),
        _item("w-source-hold", state="unassigned", board_stage="waiting", waiting_until=None,
              attention_reason="Ждёт: результат связанной карточки и подтверждение GitHub",
              waits_for={"kind": "external", "agent": "pm"}),
        _item("w-quota", attention_reason="executor_quota", wait_basis="quota"),
        _item("w-task", attention_reason="depends_on=T-42", waits_for={"kind": "task", "task_id": "T-42"}),
        _item("w-owner", state="needs_owner", asks_owner=True, owner_signal="question",
              attention_reason="Какой домен?", waits_for={"kind": "owner"}),
        _item("w-pause", state="paused", owner_signal="deferred", waiting_until=None,
              attention_reason="Подожди меня", waits_for={"kind": "owner"}),
        _item("w-pr", attention_reason="Ждёт: ревью PR #927"),
        _item("w-release", attention_reason="Ждёт выпуска #948"),
        *[_item(key, state="unassigned", wait_elapsed=True, waiting_until="2026-12-25T08:00:00",
                attention_reason=reason, wait_obstacle=obstacle) for key, reason, obstacle in late],
    ]
    data = {"items": items}

    async def board(route):
        await route.fulfill(json={**data, "done_day": {"all": 0}, "completed_count": 0})

    async def reread(*changed: dict) -> None:
        data["items"] = [*changed, *[i for i in data["items"] if i["task_id"] not in {c["task_id"] for c in changed}]]
        await page.evaluate(
            f"async () => (await import('/console/static/{STATIC_VERSION}/js/store.js')).store.refresh('tasks')")
        await page.evaluate(DETAILS, data["items"])

    try:
        await page.clock.install(time=NOW)
        await page.route("**/api/queue/board", board)
        await page.route("**/api/office-projects", lambda route: route.fulfill(json={"projects": []}))
        await page.goto(f"{served}/console/#tasks")
        await page.reload()
        root = browser.view(page, "tasks").locator(".board")
        await root.locator("[data-task=w-long]").wait_for()
        await page.evaluate("build => { window.build = build; }", STATIC_VERSION)
        await page.evaluate(DETAILS, items)

        def block(key: str):
            return page.locator(f"[data-waits={key}] .kwait")

        def last(key: str):
            return root.locator(f"[data-task={key}] .klast > p").first

        # на доске блока нет: одна строка с причиной, у вышедшего срока с помехой
        await expect(root.locator(".kwait, details")).to_have_count(0)
        await expect(last("w-long")).to_have_text("Ждёт: замер Codex после сброса лимита 27.12")
        await expect(last("w-release")).to_have_text("Ждёт выпуска #948")
        await expect(last("w-none")).to_have_text("Ждёт: Причина не указана")
        await expect(last("o-stated")).to_have_text("Мешает: " + OBSTACLE)

        for key in ("w-real-released", "o-external"):
            released = root.locator(f"[data-task={key}]")
            await expect(released.locator(".kwho .kname")).to_have_text("Дот")
            await expect(block(key).locator("[data-wait-what]")).to_contain_text("обычный кадр")
            await expect(block(key).locator("[data-wait-by]")).to_contain_text("Условие подтверждает")
        source_hold = root.locator("[data-task=w-source-hold]")
        await expect(source_hold).to_contain_text("Отвечает PM")
        await expect(root.locator("[data-task=w-none] .kwho .kname")).to_have_text("Без исполнителя")
        await expect(block("o-external").locator("[data-wait-next]")).to_contain_text("Контроль был")

        long = block("w-long")
        await expect(long.locator("[data-wait-what]")).to_have_text("Ждёт: замер Codex после сброса лимита 27.12")
        await expect(long.locator("[data-wait-by]")).to_have_text(
            "Разблокирует: Событие не привязано: снимет срок или шаг исполнителя")
        await expect(long.locator("[data-wait-next]")).to_contain_text("27.12 после сброса")
        await expect(long.locator(".kwait-text")).to_be_hidden()
        await expect(block("w-report").locator("[data-wait-what]")).to_have_text("Ждёт: " + REPORT_LEAD)
        await expect(block("w-plain").locator("[data-wait-what]")).to_have_text(
            "Ждёт: Ожидаем подтверждённый результат внешней проверки.")
        await expect(block("w-plain").locator(".kwait-text")).to_have_text(PLAIN_WAIT.strip())
        await expect(block("w-holder-pause")).to_have_attribute("data-wait", "pause")
        await expect(block("w-holder-pause").locator("[data-wait-what]")).to_have_text(
            "Ждёт: снятия паузы: Не начинать до согласованной даты.")
        await expect(block("w-holder-pause").locator("[data-wait-by]")).to_have_text("Разблокирует: Снятие паузы")
        for key in ("w-none", "w-quota"):
            await expect(block(key)).to_have_attribute("data-wait", "missing")
            await expect(block(key).locator("[data-wait-what]")).to_have_text("Ждёт: Причина не указана")
        await expect(block("w-quota").locator(".kwait-review")).to_contain_text("лимит исполнителя")
        await expect(block("w-task").locator("[data-wait-by]")).to_have_text("Разблокирует: Закрытие другой карточки")
        await expect(block("w-task").get_by_role("link")).to_have_count(0)
        await expect(block("w-owner")).to_have_attribute("data-wait", "owner")
        await expect(block("w-owner").locator("[data-wait-by]")).to_contain_text("Ответ Дмитрия")
        await expect(block("w-pause")).to_have_attribute("data-wait", "pause")
        await expect(block("w-pause").locator("[data-wait-what]")).to_have_text("Ждёт: снятия паузы: Подожди меня")

        await expect(block("w-pr").locator("[data-wait-what]")).to_have_text("Ждёт: ревью PR #927")
        await expect(block("w-release").locator("[data-wait-what]")).to_have_text("Ждёт: Ждёт выпуска #948")

        # Помеха после срока стоит отдельной видимой строкой, служебного текста без раскрытия не видно.
        for key, _, obstacle in late:
            line = block(key).locator("[data-wait-now]")
            await expect(line).to_be_visible()
            await expect(line).to_have_text("Сейчас мешает: " + (
                OBSTACLE if obstacle == OBSTACLE else "Есть другая помеха, она описана ниже в раскрытии"))
            face = await root.locator(f"[data-task={key}]").inner_text()
            assert not any(text in face for text in ("/opt", "{", "question=", "depends_on")), (key, face)
            await expect(block(key).locator(".kwait-text")).to_be_hidden()
        await expect(block("w-long").locator("[data-wait-now]")).to_have_count(0)
        await expect(block("o-question").locator(".kwait-text")).to_have_text("question=812")

        # Полная причина раскрывается на месте.
        await long.locator("summary").click()
        await expect(long.locator(".kwait-text")).to_be_visible()
        if width == 375:
            assert await long.locator("summary").evaluate("el => el.getBoundingClientRect().height") >= 40
        await expect(block("w-task").locator(".kwait-full")).to_have_count(0)
        assert await browser.no_sideways_scroll(page)
        await browser.shot(page, f"{width}-wait-reason")
        await long.locator("summary").click()
        await expect(long.locator(".kwait-text")).to_be_hidden()

        # Событие меняет основание: карточка с таймером получила зависимость, у пустой появилась причина.
        await reread(_item("w-report", attention_reason="depends_on=T-7",
                           waits_for={"kind": "task", "task_id": "T-7", "task_room": "main", "task_number": 907,
                                      "task_title": "Ревью изменений", "task_status": "in_progress"}),
                     _item("w-none", attention_reason="Ждём доступ к стенду", waits_for={"kind": "time"}))
        await expect(block("w-report").locator("[data-wait-by]")).to_have_text(
            "Разблокирует: Закрытие карточки №907 · Ревью изменений · В работе")
        await expect(block("w-report").get_by_role("link")).to_have_attribute("href", "#task:main:T-7")
        await expect(block("w-none")).to_have_attribute("data-wait", "time")
        await expect(block("w-none").locator("[data-wait-what]")).to_have_text("Ждёт: Ждём доступ к стенду")
        await expect(block("w-none").locator(".kwait-review")).to_have_count(0)
        assert errors == []
    finally:
        await page.context.close()
