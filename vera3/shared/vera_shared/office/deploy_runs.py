"""Workflow identities shared by release and receipt readers without switch configuration."""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

GITHUB_OWNER = "zapleoceo"


@dataclass(frozen=True)
class Rule:
    """ci и deploy: файлы workflow проверки PR и выкладки. None: в проекте такого нет, ждать нечего.
    full: начало имени задания с тестами, которого нет в прогоне черновика. Прогон без него слияния не разрешает.
    None: достаточно любого успешного прогона PR.
    after: имя (run-name) полного прогона основной ветки после слияния. None: такого прогона ещё нет.
    paths: файлы, правка которых запускает выкладку, как `paths` в workflow. None: любые.
    ci_paths: CI этого репозитория запускают те же файлы."""
    repo: str
    branch: str
    ci: str | None = None
    deploy: str | None = None
    full: str | None = None
    after: str | None = None
    paths: str | None = None
    ci_paths: bool = False

    def skips_deploy(self, files: Iterable[str]) -> bool:
        """Ни один файл выкладку не запускает, ждать её нечего."""
        return self.paths is not None and not any(re.fullmatch(self.paths, name) for name in files)


RULES = {rule.repo: rule for rule in (
    Rule("muai", "master", "deploy", "deploy", after="Full tests of master",
         paths=r"vera3/(?!docs/.*\.md$).+|\.github/workflows/deploy\.yml", ci_paths=True),
    Rule("AIbroker", "master", "deploy", "deploy", "affected", after="Full tests of master"),
    Rule("sniffer", "master", "quality", "deploy", "ruff · mypy · pytest"),
    Rule("veranda_my", "main", "ci", "deploy", "MCP на MariaDB"),
    Rule("sim", "main", "ci", "ci"),
    Rule("academy", "main", "ci"),
    Rule("zapleo.com", "main", "deploy", "deploy", paths=r"(?!.*\.md$|docs/|\.archive/).+"),
    Rule("Webworms", "main"),
)}


def is_deploy_run(repo: str, run: Mapping[str, object]) -> bool:
    """A post-deploy regression and its superseded dispatch share the deployment workflow."""
    if run.get("event") != "workflow_dispatch":
        return run.get("event") == "push"
    key = repo.removeprefix(GITHUB_OWNER + "/").casefold()
    rule = next((rule for name, rule in RULES.items() if name.casefold() == key), None)
    if not rule or not rule.after:
        return True
    return run.get("display_title") not in (rule.after, "Superseded background dispatch")


