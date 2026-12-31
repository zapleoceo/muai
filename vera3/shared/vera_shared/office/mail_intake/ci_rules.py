"""Чистые правила ветки CI: будить ли, какие ссылки ищем в карточках, что написать."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any
from urllib.parse import quote

from vera_shared.office.mail_intake.ci_github import FAILED, RunFacts

PROJECTS = {"zapleoceo/muai": "Vera", "zapleoceo/sim": "SIM", "zapleoceo/aibroker": "AIbroker"}
# Итог, после которого по письму о сбое делать нечего. Остальные итоги вне FAILED — `not_failure`:
# cancelled и stale — прогон снят (новым коммитом, человеком, GitHub), код не проверен и не сломан;
# action_required ждёт разрешения владельца репозитория; neutral и skipped — не сбой.
SUCCEEDED, SUPERSEDED = "succeeded", "superseded_by_green"


def skip_reason(run: RunFacts, newest: RunFacts | None) -> str | None:
    """None — падение актуально и его надо разнести; иначе причина, почему не будим."""
    if run.status != "completed":
        return "pending"
    if run.conclusion == "success":
        return SUCCEEDED
    if run.conclusion not in FAILED:
        return "not_failure"
    if newest is not None and newest.run_id != run.run_id and newest.conclusion == "success":
        return SUPERSEDED
    return None


def ci_key(run: RunFacts) -> str:
    return f"{legacy_key(run)}:{run.head_sha}"


def legacy_key(run: RunFacts) -> str:
    return f"ci:{run.repo}:{run.run_id}:{run.run_attempt}"


def parse_key(key: str) -> tuple[str, int, int, str | None] | None:
    match = re.fullmatch(r"ci:([a-z0-9_.-]+/[a-z0-9_.-]+):([1-9]\d{0,18}):([1-9]\d{0,8})(?::([0-9a-f]{40}))?", key)
    return (match[1], int(match[2]), int(match[3]), match[4]) if match else None


def verified_targets(repo: str, run_id: int, attempt: int, sha: str, prs: Iterable[int]) -> set[str]:
    base = f"https://github.com/{repo}"
    run = f"{base}/actions/runs/{run_id}"
    return {run, f"{run}/attempts/{attempt}", f"{base}/commit/{sha}", *(f"{base}/pull/{n}" for n in prs)}


def targets(run: RunFacts, prs: Iterable[int]) -> set[str]:
    return verified_targets(run.repo, run.run_id, run.run_attempt, run.head_sha, prs)


def _normal(url: str) -> str:
    url = url.partition("#")[0].partition("?")[0].removesuffix("/").lower()
    return re.sub(r"(/pull/\d+)/(files|commits|checks)$", r"\1", url)


def refers_to(refs: Iterable[Mapping[str, Any]] | None, wanted: set[str]) -> bool:
    for ref in refs or ():
        value = ref.get("ref") if isinstance(ref, Mapping) else None
        if isinstance(value, str) and _normal(value) in wanted:
            return True
    return False


def start_ref(run: RunFacts) -> str | None:
    """Где не запускается: workflow и ветка. Новый коммит с той же поломкой идёт в ту же карточку."""
    if not run.never_started or not run.head_branch:
        return None
    workflow = run.path.partition("@")[0].rsplit("/", 1)[-1] or run.workflow_id  # бывает «a.yml@ветка»
    return (f"https://github.com/{run.repo}/actions/workflows/{workflow}"
            f"?query={quote(f'branch:{run.head_branch}', safe='')}")


def concerns(refs: Iterable[Mapping[str, Any]] | None, run: RunFacts, wanted: set[str]) -> bool:
    """Карточка об этом падении: общая ссылка или тот же незапускающийся workflow на той же ветке."""
    refs, start = list(refs or ()), start_ref(run)
    return refers_to(refs, wanted) or start is not None and any(
        isinstance(ref, Mapping) and ref.get("ref") == start for ref in refs)


def live_holder(holder: str | None, lease_until: datetime | None, now: datetime) -> str | None:
    return holder if holder and lease_until and lease_until > now else None


def project_of(repo: str) -> str:
    return PROJECTS.get(repo, repo.split("/", 1)[1])


def task_id_for(run: RunFacts, prs: tuple[int, ...]) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", run.repo.split("/", 1)[1])[:24].strip("-")
    where = f"pr{prs[0]}" if prs else re.sub(r"[^a-z0-9]+", "-", (run.head_branch or "push")
                                              .lower())[:32].strip("-")
    return f"ci-{name}-{where}-{run.run_id}"


def _headline(run: RunFacts, outside: str | None = None) -> str:
    if outside:
        return "Выкладка остановилась, правка ни при чём"
    return "CI не запустился" if run.never_started else "Упал CI"


REPAIR_FAILURE = "Разобрать падение CI по ссылке на прогон и починить."


def next_action(run: RunFacts, outside: str | None = None) -> str:
    if outside:
        return f"Устранить причину: {outside}. Правку не отменять, после этого повторить упавшее задание."
    if run.never_started:
        return ("Открыть прогон по ссылке: GitHub пишет там причину. Проверить файл workflow, вызываемые "
                "общие workflow, раннеры и оплату Actions, починить и добиться запуска.")
    return REPAIR_FAILURE


def _revert_hint(run: RunFacts, outside: str | None) -> str:
    """Упало уже после слияния: какую правку отменить, если её не чинят новым PR."""
    if outside:
        return (f"Причина: {outside}. Отменять правку не нужно. Слитую сервером он выложит повторно сам, "
                "каждые 15 минут. Слитую вручную: повторите упавшее задание.\n")
    if run.event != "push" or run.head_branch not in ("master", "main") or run.never_started:
        return ""
    if run.server_merged and run.run_attempt == 1:
        return ("Правку слил сервер. Он сам повторит упавшие задания один раз, после второго падения сам решит, отменять ли. "
                "До его ответа в карточке ничего не отменяйте.\n")
    return (f"Правка уже слита. Почините новым PR или отмените через PR: git revert -m 1 {run.head_sha}. "
            "Миграции базы назад не откатывать.\n")


def summary(run: RunFacts, prs: tuple[int, ...], jobs: tuple[str, ...],
            outside: str | None = None) -> str:
    """Только факты GitHub API: репозиторий, PR, workflow, SHA, упавшие задания, ссылка."""
    where = ", ".join(f"PR #{n}" for n in prs) or (run.head_branch or run.event)
    detail = (f"Ни одно задание не создано, журнала нет. Файл: {run.path or '—'}" if run.never_started
              else f"Упавшие задания: {', '.join(jobs) or '—'}")
    return (f"{_headline(run, outside)} · {run.repo} · {where} · {run.name or run.event} · {run.head_sha[:12]} · "
            f"{run.conclusion}\n{detail}\n{_revert_hint(run, outside)}"
            f"{run.url}/attempts/{run.run_attempt}")


def card_title(run: RunFacts, prs: tuple[int, ...], outside: str | None = None) -> str:
    where = f"PR #{prs[0]}" if prs else (run.head_branch or run.event)
    return f"{_headline(run, outside)}: {run.repo} {where} — {run.name or run.event}"[:500]


def card_refs(run: RunFacts, prs: tuple[int, ...]) -> list[dict[str, str]]:
    base = f"https://github.com/{run.repo}"
    refs = [{"kind": "url", "ref": f"{base}/pull/{n}"} for n in prs]
    refs.append({"kind": "url", "ref": f"{run.url}/attempts/{run.run_attempt}"})
    refs.append({"kind": "url", "ref": f"{base}/commit/{run.head_sha}"})
    if start := start_ref(run):
        refs.append({"kind": "url", "ref": start})
    return refs
