#!/usr/bin/env bash
# Дамп таблиц графа и пробное восстановление — перед merge_graph_duplicates.py --apply.
# Запуск на сервере: bash /var/www/vera3/scripts/graph_backup_check.sh
# Базу vera только читает. Временная БД — с уникальным именем; удаляется только
# та, что создал этот запуск. Любая ошибка обрывает скрипт без строки «OK».
set -euo pipefail

PG=${PG_CONTAINER:-vera3-postgres}
DIR=${REPORT_DIR:-/var/lib/vera3-reports}
TABLES="entities entity_aliases entity_avatars memberships relationships identity_nodes
        merge_suggestions event_entities entity_nicknames voice_speaker_map connection_suppressions"
STAMP=$(date -u +%Y%m%d_%H%M%S)_$$
DUMP=$DIR/graph-before-$STAMP.dump
SCRATCH=vera_restore_$STAMP

mkdir -p "$DIR"
[ ! -e "$DUMP" ] || { echo "$DUMP уже есть" >&2; exit 1; }
args=()
for t in $TABLES; do args+=(-t "public.$t"); done
(umask 077; docker exec "$PG" pg_dump -U vera -d vera -Fc "${args[@]}" > "$DUMP")

# createdb падает, если имя занято, — тогда trap ещё не стоит и чужая БД цела
docker exec "$PG" createdb -U vera "$SCRATCH"
trap 'docker exec "$PG" dropdb -U vera "$SCRATCH"' EXIT

docker exec "$PG" pg_dump -U vera -d vera -s \
  | docker exec -i "$PG" psql -q -v ON_ERROR_STOP=1 -U vera -d "$SCRATCH" > /dev/null
docker exec -i "$PG" pg_restore -U vera -d "$SCRATCH" \
  --data-only --disable-triggers --exit-on-error < "$DUMP"

# сверка с самим дампом, а не с живой базой: она меняется, пока идёт проверка
for t in $TABLES; do
  want=$(docker exec -i "$PG" pg_restore --data-only -t "$t" -f - < "$DUMP" \
    | awk '/^COPY /{on=1; next} /^\\\.$/{on=0} on{n++} END{print n+0}')
  got=$(docker exec "$PG" psql -v ON_ERROR_STOP=1 -U vera -d "$SCRATCH" -Atc "SELECT count(*) FROM public.$t")
  echo "$t dump=$want restored=$got"
  [ "$want" = "$got" ] || { echo "расхождение в $t" >&2; exit 1; }
done
echo "OK $DUMP"
