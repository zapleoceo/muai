#!/usr/bin/env bash
# Проба очереди знаний на сервере (docs/knowledge-wiki.md): 129 -> тень -> off -> откат 129.
#   start    замок выкладки, накат, тень на TRIAL_S секунд, проверки; любой исход кончается restore
#   guard    сторож из cron: процесс пробы пропал или вышел срок -> restore
#   restore  off на всех репликах -> откат -> проверка; не вышло -> код 1, тревога, сторож повторит
# Коды start: 0 прошла, 3 остановлена и убрана, 1 не начата или не убрана. Замера нет = остановка.
# Час и ещё 3 минуты: первый проход очереди идёт через KNOWLEDGE_START_DELAY_S после запуска копии.
# .env не меняется: тень включает отдельный compose-файл, обычный `compose up` её выключает.
set -uo pipefail
ROOT=${ROOT:-/var/www/vera3}
STATE=${STATE:-/var/lib/knowledge-trial}
CRON=${CRON:-/etc/cron.d/knowledge-trial}
DEPLOY_LOCK=${DEPLOY_LOCK:-/var/lock/vera3-deploy.lock}
TRIAL_S=${TRIAL_S:-3780} CHECK_S=${CHECK_S:-60} FULL_EVERY=${FULL_EVERY:-5} SPARE_S=${SPARE_S:-600}
LOCK_WAIT_S=${LOCK_WAIT_S:-300} PAUSE_S=${PAUSE_S:-5} MIN_DISK_GB=${MIN_DISK_GB:-12}
# Приставка обязательна: «проход не удался» пишут и другие фоновые циклы brain-triage.
QUEUE_ERRORS='knowledge-queue: (проход не удался|журнал изменений неисправен|потеряно записей)'
INGEST_ERRORS='knowledge_(change|event|queue|cursor|fact)'
REASON=""

say(){ echo "$(date -u +%FT%TZ) $*"; }
stop(){ REASON=$1; exit 3; }
is_number(){ [[ "$1" =~ ^[0-9]+(\.[0-9]+)?$ ]]; }
need(){ is_number "$2" || stop "нет замера: $1"; }
over(){ awk -v a="$1" -v b="$2" 'BEGIN{exit !(a>b)}'; }
psql_in(){ timeout -k 5 "$1" docker exec -i -e PGOPTIONS='-c statement_timeout=15s' vera3-postgres \
  psql -U vera -d vera -q -A -t -v ON_ERROR_STOP=1; }
sql(){ psql_in 20 <<< "$1"; }
compose(){ (cd "$ROOT/infra" && timeout -k 10 180 docker compose "$@" </dev/null); }
replicas(){ timeout 20 docker ps -a --filter label=com.docker.compose.project=vera3 \
  --filter label=com.docker.compose.service=brain-triage --filter label=com.docker.compose.oneoff=False --format '{{.Names}}'; }
