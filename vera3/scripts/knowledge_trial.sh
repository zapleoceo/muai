#!/usr/bin/env bash
# Проба очереди знаний: 129 -> shadow на MINUTES минут -> off -> откат. Любой превышенный предел останавливает раньше.
# Пределы: vera3/docs/knowledge-wiki.md. Запуск: nohup bash /var/www/vera3/scripts/knowledge_trial.sh > /root/knowledge-trial.log 2>&1 &
set -uo pipefail
ROOT=/var/www/vera3; ENV=$ROOT/infra/.env; MINUTES=${MINUTES:-60}; STARTED=0; REASON=""
exec 9>/run/knowledge-trial.lock; flock -n 9 || { echo "уже идёт"; exit 1; }
say(){ echo "$(date -u +%T) $*"; }
sql(){ docker exec -i vera3-postgres psql -U vera -d vera -A -t -v ON_ERROR_STOP=1 -c "$1" </dev/null; }
dc(){ (cd "$ROOT/infra" && docker compose "$@" </dev/null 2>&1 | tail -3); }
probe(){ docker exec -i vera3-postgres psql -U vera -d vera -q -A -t -v ON_ERROR_STOP=1 <<'S'
BEGIN; SET LOCAL statement_timeout='20s'; SET LOCAL lock_timeout='2s';
CREATE TEMP TABLE t(ms numeric) ON COMMIT DROP;
DO $$ DECLARE a timestamptz; BEGIN FOR i IN 1..200 LOOP a := clock_timestamp();
INSERT INTO events (source, source_event_id, account, category, content_text, entity_hints, metadata, occurred_at, triage_status, importance)
VALUES ('vera_chat', 'baseline-probe-'||i, 'dima', 'generic', repeat('synthetic baseline probe text ',20), '[]', '{}', now() at time zone 'utc', 'done', 40);
INSERT INTO t VALUES (extract(epoch from clock_timestamp()-a)*1000); END LOOP; END $$;
SELECT round(percentile_cont(0.95) within group (order by ms)::numeric,2) FROM t;
ROLLBACK;
S
}
mem(){ docker stats --no-stream --format '{{.Name}} {{.MemUsage}}' vera3-postgres vera3-brain-triage-1 vera3-brain-triage-2 | sed -E 's#([0-9.]+)GiB /.*#\1 G#; s#([0-9.]+)MiB /.*#\1 M#' | awk '{printf "%s=%d ", $1, ($3=="G")?$2*1024:$2}'; }
over(){ awk -v a="$1" -v b="$2" 'BEGIN{exit !(a>b)}'; }
stats(){ (cd "$ROOT/infra" && timeout 120 docker compose run --rm -T --no-deps -v "$ROOT/scripts:/scripts:ro" brain-triage python /scripts/knowledge_queue_stats.py </dev/null 2>/dev/null); }
pass_age(){ sql "select coalesce(round(max(extract(epoch from clock_timestamp()-a.xact_start))::numeric,1),0) from pg_stat_activity a where a.xact_start is not null and exists (select 1 from pg_locks l where l.pid=a.pid and l.locktype='relation' and l.relation=to_regclass('public.knowledge_cursors'))"; }
finish(){ trap - EXIT INT TERM HUP
  [ "$STARTED" = 1 ] || exit 1
  say "СТОП: ${REASON:-прервано}"; echo "== итог"; stats
  sed -i '/^KNOWLEDGE_QUEUE=/d' "$ENV"; dc up -d --no-build --no-deps brain-triage
  for i in $(seq 1 20); do [ "$(docker exec vera3-brain-triage-1 printenv KNOWLEDGE_QUEUE </dev/null)" = off ] && break; sleep 3; done
  for i in 1 2 3 4 5; do docker exec -i vera3-postgres psql -U vera -d vera -q < "$ROOT/infra/migrations/rollback/129_knowledge_queue.down.sql" && break; sleep 5; done
  say "режим $(docker exec vera3-brain-triage-1 printenv KNOWLEDGE_QUEUE </dev/null), таблиц $(sql "select count(*) from pg_tables where tablename like 'knowledge%'"), триггеров $(sql "select count(*) from pg_trigger where tgname like 'knowledge_event%'"), учёт 129: $(sql "select count(*) from schema_migrations where version like '129%'")"
  say "p95 после отката $(probe) мс; $(mem); диск $(df -BG --output=avail / | tail -1)"; echo КОНЕЦ; exit 0; }
trap finish EXIT INT TERM HUP

