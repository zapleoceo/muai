#!/usr/bin/env bash
# Сценарии пробы на настоящем compose (knowledge-trial-rehearsal.yml): только на отдельной машине, не на проде.
set -uo pipefail
[ "${GITHUB_ACTIONS:-}" = true ] || [ -d /opt/hostedtoolcache ] || { echo "только в CI"; exit 1; }
export ROOT CHECK_S=20 FULL_EVERY=3
S=$ROOT/scripts/knowledge_trial.sh STATE=/var/lib/knowledge-trial CRON=/etc/cron.d/knowledge-trial
db(){ docker exec -i vera3-postgres psql -U vera -d vera -qAt -c "$1" </dev/null; }
modes(){ docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' $(docker ps -q --filter label=com.docker.compose.service=brain-triage) | grep ^KNOWLEDGE_QUEUE= | sort | uniq -c | xargs; }
env_sum(){ sha256sum "$ROOT/infra/.env"; }
until_true(){ local i; for i in $(seq 1 "$1"); do eval "$2" && return 0; sleep 1; done; echo "НЕ ДОЖДАЛИСЬ: $2"; modes; cat "$STATE/guard.log"; exit 1; }
clean(){ [ "$(modes)" = "2 KNOWLEDGE_QUEUE=off" ] && [ ! -e "$CRON" ] && [ ! -e "$STATE/owned" ] && [ "$(env_sum)" = "$ENV_SUM" ] \
  && [ "$(db "select count(*) from pg_class where relname like 'knowledge\_%'")" = 0 ] \
  && [ "$(db "select count(*) from pg_trigger where tgname like 'knowledge%'")" = 0 ] \
  && [ "$(db "select count(*) from schema_migrations where version like '129%'")" = 0 ] \
  && [ "$(db "select count(*) from events where source_event_id like 'baseline-probe-%'")" = 0 ]; }
expect(){ [ "$1" = "$2" ] || { echo "ПЛОХО $3: код $1, ждали $2"; exit 1; }; clean || { echo "ПЛОХО $3: не убрано, $(modes)"; exit 1; }; echo "ХОРОШО $3"; }
shadow='[ "$(modes)" = "2 KNOWLEDGE_QUEUE=shadow" ]'
ENV_SUM=$(env_sum)
(n=0; while sleep 1; do n=$((n+1)); db "insert into events (source, source_event_id, account, category, content_text, entity_hints, metadata, occurred_at, triage_status, importance)
  values ('vera_chat','live-$n','dima','generic','synthetic $n','[]','{}',now(),'done',40)" >/dev/null 2>&1; done) & WRITER=$!
trace(){ docker exec vera3-brain-triage-1 python -c "import asyncio; from vera_shared.db.engine import init_engine; from vera_shared.knowledge.intake import run_pass
async def main():
    await init_engine(); print(await run_pass(200))
asyncio.run(main())" 2>&1 | tail -25; }
trap "kill $WRITER" EXIT

# Первый проход идёт через 3 минуты после запуска копии (KNOWLEDGE_START_DELAY_S).
echo "== спокойная проба, выкладка в это время не проходит"
TRIAL_S=420 bash "$S" start & P=$!
until_true 150 "$shadow"; trace; flock -n /var/lock/vera3-deploy.lock true && { echo "ПЛОХО: замок выкладки свободен"; exit 1; }
wait $P; expect $? 0 "спокойная проба"

echo "== одна копия остановилась"
TRIAL_S=600 bash "$S" start & P=$!
until_true 150 "$shadow"; docker stop -t 2 vera3-brain-triage-2 >/dev/null; wait $P; expect $? 3 "остановленная копия"

echo "== kill -9, убирает cron"
TRIAL_S=600 bash "$S" start & P=$!
until_true 150 "$shadow"; kill -9 $P; wait $P; until_true 300 clean; expect 0 0 "kill -9"

echo "== откат не проходит из-за чужой блокировки, повторяет cron"
TRIAL_S=600 bash "$S" start & P=$!
until_true 150 "$shadow"
db "begin; lock table events in access share mode; select pg_sleep(150); commit" >/dev/null & sleep 1
kill -TERM $P; wait $P; code=$?
[ $code = 1 ] && [ -e "$CRON" ] || { echo "ПЛОХО: несделанный откат дал код $code"; exit 1; }
until_true 400 clean; expect 0 0 "повтор отката"
cat "$STATE/guard.log"; echo "ВСЕ СЦЕНАРИИ ПРОШЛИ"
