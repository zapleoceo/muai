"""Стенд выкладки: настоящие deploy_entrypoint.sh, deploy.sh и git, подставные docker, rsync и flock.

Подставной docker хранит состояние в файлах: теги образов, образ каждого контейнера, учёт миграций.
Сломанная версия задаётся файлом `broken`: шлюз на таком образе не отвечает.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

VERA3 = Path(__file__).resolve().parents[1]
SCRIPTS = ("infra/deploy.sh", "infra/deploy_verify.sh", "infra/deploy_cleanup.sh", "infra/deploy_rollback.sh",
           "infra/deploy_rolling.sh", "scripts/ci_deploy_services.py", "scripts/ci_release_images.py",
           "infra/prune/retention.sh",
           "infra/deploy_detached.sh", "infra/deploy_lock.sh", "scripts/private_log.sh", "scripts/migration_scan.py",
           "scripts/migration_lib.sh", "scripts/apply_migration.sh", "scripts/apply_pending_migrations.sh",
           "scripts/check_migrations.sh", "scripts/rollback_release.sh",
           "scripts/pre_migration_backup.sh", "scripts/pre_migration_prune.sh", "scripts/vera-backup.sh")
MIGRATIONS = "vera3/infra/migrations"

_DOCKER = r"""#!/bin/bash
S="__STATE__"
echo "$*" >> "$S/calls"
image_id() { cat "$S/tags/${1/:/@}" 2>/dev/null || cat "$S/tags/$1@latest" 2>/dev/null; }
fail() { [ -f "$S/fail_$1" ]; }
case "$*" in
  "compose config --format json") echo '{"name":"vera3","services":{"gateway":{"build":{"dockerfile":"services/gateway/Dockerfile"}},"worker":{"build":{"dockerfile":"services/gateway/Dockerfile"}},"postgres":{"image":"pgvector/pgvector:pg16"}}}' ;;
  "compose config --hash "*) printf 'gateway cfg\nworker cfg\n' ;;
  "compose ps --all --quiet "*) echo "${@: -1}" ;;
  "inspect gateway"|"inspect worker")
    s="$2"
    printf '{"Id":"%s","Name":"%s","Image":"%s","Config":{"Labels":{"com.docker.compose.config-hash":"cfg"}},"State":{"Status":"running","StartedAt":"2026-12-29T00:00:00Z"}}' "$s" "$s" "$(cat "$S/containers/$s")" | sed 's/^/[/;s/$/]/' ;;
  "compose config --services") printf 'gateway\nworker\n' ;;
  "login "*) cat > "$S/token"; echo "$DOCKER_CONFIG" > "$S/docker_config"; [ -d "$DOCKER_CONFIG" ] && ! fail login ;;
  "pull "*)
    fail pull && exit 1
    if fail pull_once; then unlink "$S/fail_pull_once"; exit 1; fi
    if fail hang; then echo $$ > "$S/hung"; while :; do sleep 0.2; done; fi
    fail big_build && echo 3221225472 > "$S/free"
    ref="${@: -1}"; mkdir -p "$S/pulled"; cat "$S/next" > "$S/pulled/${ref##*:}" ;;
  "compose up"*)
    fail hang_up && kill -HUP $PPID
    if fail slow; then touch "$S/swapping"; while [ ! -f "$S/client_gone" ]; do sleep 0.1; done; fi
    if fail up && cmp -s "$S/tags/vera3-gateway@latest" "$S/next"; then exit 1; fi
    if fail restore && ! cmp -s "$S/tags/vera3-gateway@latest" "$S/next"; then exit 1; fi
    for s in gateway worker; do cat "$S/tags/vera3-$s@latest" > "$S/containers/$s"; done ;;
  "compose ps -aq "*) echo "${@: -1}" ;;
  "compose ps -a "*) for s in gateway worker; do printf '%s\t%s\trunning\timg\n' $s $s; done ;;
  "ps --format "*) echo vera3-postgres ;;
  *pg_table_size*) cat "$S/db_size" ;;
  "exec vera3-postgres pg_dump "*)
    fail slow_dump && sleep 60
    fail empty_dump && exit 0
    echo "PGDMP row-of-a-table"
    if fail dump; then echo "row-of-a-table" >&2; exit 1; fi
    fail cut_dump || echo END ;;
  "exec -i vera3-postgres pg_restore -l") cat > /dev/null
    fail toc && exit 1
    echo "4; 0 5 TABLE DATA public schema_migrations vera" ;;
  "exec -i vera3-postgres pg_restore -f /dev/null") grep -qx END ;;
  "ps -q "*) ls "$S/containers" ;;
  "inspect -f "*com.docker.compose.oneoff*) echo False ;;
  "inspect -f "*com.docker.compose.service*) printf '%s\t%s\tvera3-%s\n' "$4" "$(cat "$S/containers/$4")" "$4" ;;
  "inspect -f {{.Config.Image}} "*) echo "vera3-$4" ;;
  "inspect -f {{.Image}} "*) cat "$S/containers/$4" ;;
  "inspect "*) ;;
  "image inspect "*) image_id "${@: -1}" ;;
  "tag ghcr.io/"*) cat "$S/pulled/${2##*:}" > "$S/tags/${3/:/@}" ;;
  "tag "*) id=$(image_id "$2") || id=$2; echo "$id" > "$S/tags/${3/:/@}" ;;
  "images "*) fail images && exit 1; ls "$S/tags" | grep '@rollback-' | tr '@' ':'; : ;;
  "rmi ghcr.io/"*) unlink "$S/pulled/${2##*:}" ;;
  "rmi "*) fail rmi && exit 1; unlink "$S/tags/${2/:/@}" ;;
  "exec vera3-gateway "*) ! grep -qxF "$(cat "$S/containers/gateway")" "$S/broken" ;;
  *to_regclass*) fail db && exit 2; echo t ;;
  *"SELECT version FROM schema_migrations") fail db && exit 2; cat "$S/ledger" ;;
  *"SELECT EXISTS"*) echo f ;;
  *"INSERT INTO schema_migrations"*) sed "s/.*VALUES ('\([^']*\)'.*/\1/" <<< "${@: -1}" >> "$S/ledger" ;;
  *indisvalid*) ;;
  *"VERBOSITY=verbose")
    sql=$(cat); echo "containers: $(cat "$S/containers/gateway") sql: $sql" >> "$S/sql"
    [[ "$sql" != *BOOM* ]] ;;
