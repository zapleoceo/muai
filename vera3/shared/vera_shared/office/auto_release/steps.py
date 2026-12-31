"""Общие шаги выпуска и отмены: возврат карточки, CI, нехватка прав."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from vera_shared.office.auto_release import NAME
from vera_shared.office.auto_release.cards import Release, give_back, note
from vera_shared.office.auto_release.config import Rule
from vera_shared.office.auto_release.github import GitHub, at
from vera_shared.office.executors.broker_alerts import post_alert
from vera_shared.timeutil import utc_naive_now

log = logging.getLogger(__name__)

#: прогонов, которые сервер запускает сам: снятый прогон требует нового
MAX_RUNS = 20
#: сколько ждать, пока GitHub покажет запрошенный прогон
APPEARS = timedelta(minutes=10)


async def back(release: Release, reason: str, *, urgent: bool = False, prefer_author: bool = False) -> None:
    log.warning("release of %s#%s stopped: %s", release.rule.repo, release.pr, reason.partition("\n")[0])
    for card in release.ours:
        await give_back(card, f"PR #{release.pr}: {reason}", urgent=urgent, prefer_author=prefer_author)


async def no_right(rule: Rule, what: str, why: str, right: str) -> None:
    await post_alert(f"auto-release-denied:{rule.repo}:{right.partition(':')[0]}", NAME,
                     f"GitHub не дал серверу {what} в {rule.repo}: {why}. Токену Офиса нужно право "
                     f"{right} на этот репозиторий.")


async def ci_ready(gh: GitHub, release: Release, pull: dict[str, Any], mark: str) -> bool:
    """CI на текущем SHA этого PR зелёный. Нет прогона: запустить. Красный: вернуть карточку."""
    rule, sha = release.rule, pull["head"]["sha"]
    if rule.ci is None:
        return not pull["draft"]
    ci = await gh.pull_ci(rule, sha)
    if ci.state == "green" and not pull["draft"]:
        return True
    if ci.state == "running":
        return False
    if ci.run is None and not pull["draft"] and await gh.skips_ci(rule, pull["number"]):
        return True
    whose = "" if pull["number"] == release.pr else f"отмена PR #{pull['number']}: "
    if ci.state == "red" and ci.run:
        await back(release, f"{whose}CI красный на {sha}.\n{await gh.why_red(rule, pull['number'], ci.run)}",
                   prefer_author=pull["number"] == release.pr)
        return False
    asked = release.step(mark)
    fresh = bool(ci.run and asked and at(ci.run["created_at"]) >= asked.at)
    if asked and not fresh and not pull["draft"] and utc_naive_now() - asked.at < APPEARS:
        return False
    if release.count(mark) >= MAX_RUNS:
        await back(release, f"{whose}CI не дал итога за {MAX_RUNS} запуска.")
        return False
    await note(release.ours, mark, f"Запускаю CI PR #{pull['number']}", sha=sha)
    await gh.start_ci(pull)
    return False
