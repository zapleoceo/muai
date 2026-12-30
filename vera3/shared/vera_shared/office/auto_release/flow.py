"""Один шаг выпуска одного PR. Всё, что уже сделано, видно по GitHub и записанным шагам, поэтому повтор безопасен."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from vera_shared.office.auto_release import cards, undo
from vera_shared.office.auto_release.cards import (
    CI,
    MERGED,
    MERGING,
    REFUSED,
    Release,
    finish,
    note,
    renew,
    take,
)
from vera_shared.office.auto_release.github import GitHub, at
from vera_shared.office.auto_release.steps import back, ci_ready, no_right
from vera_shared.room.task_errors import TaskBusy
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)
Row = dict[str, Any]

#: отказов GitHub слить PR подряд, после которых решает разработчик
MAX_REFUSED = 5
#: сколько ждать начала выкладки после слияния
STARTS = timedelta(minutes=20)
#: слияние в этот срок после своей просьбы считается своим: ответ GitHub теряется, если бота перезапустили
ANSWER = timedelta(minutes=1)


async def step(gh: GitHub, release: Release) -> None:
    rule = release.rule
    pull = await gh.pull(rule, release.pr)
    if release.ours:
        await renew(release.ours)
        if pull.get("merged"):
            if _unrecorded(release, pull):
                await note(release.ours, MERGED, f"PR #{release.pr} слит, жду выкладку. Запись восстановлена по GitHub",
                           merge=pull["merge_commit_sha"])
                return
            await _landed(gh, release, pull)
            return
    elif pull["state"] != "open" or pull["draft"]:
        return  # черновик не сдан, а слитое человеком он и закрывает
    if any([await take(card) for card in release.cards if not card.ours]) or not release.ours:
        return  # карточки сменили аренду, продолжит следующий такт
    if pull["base"]["ref"] != rule.branch:
        await back(release, f"направлен в {pull['base']['ref']}, а выкладка идёт из {rule.branch}. Верните ветку "
                            "назначения и сдайте PR снова.")
    elif pull["state"] != "open":
        await back(release, "закрыт без слияния.")
    elif pull["draft"] and not release.step(CI):
        await back(release, "переведён в черновик. Сдайте его, когда он будет готов.")
    elif pull.get("mergeable") is False:
        await back(release, f"конфликт с {rule.branch}. Влейте {rule.branch} в ветку и сдайте PR снова.")
    elif await ci_ready(gh, release, pull, CI) and pull.get("mergeable"):
        await _merge(gh, release, pull["head"]["sha"])


def _unrecorded(release: Release, pull: Row) -> bool:
    """Слил сервер, а записать не успел: просил слить этот же коммит, отказа не было, слияние вышло сразу после."""
    asked, refused = release.step(MERGING), release.step(REFUSED)
    if release.step(MERGED) or asked is None or refused and refused.at >= asked.at:
        return False
    waited = at(pull["merged_at"]) - asked.at  # GitHub отдаёт время без долей секунды
    return asked.data["sha"] == pull["head"]["sha"] and timedelta(seconds=-2) <= waited <= ANSWER


async def _merge(gh: GitHub, release: Release, sha: str) -> None:
    rule = release.rule
    try:
        await note(release.ours, MERGING, f"Сливаю PR #{release.pr} на {sha}", sha=sha)
    except TaskBusy as exc:
        log.info("merge of %s#%s waits: %s", rule.repo, release.pr, exc)
        return
    done = await gh.merge(rule, release.pr, sha)
    if done.state == "done":
        await note(release.ours, MERGED, f"PR #{release.pr} слит, жду выкладку", merge=done.sha)
    elif done.state == "denied":
        await no_right(rule, "слить PR", done.why, "Contents: Read and write")
    else:
        await note(release.ours, REFUSED, f"GitHub не слил PR #{release.pr}: {done.why}")
        if release.count(REFUSED) + 1 >= MAX_REFUSED:
            await back(release, f"GitHub {MAX_REFUSED} раз отказался слить: {done.why}")


async def _landed(gh: GitHub, release: Release, pull: Row) -> None:
    rule, merge = release.rule, pull["merge_commit_sha"]
    if release.step(cards.REVERT):
        await undo.revert(gh, release, pull)
        return
    if pull["base"]["ref"] != rule.branch:
        await back(release, f"слит ({merge}) в {pull['base']['ref']}, а выкладка идёт из {rule.branch}.")
        return
    if said := await gh.why_no_deploy(rule, release.pr):
        for card in release.ours:
            await finish(card, merge=merge, said=said, pull_body=pull.get("body"))
        return
    out = await gh.deployed(rule, merge)
    if out.state == "running":
        return
    if out.state == "green" and out.run:
        await _deployed(gh, release, pull, out.run)
    elif out.state == "red" and out.run:
        await undo.failed(gh, release, pull, out, undo.DEPLOY)
    elif out.state == "outside" and out.run:
        await undo.outside(gh, release, pull, out)
    elif out.state == "over" and out.run:
        await back(release, f"слит ({merge}), но на проде уже версия без этой правки: {out.run['html_url']}. "
                            "Её отменили или вернули прежнюю версию.")
    elif utc_naive_now() - at(pull["merged_at"]) > STARTS:
        if out.run:
            await back(release, f"слит ({merge}), но выкладка не подтверждена: {out.run['conclusion']} {out.run['html_url']}")
        else:
            await back(release, f"слит ({merge}), но выкладка не началась. На проде прежняя версия.")


async def _deployed(gh: GitHub, release: Release, pull: Row, deploy: Row) -> None:
    """Прод обновлён. Карточка закрывается, когда зелёный и полный прогон после слияния, если он в репозитории есть."""
    said = f"выкладка подтверждена: {deploy['html_url']}"
    if release.rule.after:
        full = await gh.checked(release.rule, pull["merge_commit_sha"])
        if full.state == "red":
            await undo.failed(gh, release, pull, full, undo.FULL_RUN)
            return
        # от конца выкладки: в muai прогон запускает она, а сама она часто ждёт очереди дольше STARTS
        if full.state == "none" and utc_naive_now() - at(deploy["updated_at"]) > STARTS:
            reason = f"не дал итога: {full.run['conclusion']} {full.run['html_url']}" if full.run else "не начался"
            await back(release, f"слит и выложен ({pull['merge_commit_sha']}), но полный прогон после слияния {reason}. "
                                "Запустите его и проверьте результат.")
        if full.state != "green":
            return
        said += f". Полный прогон: {full.run['html_url']}"
    for card in release.ours:
        await finish(card, merge=pull["merge_commit_sha"], deploy=deploy["id"], said=said,
                     pull_body=pull.get("body"))


async def advance(gh: GitHub) -> None:
    """Готовые PR идут подряд, сбой одного не мешает остальным."""
    for release in await cards.releases():
        try:
            await step(gh, release)
        except Exception as exc:
            log.warning("release of %s#%s: %s", release.rule.repo, release.pr, type(exc).__name__)