esac
"""
# Последние два аргумента: источник/ и приёмник/. Копия без --delete стенду достаточна.
_RSYNC = """#!/bin/bash
a=("$@"); n=${#a[@]}
cp -r "${a[n-2]}." "${a[n-1]}"
"""


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True, encoding="utf-8").strip()


class Stack:
    def __init__(self, root: Path) -> None:
        self.origin, self.checkout = root / "origin", root / "checkout"
        self.target, self.state, self.bin = root / "target", root / "state", root / "bin"
        for path in (self.origin, self.target, self.state / "tags", self.state / "containers", self.bin):
            path.mkdir(parents=True)
        for name, body in (("docker", _DOCKER.replace("__STATE__", self.state.as_posix())),
                           ("rsync", _RSYNC), ("flock", "#!/bin/bash\nexit ${TEST_LOCK_BUSY:-0}\n"),
                           ("vera-nas-backup-ready", f"#!/bin/bash\n[ ! -f '{self.state.as_posix()}/fail_nas_guard' ]\n"),
                           ("findmnt", "#!/bin/bash\necho cifs\n"),
                           ("df", f"#!/bin/bash\necho Avail; cat '{self.state.as_posix()}/free'\n")):
            (self.bin / name).write_bytes(body.encode())
            (self.bin / name).chmod(0o755)
        for name in ("broken", "ledger"):
            (self.state / name).write_bytes(b"")
        git(self.origin, "init", "-q", "-b", "master")
        for key, value in (("user.email", "ci@example.test"), ("user.name", "CI"), ("core.autocrlf", "false")):
            git(self.origin, "config", key, value)
        for name in SCRIPTS:
            (self.origin / "vera3" / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(VERA3 / name, self.origin / "vera3" / name)
        self.first = self.commit("v1", {"001_base": "SELECT 1;"})
        git(root, "clone", "-q", "-c", "core.autocrlf=false", str(self.origin), str(self.checkout))
        git(self.checkout, "update-ref", "refs/vera3/deployed", self.first)
        shutil.copytree(self.checkout / "vera3", self.target, dirs_exist_ok=True)
        self.set("ledger", "001_base")
        self.set("free", str(17 * 1024**3))
        self.set("db_size", str(3 * 1024**3))
        for service in ("gateway", "worker"):
            self.set(f"tags/vera3-{service}@latest", "img-v1")
            self.set(f"containers/{service}", "img-v1")

    def set(self, name: str, value: str) -> None:
        (self.state / name).write_bytes(f"{value}\n".encode())

    def get(self, name: str) -> list[str]:
        path = self.state / name
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def commit(self, version: str, migrations: dict[str, str] | None = None) -> str:
        """Новая версия кода; её сборка даёт образ img-<version>."""
        (self.origin / "vera3" / "VERSION").write_bytes(version.encode())
        folder = self.origin / MIGRATIONS
        folder.mkdir(parents=True, exist_ok=True)
        for name, sql in (migrations or {}).items():
            (folder / f"{name}.sql").write_bytes(f"{sql}\n".encode())
        git(self.origin, "add", "--all")
        git(self.origin, "commit", "-qm", version)
        self.set("next", f"img-{version}")
        return git(self.origin, "rev-parse", "HEAD")

    def _env(self, **extra: str) -> dict[str, str]:
        return {**os.environ, "PATH": f"{self.bin.as_posix()}{os.pathsep}{os.environ['PATH']}",
               "CHECKOUT_DIR": self.checkout.as_posix(), "TARGET_DIR": self.target.as_posix(),
               "LOCK_FILE": (self.state / "lock").as_posix(), "SETTLE_S": "0", "GATEWAY_TRIES": "1", "PULL_RETRY_S": "0",
               "TODAY": "2026-12-25",
               "PYTHON": Path(sys.executable).as_posix(), "DEPLOY_LOG_DIR": (self.state / "logs").as_posix(),
               "PRE_MIGRATION_NAS_ROOT": self.state.as_posix(),
               "PRE_MIGRATION_NAS_LOCK": (self.state / "nas-lock").as_posix(),
               "PRE_MIGRATION_DIR": (self.state / "copies").as_posix(), **extra}

    def _bash(self, script: str, *args: str, token: str = "", **extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", "-c", script, "bash", *args], cwd=self.checkout, env=self._env(**extra),
                              capture_output=True, text=True, encoding="utf-8", timeout=120, input=token)

    def deploy(self, sha: str, **extra: str) -> subprocess.CompletedProcess[str]:
        entrypoint = (VERA3 / "infra" / "deploy_entrypoint.sh").as_posix()
        return self._bash('source "$1"; deploy_checkout "$2"', entrypoint, sha, **extra)

    def deploy_and_lose_client(self, sha: str) -> int:
        """Клиент закрывает канал посреди подмены контейнеров. Возвращает код выкладки."""
        self.set("fail_slow", "")
        entrypoint = (VERA3 / "infra" / "deploy_entrypoint.sh").as_posix()
        proc = subprocess.Popen(["bash", "-c", 'source "$1"; deploy_checkout "$2"', "bash", entrypoint, sha],
                                cwd=self.checkout, env=self._env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + 100
        while not (self.state / "swapping").exists():
            assert proc.poll() is None and time.monotonic() < deadline, "до подмены не дошло"
            time.sleep(0.1)
        proc.stdout.close()
        (self.state / "client_gone").touch()
        return proc.wait(timeout=120)

    def rollback(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        script = (self.checkout / "vera3/scripts/rollback_release.sh").as_posix()
        return self._bash('bash "$@"', script, *args, **extra)

    def verify_only(self, **extra: str) -> subprocess.CompletedProcess[str]:
        return self._bash('bash "$1" --verify-only', (self.target / "infra/deploy.sh").as_posix(), **extra)

    def running(self) -> set[str]:
        return {self.get(f"containers/{name}")[0] for name in ("gateway", "worker")}

    def latest(self) -> set[str]:
        return {self.get(f"tags/vera3-{name}@latest")[0] for name in ("gateway", "worker")}

    def tree(self) -> str:
        return (self.target / "VERSION").read_text(encoding="utf-8")

    def ref(self, name: str) -> str:
        done = subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/vera3/{name}"],
                              cwd=self.checkout, capture_output=True, text=True)
        return done.stdout.strip()

    def rollback_tags(self) -> set[str]:
        return {p.name.split("@rollback-")[1] for p in (self.state / "tags").glob("*@rollback-*")}