[ "$(sql "select count(*) from pg_tables where tablename like 'knowledge%'")" = 0 ] || { say "таблицы уже есть"; exit 1; }
grep -q '^KNOWLEDGE_QUEUE=' "$ENV" && { say "режим уже задан в .env"; exit 1; }
grep -q _has_money "$ROOT/shared/vera_shared/knowledge/sift.py" || { say "на сервере нет #683"; exit 1; }
[ "$(df -BG --output=avail / | tail -1 | tr -dc 0-9)" -ge 12 ] || { say "мало диска"; exit 1; }
BASE=$( (probe; probe; probe) | sort -n | sed -n 2p); [ -n "$BASE" ] || { say "нет исходного p95"; exit 1; }
LIMIT=$(awk -v b="$BASE" 'BEGIN{x=b*1.2; y=b+5; print (x>y)?x:y}')
say "до пробы: p95 $BASE мс, предел $LIMIT; $(mem)"
cp -p "$ENV" "$ENV.bak-knowledge-$(date -u +%Y%m%d%H%M)"; STARTED=1
bash "$ROOT/scripts/apply_migration.sh" "$ROOT/infra/migrations/129_knowledge_queue.sql" || { REASON="миграция не прошла"; exit; }
say "129 накатана, off: p95 $(probe) мс"
[ -z "$(tail -c1 "$ENV")" ] || echo >> "$ENV"
echo 'KNOWLEDGE_QUEUE=shadow' >> "$ENV"; dc up -d --no-build --no-deps brain-triage
SINCE=$(date -u +%FT%TZ); slow=0; lag=0; miss=0; ram=0; longest=0; sleep 20
[ "$(docker exec vera3-brain-triage-1 printenv KNOWLEDGE_QUEUE </dev/null)" = shadow ] || { REASON="тень не включилась"; exit; }
say "тень включена"
for minute in $(seq 1 "$MINUTES"); do
  END=$((SECONDS+55))
  while [ $SECONDS -lt $END ]; do a=$(pass_age); over "${a:-0}" "$longest" && longest=$a; over "${a:-0}" 3 && { REASON="проход дольше 3 с: $a"; exit; }; sleep 1; done
  M=$(mem); pg=$(grep -oE 'postgres=[0-9]+' <<< "$M" | tr -dc 0-9)
  for t in $(grep -oE 'triage-[12]=[0-9]+' <<< "$M" | cut -d= -f2); do over "$t" 200 && { REASON="память brain-triage $t МБ"; exit; }; done
  over "${pg:-9999}" 1100 && ram=$((ram+1)) || ram=0; [ $ram -lt 2 ] || { REASON="память Postgres $pg МБ"; exit; }
  bad=$(for c in vera3-brain-triage-1 vera3-brain-triage-2; do docker logs --since "$SINCE" $c 2>&1 </dev/null; done | grep -cE 'проход не удался|неисправен|потеряно записей')
  [ "$bad" = 0 ] || { REASON="ошибки очереди в журнале: $bad"; exit; }
  bad=$(for c in vera3-postgres vera3-gateway vera3-ingestor-gmail vera3-ingestor-telegram vera3-ingestor-slack vera3-dispatcher vera3-bot-telegram vera3-mcp vera3-dashboard; do docker logs --since "$SINCE" $c 2>&1 </dev/null; done | grep -c 'knowledge_')
  [ "$bad" = 0 ] || { REASON="ошибки приёма с knowledge_: $bad"; exit; }
  [ "$(docker ps --filter name=vera3-brain-triage --filter health=unhealthy -q | wc -l)" = 0 ] || { REASON="brain-triage нездоров"; exit; }
  [ $((minute % 5)) = 0 ] || continue
  p=$(probe); over "${p:-9999}" "$LIMIT" && slow=$((slow+1)) || slow=0
  J=$(sql "select count(*), coalesce(round(extract(epoch from (now() at time zone 'utc')-min(created_at)))::int,0) from knowledge_changes"); n=${J%|*}; age=${J#*|}
  { [ "${n:-9999}" -gt 2000 ] || [ "${age:-9999}" -gt 300 ]; } && lag=$((lag+1)) || lag=0
  S=$(stats); lost=$(sed -nE 's/^потеряно записей журнала: ([0-9]+).*/\1/p' <<< "$S"); missed=$(sed -nE 's/^отозвано, но не замечено: ([0-9]+).*/\1/p' <<< "$S")
  size=$(sed -nE 's/^таблицы на диске: ([0-9]+).*/\1/p' <<< "$S"); free=$(df -BG --output=avail / | tail -1 | tr -dc 0-9)
  [ "${missed:-1}" = 0 ] && miss=0 || miss=$((miss+1))
  say "мин $minute: p95 $p; журнал $n строк, $age с; проход до $longest с; потери ${lost:-?}, незамеч. ${missed:-?}; таблицы ${size:-?} МБ; диск $free ГБ; $M; $(grep '^архив' <<< "$S")"
  [ $slow -lt 2 ] || { REASON="p95 $p выше $LIMIT"; exit; }
  [ $lag -lt 2 ] || { REASON="журнал отстаёт: $n строк, $age с"; exit; }
  [ $miss -lt 2 ] || { REASON="незамеченные отзывы: ${missed:-нет ответа}"; exit; }
  [ "${lost:-0}" = 0 ] || { REASON="потери журнала $lost"; exit; }
  grep -q 'НЕ РАБОТАЮТ' <<< "$S" && { REASON="триггеры не работают"; exit; }
  [ "${size:-0}" -le 150 ] && [ "$free" -ge 10 ] || { REASON="диск: таблицы $size МБ, свободно $free ГБ"; exit; }
done
REASON="прошло $MINUTES минут, пределы не превышены"
