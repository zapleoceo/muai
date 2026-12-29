"""После слияния упала выкладка или полный прогон: один повтор, затем PR с отменой своего слияния.

Миграции базы назад не откатываются."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from vera_shared.office.auto_release.cards import (
    MERGED,
    RETRY,
    RETRY_AFTER,
    REVERT,
    REVERT_CI,
    UNDOING,
    WAITING,
    Release,
    note,
)
from vera_shared.office.auto_release.github import GitHub, Outcome, at
from vera_shared.office.auto_release.steps import APPEARS, back, ci_ready, no_right
from vera_shared.timeutil import utc_naive_now

Row = dict[str, Any]

#: сколько ждать, пока починят чужую правку, на которой падают выкладки
OTHERS = timedelta(hours=3)
#: выкладка остановилась не из-за правки: как часто повторять и сколько ждать
AGAIN, WAITS = timedelta(minutes=15), timedelta(hours=2)
#: попыток слить отмену
MAX_UNDOING = 5
MIGRATED = " В правке была миграция: базу назад никто не откатывал, проверьте её отдельно."


async def _stop(gh: GitHub, release: Release, reason: str) -> None:
    await back(release, reason + (MIGRATED if await gh.has_migration(release.rule, release.pr) else ""))


def _by_hand(pull: Row) -> str:
    return f"Отмените слияние сами: git revert -m 1 {pull['merge_commit_sha']}, или почините новым PR."


def _attempt(run: Row) -> str:
    return f"{run['id']}/{run['run_attempt']}"


@dataclass(frozen=True)
class Failure:
    """Что упало после слияния."""
    said: str
    again: str
    mark: str


DEPLOY = Failure("выкладка не прошла", "Повторяю выкладку", RETRY)
FULL_RUN = Failure("полный прогон после слияния красный", "Повторяю упавшие задания полного прогона", RETRY_AFTER)


async def failed(gh: GitHub, release: Release, pull: Row, out: Outcome, what: Failure) -> None:
    link = out.run["html_url"]
    ours = release.step(MERGED)
    if ours is None or ours.data["merge"] != pull["merge_commit_sha"]:  # слил человек, он и решает, отменять ли
        await _stop(gh, release, f"слияние сделал не сервер, {what.said}: {link}. {_by_hand(pull)}")
        return
    if not out.first:
        if utc_naive_now() - at(pull["merged_at"]) > OTHERS:
            await _stop(gh, release, f"{what.said} с более ранней правки, чья она, сервер не определил: {link}. "
                                     f"{_by_hand(pull)}")
        return
    retried = release.step(what.mark)
    if retried is None:
        await note(release.ours, what.mark, f"{what.again} один раз: {link}", run=_attempt(out.run))
        if why := await _refused(gh, release, out.run):
            await _stop(gh, release, f"{what.said}: {link}. Повторить GitHub не дал: {why}. {_by_hand(pull)}")
        return
    # rerun-failed-jobs сохраняет ID. Другой запуск того же SHA не подтверждает результат повтора.
    attempt = out.run["run_attempt"]
    run_id, _, before = retried.data["run"].partition("/")
    if run_id == str(out.run["id"]) and type(attempt) is int and attempt > int(before):
        why = f"{what.said} дважды: {link}"
        if not out.alone:
            await _shared(gh, release, out, why)
            return
        await note(release.ours, REVERT, f"Отменяю PR #{release.pr}: {why}", why=why)
        await _open(gh, release, pull, why)
    elif utc_naive_now() - retried.at > APPEARS:
        await _stop(gh, release, f"{what.said}, результат повтора не подтверждён: {link}. {_by_hand(pull)}")


async def _refused(gh: GitHub, release: Release, run: Row) -> str | None:
    """Повторить упавшие задания. Ответ: почему GitHub отказал."""
    answer = await gh.retry(release.rule, run)
    if answer.state == "denied":
        await no_right(release.rule, "повторить упавший прогон", answer.why, "Actions: Read and write")
    return None if answer.state == "done" else answer.why


async def outside(gh: GitHub, release: Release, pull: Row, out: Outcome) -> None:
    """Выкладка остановилась не из-за правки, например мало места: ждём и повторяем, слияние не отменяем."""
    now, link = utc_naive_now(), out.run["html_url"]
    asked = release.step(WAITING)
    since = datetime.fromisoformat(asked.data["since"]) if asked else now
    said = f"выкладка остановилась, правка ни при чём: {out.why}. {link}"
    todo = "Чинить и отменять правку не нужно. Устраните причину, повторите упавшее задание и сдайте карточку снова."
    if asked is None:
        await note(release.ours, WAITING, f"PR #{release.pr} слит, {said}. Повторяю каждые 15 минут",
                   since=since.isoformat(), run=_attempt(out.run))
    elif now - since > WAITS:
        await back(release, f"слит ({pull['merge_commit_sha']}), но за 2 часа не выложен: {said}. {todo}")
    elif now - at(out.run["updated_at"]) >= AGAIN:
        await note(release.ours, WAITING, f"Повторяю выкладку: {link}", since=since.isoformat(), run=_attempt(out.run))
        if why := await _refused(gh, release, out.run):
            await back(release, f"слит ({pull['merge_commit_sha']}), {said}. Повторить GitHub не дал: {why}. {todo}")


async def _shared(gh: GitHub, release: Release, out: Outcome, why: str) -> None:
    """Прогон проверял несколько слияний. Вслепую ничего не отменяем, виновника ищет исполнитель."""
    rule, run = release.rule, out.run
    merged = await gh.merged_since(rule, out.green, run["head_sha"]) if out.green else []
    listed = "; ".join(merged) or "список не собрать, зелёного прогона среди последних нет"
    tests = await gh.why_red(rule, release.pr, run)
    await back(release, f"слит, но {why}. Проверялось сразу несколько слияний: {listed}. Ничего не отменено. "
                        f"Найдите виновную правку и почините новым PR.\n{tests}", urgent=True)


async def _open(gh: GitHub, release: Release, pull: Row, why: str) -> None:
    body = (f"PR #{release.pr}: {why}. Сервер отменяет слияние {pull['merge_commit_sha']}, чтобы основная ветка "
            "снова работала.")
    try:
        number = await gh.revert(pull, f"Отмена PR #{release.pr}", body)
    except ValueError as exc:  # отказ мог прийти и после того, как GitHub открыл PR
        number, refusal = await gh.find_revert(release.rule, pull), exc
    if number is None:
        await _stop(gh, release, f"{why}. Отменить слияние не вышло: {refusal}. {_by_hand(pull)}")
        return
    await _opened(release, number, why)


async def _opened(release: Release, number: int, why: str) -> None:
    await note(release.ours, REVERT, f"Открыт PR #{number} с отменой PR #{release.pr}", why=why, revert=number)


async def revert(gh: GitHub, release: Release, pull: Row) -> None:
    """Довести отмену до слияния. Второй раз её не открываем: ответ GitHub мог потеряться, а PR остаться."""
    rule, asked = release.rule, release.step(REVERT)
    why, number = asked.data["why"], asked.data.get("revert")
    if number is None:
        number = await gh.find_revert(rule, pull)
        if number is not None:
            await _opened(release, number, why)
        elif utc_naive_now() - asked.at > APPEARS:
            await _stop(gh, release, f"{why}. PR с отменой не появился. {_by_hand(pull)}")
        return
    undone = await gh.pull(rule, number)
    if undone.get("merged"):
        await _stop(gh, release, f"слит, но {why}. Слияние отменено в PR #{number}. Исправьте причину и сдайте новый PR.")
    elif undone["state"] != "open":
        await _stop(gh, release, f"{why}. PR #{number} с отменой закрыт. {_by_hand(pull)}")
    elif undone.get("mergeable") is False:
        await _stop(gh, release, f"{why}. PR #{number} с отменой не сливается: конфликт.")
    elif await ci_ready(gh, release, undone, REVERT_CI) and undone.get("mergeable"):
        if release.count(UNDOING) >= MAX_UNDOING:
            await _stop(gh, release, f"{why}. GitHub {MAX_UNDOING} раз не слил PR #{number} с отменой. {_by_hand(pull)}")
            return
        await note(release.ours, UNDOING, f"Сливаю PR #{number} с отменой PR #{release.pr}", revert=number)
        answer = await gh.merge(rule, number, undone["head"]["sha"])
        if answer.state == "denied":
            await no_right(rule, "слить PR", answer.why, "Contents: Read and write")
