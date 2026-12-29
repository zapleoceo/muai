"""Один шаг выпуска одного PR. Всё, что уже сделано, видно по GitHub и записанным шагам, поэтому повтор безопасен."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from vera_shared.office.auto_release import NAME, cards
from vera_shared.office.auto_release.cards import (
    FULL_CI,
    MERGED,
    MERGING,
    REFUSED,
    Release,
    finish,
    give_back,
    note,
    renew,
    take,
)
from vera_shared.office.auto_release.github import GitHub, at
from vera_shared.office.executors.broker_alerts import post_alert
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
Row = dict[str, Any]

#: полных прогонов на одно заключение: снятый прогон или ушедший вперёд master требуют нового
MAX_RUNS = 4
#: отказов GitHub слить PR подряд, после которых решает разработчик
MAX_REFUSED = 5
#: сколько ждать, пока GitHub создаст запрошенный прогон
APPEARS = timedelta(minutes=10)
#: сколько ждать начала выкладки после слияния
STARTS = timedelta(minutes=20)


async def _back(release: Release, reason: str) -> None:
    log.warning("release of %s#%s stopped: %s", release.rule.repo, release.pr, reason.partition("\n")[0])
    for card in release.ours:
        await give_back(card, f"PR #{release.pr}: {reason}")


async def step(gh: GitHub, release: Release) -> bool:
    """False: этот PR сейчас не ведём, очередь у следующего."""
    rule = release.rule
    pull = await gh.pull(rule, release.pr)
    if pull.get("merged"):
        if not release.ours:
            return False  # слил человек, он и закрывает
        await _landed(gh, release, pull)
        return True
    if not release.ours and (pull["state"] != "open" or pull["head"]["sha"] != release.sha):
        return False
    taken = [await take(card) for card in release.cards if not card.ours]
    if not release.ours:
        return any(taken)
    await renew(release.ours)
    if pull["base"]["ref"] != rule.branch:
        await _back(release, f"направлен в {pull['base']['ref']}, а выкладка идёт из {rule.branch}. Верните ветку "
                             "назначения и сдайте PR снова.")
    elif pull["head"]["sha"] != release.sha:
        await _back(release, f"после заключения ОТК появился новый коммит {pull['head']['sha']}. Сдайте его в ОТК.")
    elif pull["state"] != "open":
        await _back(release, "закрыт без слияния.")
    elif pull.get("mergeable") is False:
        await _back(release, f"конфликт с {rule.branch}. Влейте {rule.branch} в ветку и сдайте новый SHA.")
    else:
        await _to_merge(gh, release, pull)
    return True


async def _to_merge(gh: GitHub, release: Release, pull: Row) -> None:
    rule, now = release.rule, utc_naive_now()
    tip = await gh.tip(rule)
    asked = release.step(FULL_CI)
    if pull["draft"]:
        await _ask(gh, release, pull, tip)
        return
    ci = await gh.full_ci(rule, release.sha, tip, asked.at if asked else None, now)
    if ci.state == "running":
        return
    if ci.state == "red":
        await _back(release, f"полный CI на текущем {rule.branch} красный.\n{await gh.why_red(rule, release.pr, ci.run)}")
        return
    if ci.state == "none":
        fresh = bool(ci.run and asked and at(ci.run["created_at"]) >= asked.at)
        if asked and not fresh and now - asked.at < APPEARS:
            return
        await _ask(gh, release, pull, tip)
        return
    if pull.get("mergeable") is None or await gh.tip(rule) != tip:
        return  # GitHub ещё считает слияние или основная ветка ушла: следующий такт решит заново
    await _merge(gh, release)


async def _ask(gh: GitHub, release: Release, pull: Row, tip: str) -> None:
    if release.count(FULL_CI) >= MAX_RUNS:
        await _back(release, f"полный CI не дал итога на текущем {release.rule.branch} за {MAX_RUNS} запуска.")
        return
    await note(release.ours, FULL_CI, f"Полный CI PR #{release.pr} на текущем {release.rule.branch}", base=tip)
    await gh.start_full(pull)


async def _merge(gh: GitHub, release: Release) -> None:
    rule = release.rule
    try:
        await note(release.ours, MERGING, f"Сливаю PR #{release.pr} на {release.sha}")
    except TaskBusy as exc:
        log.info("merge of %s#%s waits: %s", rule.repo, release.pr, exc)
        return
    done = await gh.merge(rule, release.pr, release.sha)
    if done.state == "merged":
        await note(release.ours, MERGED, f"PR #{release.pr} слит, жду выкладку", merge=done.sha)
    elif done.state == "denied":
        await post_alert(f"auto-release-denied:{rule.repo}", NAME,
                         f"GitHub не дал серверу слить PR в {rule.repo}: {done.why}. Токену Офиса нужно право "
                         "Contents: Read and write на этот репозиторий. Выпуск продолжится сам, когда право появится.")
    else:
        await note(release.ours, REFUSED, f"GitHub не слил PR #{release.pr}: {done.why}")
        if release.count(REFUSED) + 1 >= MAX_REFUSED:
            await _back(release, f"GitHub {MAX_REFUSED} раз отказался слить: {done.why}")


async def _landed(gh: GitHub, release: Release, pull: Row) -> None:
    await renew(release.ours)
    rule, merge = release.rule, pull["merge_commit_sha"]
    if pull["head"]["sha"] != release.sha:
        await _back(release, f"слит ({merge}) с коммитом {pull['head']['sha']}, а ОТК принял {release.sha}. Сдайте в "
                             "ОТК то, что слито.")
        return
    commit = await gh.commit(rule, merge)
    if pull["base"]["ref"] != rule.branch or not await gh.merged_as_tested(rule, release.sha, commit):
        await _back(release, f"слит ({merge}), но полный CI проверял не этот код: {rule.branch} изменился перед самым "
                             "слиянием или PR слит иначе. Проверьте выкладку и прод.")
        return
    out = await gh.deployed(rule, commit)
    if out.state == "running":
        return
    if out.state == "green" and out.run:
        for card in release.ours:
            await finish(card, merge=merge, deploy=out.run["id"], link=out.run["html_url"], pull_body=pull.get("body"))
    elif out.state == "red" and out.run:
        await _back(release, f"слит ({merge}), но выкладка не прошла: {out.run['html_url']}. "
                             "На проде прежняя версия. Нужен новый PR с исправлением или повтор выкладки.")
    elif out.state == "over" and out.run:
        await _back(release, f"слит ({merge}), но на проде уже более новая версия, где файлы этого PR изменены или "
                             f"отменены: {out.run['html_url']}. Проверьте, что правка работает.")
    elif utc_naive_now() - at(pull["merged_at"]) > STARTS:
        await _back(release, f"слит ({merge}), но выкладка не началась. На проде прежняя версия.")


async def advance(gh: GitHub) -> None:
    """В каждом репозитории идёт один выпуск: следующий ждёт, пока этот не попадёт на прод или не вернётся."""
    busy: set[str] = set()
    for release in await cards.releases():
        if release.rule.repo in busy:
            continue
        try:
            if await step(gh, release):
                busy.add(release.rule.repo)
        except Exception as exc:
            log.warning("release of %s#%s: %s", release.rule.repo, release.pr, type(exc).__name__)
            if release.ours:  # состояние неизвестно: другой PR вперёд не пускаем
                busy.add(release.rule.repo)
