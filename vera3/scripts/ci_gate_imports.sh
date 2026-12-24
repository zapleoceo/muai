#!/usr/bin/env bash
# Длинные импорты без Python: ruff (I001) требует разбить `from … import`, если строка длиннее
# 88 знаков, а в vera3/shared — 100. Только изменённые файлы. В CI это же проверяет ci_gate_ruff.sh.
#
#   bash ci_gate_imports.sh BASE HEAD
set -euo pipefail
BASE="${1:?BASE}"; HEAD="${2:?HEAD}"

bad=0
while IFS= read -r file; do
  limit=88; case "$file" in vera3/shared/*) limit=100 ;; esac
  git show "$HEAD:$file" | awk -v file="$file" -v limit="$limit" '
    { sub(/\r$/, "") }
    /^from [^ ]+ import [^(#]+$/ && length($0) > limit {
      printf "%s:%d: импорт длиннее %d знаков, разбей в скобках: одно имя на строке, после каждого запятая\n", file, NR, limit
      found = 1 }
    END { exit found }' || bad=1
done < <(git diff --name-only --diff-filter=AMR "$BASE" "$HEAD" -- 'vera3/*.py')
exit "$bad"