# Сколько копий задано в compose; сколько запущено — ещё не ответ.
wanted(){ compose config brain-triage 2>/dev/null | sed -nE 's/^ +replicas: "?([0-9]+)"?$/\1/p'; }
# running, здоровье, режим
replica(){ timeout 20 docker inspect -f '{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}{{range .Config.Env}}
{{.}}{{end}}' "$1" | awk 'NR==1{s=$0} /^KNOWLEDGE_QUEUE=/{sub(/^[^=]*=/,""); m=$0} END{print s, m}'; }
# Все ожидаемые реплики на месте, работают и в нужном режиме.
all_in(){ local names name state count=0
  names=$(replicas) || return 1
  for name in $names; do
    state=$(replica "$name") || return 1
    [[ "$state" =~ ^true\ (healthy|starting|none)\ $1$ ]] || return 1
    count=$((count+1))
  done
  [ "$count" -gt 0 ] && [ "$count" = "$(cat "$STATE/replicas" 2>/dev/null)" ]; }
wait_in(){ local i; for i in $(seq 1 20); do all_in "$1" && return 0; sleep "$PAUSE_S"; done; return 1; }
leftovers(){ sql "select (select count(*) from pg_class c join pg_namespace n on n.oid=c.relnamespace where n.nspname='public'
 and c.relkind in ('r','S') and c.relname in ('knowledge_events','knowledge_queue','knowledge_cursors','knowledge_changes','knowledge_facts','knowledge_change_losses'))
 + (select count(*) from pg_trigger where tgname like 'knowledge\_event\_%') + (select count(*) from pg_proc where proname='knowledge_change_enqueue')
 + (select count(*) from schema_migrations where version='129_knowledge_queue')"; }
disk(){ df -BG --output=avail / | tail -1 | tr -dc 0-9; }
stats(){ compose run --rm -T --no-deps --name knowledge-trial-stats -v "$ROOT/scripts:/scripts:ro" brain-triage \
    python /scripts/knowledge_queue_stats.py 2>/dev/null; local code=$?
  [ $code = 0 ] || timeout 20 docker rm -f knowledge-trial-stats >/dev/null 2>&1; return $code; }
probe(){ psql_in 40 <<'S'
BEGIN; SET LOCAL lock_timeout='2s';
CREATE TEMP TABLE t(ms numeric) ON COMMIT DROP;
DO $$ DECLARE a timestamptz; BEGIN FOR i IN 1..200 LOOP a := clock_timestamp();
INSERT INTO events (source, source_event_id, account, category, content_text, entity_hints, metadata, occurred_at, triage_status, importance)
VALUES ('vera_chat', 'baseline-probe-'||i, 'dima', 'generic', repeat('synthetic baseline probe text ',20), '[]', '{}', now() at time zone 'utc', 'done', 40);
INSERT INTO t VALUES (extract(epoch from clock_timestamp()-a)*1000); END LOOP; END $$;
SELECT round(percentile_cont(0.95) within group (order by ms)::numeric,2) FROM t;
ROLLBACK;
S
}
memory(){ timeout 30 docker stats --no-stream --format '{{.MemUsage}}' "$1" | awk '
  $1 ~ /^[0-9.]+GiB$/ {print int($1*1024); next} $1 ~ /^[0-9.]+MiB$/ {print int($1+0)}'; }
# Транзакция, которая держит замок прохода (INTAKE_LOCK_KEY): обычный приём событий сюда не попадает.
pass_age(){ sql "select coalesce(round(max(extract(epoch from clock_timestamp()-a.xact_start))::numeric,1),0) from pg_stat_activity a
 join pg_locks l on l.pid=a.pid where l.locktype='advisory' and l.classid=0 and l.objid=7340129 and l.granted"; }
# Строк с ошибками в журнале контейнера; журнал не прочитан = ошибка.
log_errors(){ local text; text=$(timeout 30 docker logs --since "$2" "$1" 2>&1) || return 1; grep -cE "$3" <<< "$text" || true; }

# Строки очереди в журнале содержат только тип ошибки и счётчики.
queue_errors(){ timeout 30 docker logs --since "$SINCE" "$1" 2>&1 | grep -E "$QUEUE_ERRORS" | tail -3 | cut -c1-200; }

alarm(){ say "ТРЕВОГА: $1"
  [ -e "$STATE/alarmed" ] && return; touch "$STATE/alarmed"
  local token owner
  token=$(grep ^TELEGRAM_BOT_TOKEN= "$ROOT/infra/.env" | cut -d= -f2-); owner=$(grep ^OWNER_TELEGRAM_ID= "$ROOT/infra/.env" | cut -d= -f2-)
  curl -s -m 10 -o /dev/null -K - --data-urlencode "text=Проба Wiki не убралась сама: $1. Сторож повторяет каждую минуту." <<< "url=https://api.telegram.org/bot$token/sendMessage
data=chat_id=$owner" || true; }

restore(){ local i left facts table
  [ -e "$STATE/owned" ] || { say "пробы нет, убирать нечего"; return 0; }
  for i in 1 2 3; do compose up -d --no-build --no-deps brain-triage >/dev/null 2>&1 && break; sleep "$PAUSE_S"; done
  wait_in off || { alarm "не все копии brain-triage выключены"; return 1; }
  say "выключена на всех копиях"
  stats > "$STATE/final-stats" || say "итоговых счётчиков нет"
  # Только явное «таблицы нет» или «фактов ноль»: молчание базы откат не разрешает.
  table=$(sql "select to_regclass('public.knowledge_facts') is not null") || table=""
  case "$table" in
    f) ;;
    t) facts=$(sql "select count(*) from knowledge_facts") || facts=""
      [ "$facts" = 0 ] || { alarm "в knowledge_facts не пусто (${facts:-нет ответа}), откат не делаю"; return 1; };;
    *) alarm "база не ответила, есть ли knowledge_facts, откат не делаю"; return 1;;
  esac
  for i in 1 2 3 4 5; do psql_in 60 < "$STATE/rollback.sql" && break; sleep "$PAUSE_S"; done
  left=$(leftovers); [ "$left" = 0 ] || { alarm "откат 129 не прошёл, осталось: ${left:-нет ответа}"; return 1; }
  say "129 откачена, остатков 0"
  rm -f "${CRON:?}" "${STATE:?}/owned" "${STATE:?}/deadline" "${STATE:?}/alarmed"; }

finish(){ trap - EXIT; trap '' INT TERM HUP
  say "СТОП: ${REASON:-прервано}"; echo "${REASON:-прервано}" > "$STATE/reason"
  restore || { say "НЕ УБРАНО"; exit 1; }
  is_number "$(probe)" || say "скорость записи после отката не измерена"
  cat "$STATE/final-stats" 2>/dev/null; say КОНЕЦ
  [ "$REASON" = ok ] && exit 0; exit 3; }

take_locks(){ exec 8>"$STATE/run.lock" 9>"$DEPLOY_LOCK" || return 1
  flock -n 8 || return 2; echo $$ > "$STATE/pid"; flock -w "$1" 9 || return 3; }

check_minute(){ local copies names name n bad pg
  while [ "$(date +%s)" -lt "$1" ]; do
    n=$(pass_age); need "длительность прохода" "$n"; over "$n" "$LONGEST" && LONGEST=$n
    over "$n" 3 && stop "проход дольше 3 с: $n"; sleep 1
  done
  all_in shadow || stop "копии brain-triage не все на месте, здоровы и в тени"
  MEMORY=""
  copies=$(replicas) && [ "$(wc -w <<< "$copies")" -eq "$(cat "$STATE/replicas")" ] || stop "нет полного списка brain-triage"
  for name in $copies; do
    n=$(memory "$name"); need "память $name" "$n"; MEMORY+="$name=$n "; over "$n" 200 && stop "память $name $n МБ"
    bad=$(log_errors "$name" "$SINCE" "$QUEUE_ERRORS"); need "журнал $name" "$bad"; [ "$bad" = 0 ] || { queue_errors "$name"; stop "ошибки очереди: $bad"; }
  done
  pg=$(memory vera3-postgres); need "память Postgres" "$pg"; MEMORY+="postgres=$pg"
  over "$pg" 1100 && RAM=$((RAM+1)) || RAM=0; [ $RAM -lt 2 ] || stop "память Postgres $pg МБ"
  names=$(timeout 20 docker ps --filter label=com.docker.compose.project=vera3 --filter label=com.docker.compose.oneoff=False --format '{{.Names}}')
  grep -qx vera3-postgres <<< "$names" || stop "нет списка сервисов"
  for name in $names; do
    bad=$(log_errors "$name" "$SINCE" "$INGEST_ERRORS"); need "журнал $name" "$bad"; [ "$bad" = 0 ] || stop "ошибки приёма в $name: $bad"
  done; }

check_full(){ local p j n age s lost missed size free
  p=$(probe); need "скорость записи" "$p"; over "$p" "$LIMIT" && SLOW=$((SLOW+1)) || SLOW=0
  j=$(sql "select count(*), coalesce(round(extract(epoch from (now() at time zone 'utc')-min(created_at)))::int,0) from knowledge_changes")
  n=${j%|*} age=${j#*|}; need "журнал" "$n"; need "возраст журнала" "$age"
  { [ "$n" -gt 2000 ] || [ "$age" -gt 300 ]; } && LAG=$((LAG+1)) || LAG=0
  s=$(stats) || stop "счётчики очереди не прочитаны"
  lost=$(sed -nE 's/^потеряно записей журнала: ([0-9]+).*/\1/p' <<< "$s"); need "потери" "$lost"
  missed=$(sed -nE 's/^отозвано, но не замечено: ([0-9]+).*/\1/p' <<< "$s"); need "незамеченные отзывы" "$missed"
  size=$(sed -nE 's/^таблицы на диске: ([0-9]+).*/\1/p' <<< "$s"); need "размер таблиц" "$size"
  free=$(disk); need "диск" "$free"; [ "$missed" = 0 ] && MISS=0 || MISS=$((MISS+1))
  say "p95 $p; журнал $n строк, $age с; проход до $LONGEST с; потери $lost, незамеч. $missed; таблицы $size МБ; диск $free ГБ; $MEMORY"
  grep -q 'триггеры: включены' <<< "$s" || stop "триггеры не работают"
  [ "$lost" = 0 ] || stop "потери журнала: $lost"
  [ $SLOW -lt 2 ] || stop "p95 $p выше $LIMIT"
  [ $LAG -lt 2 ] || stop "журнал отстаёт: $n строк, $age с"
  [ $MISS -lt 2 ] || stop "незамеченные отзывы: $missed"
  { [ "$size" -le 150 ] && [ "$free" -ge 10 ]; } || stop "диск: таблицы $size МБ, свободно $free ГБ"; }

refuse(){ say "не начинаю: $1"; exit 1; }
start(){ local names name base end minute=0 next
  mkdir -p "$STATE" && chmod 700 "$STATE" || refuse "нет каталога состояния"
  [ ! -e "$STATE/owned" ] || refuse "прошлая проба не убрана"
  take_locks 0 || refuse "идёт выкладка или другая проба"
  rm -f "${STATE:?}/alarmed" "${STATE:?}/final-stats" "${STATE:?}/reason"
  names=$(replicas) || refuse "нет списка brain-triage"
  base=$(wanted); [[ "$base" =~ ^[1-9][0-9]*$ ]] || refuse "неизвестно, сколько копий brain-triage задано"
  echo "$base" > "$STATE/replicas"
  all_in off || refuse "brain-triage не весь здоров и выключен"
  for name in $names; do timeout 60 docker exec "$name" python -c 'from vera_shared.knowledge.sift import _has_money' </dev/null || refuse "в $name старый код"; done
  [ "$(leftovers)" = 0 ] || refuse "129 уже в базе или база не ответила"
  base=$(disk); is_number "$base" && [ "$base" -ge "$MIN_DISK_GB" ] || refuse "мало диска"
  base=$( (probe; probe; probe) | sort -n | sed -n 2p); is_number "$base" || refuse "нет исходной скорости записи"
  LIMIT=$(awk -v b="$base" 'BEGIN{x=b*1.2; y=b+5; print (x>y)?x:y}')
  cp "$0" "$STATE/trial.sh" && cp "$ROOT/infra/migrations/rollback/129_knowledge_queue.down.sql" "$STATE/rollback.sql" \
    && printf 'services:\n  brain-triage:\n    environment:\n      KNOWLEDGE_QUEUE: shadow\n' > "$STATE/shadow.yml" || refuse "нет места для состояния"
  end=$(( $(date +%s) + TRIAL_S )); echo $((end+SPARE_S)) > "$STATE/deadline"
  # Сторож ставится до первой перемены: переживает kill -9 и перезагрузку сервера.
  printf 'PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\n* * * * * root ROOT=%s STATE=%s CRON=%s DEPLOY_LOCK=%s bash %s/trial.sh guard >> %s/guard.log 2>&1\n' \
    "$ROOT" "$STATE" "$CRON" "$DEPLOY_LOCK" "$STATE" "$STATE" > "$CRON" || refuse "сторож не поставлен"
  touch "$STATE/owned" || { rm -f "${CRON:?}"; refuse "нет отметки пробы"; }
  trap finish EXIT; trap 'REASON=сигнал; exit 3' INT TERM HUP
  say "до пробы p95 $base мс, предел $LIMIT мс, копий $(cat "$STATE/replicas")"
  VERA3_DEPLOY_LOCK_HELD=1 timeout -k 10 120 bash "$ROOT/scripts/apply_migration.sh" "$ROOT/infra/migrations/129_knowledge_queue.sql" </dev/null || stop "миграция не прошла"
  SINCE=$(date -u +%FT%TZ)
  compose -f docker-compose.yml -f "$STATE/shadow.yml" up -d --no-build --no-deps brain-triage >/dev/null 2>&1 || stop "тень не поднялась"
  wait_in shadow || stop "тень включилась не на всех копиях"
  say "тень включена"
  LONGEST=0 RAM=0 SLOW=0 LAG=0 MISS=0 MEMORY=""
  while [ "$(date +%s)" -lt "$end" ]; do
    next=$(( $(date +%s) + CHECK_S )); minute=$((minute+1)); check_minute "$next"
    [ $((minute % FULL_EVERY)) != 0 ] || check_full
  done
  REASON=ok; exit 0; }

guard(){ local deadline pid
  [ -e "$STATE/owned" ] || { rm -f "${CRON:?}"; exit 0; }
  deadline=$(cat "$STATE/deadline" 2>/dev/null); is_number "$deadline" || deadline=0
  if ! flock -n "$STATE/run.lock" true; then
    [ "$(date +%s)" -gt "$deadline" ] || exit 0
    pid=$(cat "$STATE/pid"); say "срок вышел, останавливаю процесс $pid"
    grep -qaE 'knowledge_trial|trial\.sh' "/proc/$pid/cmdline" 2>/dev/null && kill -9 "$pid"; sleep "$PAUSE_S"
  fi
  echo $(( $(date +%s) + SPARE_S )) > "$STATE/deadline"
  take_locks "$LOCK_WAIT_S" || { [ $? = 2 ] || alarm "замок выкладки занят"; exit 1; }
  say "процесса пробы нет, убираю"; restore; }

case "${1:-}" in
  start|guard) "$1";;
  restore) mkdir -p "$STATE"; take_locks "$LOCK_WAIT_S" || { say "занято: идёт проба или выкладка"; exit 1; }; restore;;
  *) echo "usage: knowledge_trial.sh start|guard|restore" >&2; exit 2;;
esac
