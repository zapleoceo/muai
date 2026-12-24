#!/usr/bin/env bash
# Собирает готовые PR в одну ветку release/* и открывает общий PR. Ничего не сливает в master.
#   bash vera3/scripts/release_train.sh 585:<полный SHA> 593:<полный SHA> …
# Каждый SHA — тот, что прошёл проверку. Сдвинулась ветка или есть конфликт — PR пропускается.
# Весь пакет один раз проходит CI. Дальше общий PR сливается ТОЛЬКО merge-коммитом:
# тогда выкладка узнаёт проверенный код и не гоняет тесты заново (ci_reuse_tests.py).
set -euo pipefail

[ $# -gt 0 ] || { echo "usage: release_train.sh PR:SHA [PR:SHA …]"; exit 2; }
for item in "$@"; do
  [[ "$item" =~ ^[0-9]+:[0-9a-f]{40}$ ]] || { echo "нужен вид PR:полный-SHA, получено: $item"; exit 2; }
done
[ -z "$(git status --porcelain)" ] || { echo "рабочая копия не чистая"; exit 2; }

REMOTE="${TRAIN_REMOTE:-origin}"
git fetch -q "$REMOTE" master
BRANCH="release/$(date -u +%Y%m%d-%H%M%S)"
BASE="$(git rev-parse FETCH_HEAD)"
git switch -q --no-track -c "$BRANCH" "$BASE"

TAKEN=""
SKIPPED=""
for item in "$@"; do
  pr="${item%%:*}"; sha="${item#*:}"
  # Последний коммит называет только API: refs/pull отстаёт на десятки минут (#581). Нет ответа — PR не берётся.
  # REST, а не gh pr view: GraphQL в облачной сессии закрыт.
  head="$(gh api "repos/{owner}/{repo}/pulls/$pr" --jq .head.sha 2>/dev/null)" || head=""
  if [ "$head" != "$sha" ]; then
    SKIPPED="$SKIPPED"$'\n'"- #$pr: ветка сдвинулась или GitHub не ответил, проверенный $sha не подтверждён"
  elif ! git fetch -q "$REMOTE" "$sha"; then
    SKIPPED="$SKIPPED"$'\n'"- #$pr: коммит $sha не получен"
  elif git merge -q --no-ff -m "Merge PR #$pr" "$sha" >/dev/null 2>&1; then
    TAKEN="$TAKEN"$'\n'"- #$pr @ $sha"
  else
    git merge --abort
    SKIPPED="$SKIPPED"$'\n'"- #$pr: конфликт с master или с другим PR пакета"
  fi
done

[ -z "$SKIPPED" ] || echo "Не вошли:$SKIPPED"
[ -n "$TAKEN" ] || { echo "пакет пуст"; exit 1; }
echo "Вошли:$TAKEN"

# Выкладка миграции не накатывает: код пакета #602 вышел раньше своей миграции 128.
MIGRATIONS="$(git diff --name-only --diff-filter=A "$BASE" HEAD -- 'vera3/infra/migrations/*.sql' ":(exclude)vera3/infra/migrations/rollback/*")"
# Пометка deferred-until (check_migrations.sh): миграцию накатывают после слияния, в своё окно. Срок прошёл — уже не отложена.
BEFORE=""
DEFERRED=""
while IFS= read -r file; do
  [ -n "$file" ] || continue
  until="$(sed -nE 's/^-- deferred-until: ([0-9]{4}-[0-9]{2}-[0-9]{2}).*/\1/p' "$(git rev-parse --show-toplevel)/$file" | head -n 1)"
  if [ -n "$until" ] && [[ ! "$(date -u +%F)" > "$until" ]]; then
    DEFERRED="$DEFERRED"$'\n'"- $file"
  else
    BEFORE="$BEFORE"$'\n'"- $file"
  fi
done <<< "$MIGRATIONS"
if [ -n "$BEFORE" ]; then
  TAKEN="$TAKEN"$'\n\n'"Миграции, накатить на сервере ДО слияния (apply_migration.sh):$BEFORE"
  echo "Миграции, накатить ДО слияния:$BEFORE"
fi
if [ -n "$DEFERRED" ]; then
  TAKEN="$TAKEN"$'\n\n'"Отложенные миграции, до слияния НЕ накатывать, срок и порядок в файле:$DEFERRED"
  echo "Отложенные миграции, до слияния НЕ накатывать:$DEFERRED"
fi
[ "${TRAIN_DRY_RUN:-0}" != 1 ] || exit 0

# Замечания DOT приходят в ревью GitHub, а не в комнату: #636 вышел через три минуты после непрочитанного BLOCK.
echo "Все ревью проверенных SHA, прочитайте до слияния и ещё раз перед ним:"
for item in "$@"; do
  echo "#${item%%:*}:"
  gh api --paginate "repos/{owner}/{repo}/pulls/${item%%:*}/reviews" \
    --jq ".[] | select(.commit_id == \"${item#*:}\") | \"\(.submitted_at) \(.body)\"" || echo "ревью не прочитаны"
done

# Гейт имён сравнивает весь пакет: PR мог пройти свой CI, а в пакете #637 упал.
GATES="$(bash "$(dirname "${BASH_SOURCE[0]}")/preflight.sh" --quick --base "$BASE" 2>&1)" || {
  grep -E 'error|FAIL' <<< "$GATES" || tail -n 20 <<< "$GATES"
  echo "быстрые проверки не прошли, ветка $BRANCH не отправлена"; exit 1; }

git push -q "$REMOTE" "HEAD:refs/heads/$BRANCH"
gh pr create --base master --head "$BRANCH" --title "release: пакет ${BRANCH#release/}" \
  --body "Общий выпуск проверенных PR. Сливать только merge-коммитом, не squash.$TAKEN"
echo "После зелёного CI: gh pr merge <номер> --merge --match-head-commit $(git rev-parse HEAD)"
[ -z "$SKIPPED" ] || echo "ВНИМАНИЕ, не вошли:$SKIPPED"
