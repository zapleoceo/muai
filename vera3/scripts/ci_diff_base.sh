#!/usr/bin/env bash
# Печатает базу диффа для гейтов CI. Вход — переменные окружения воркфлоу:
# The PR payload can lag behind the actual target of the synthetic merge.
# Verify the PR head before using the merge commit's first parent.
set -euo pipefail

HEAD="${CI_HEAD:?CI_HEAD is required}"
if [ "${CI_EVENT:-}" = "pull_request" ]; then
  BASE="${CI_PR_BASE:-}"
  if [[ -n "${CI_PR_HEAD:-}" && "${GITHUB_REF:-}" =~ ^refs/pull/[0-9]+/merge$ ]]; then
    read -r first second extra <<< "$(git show -s --format=%P "$HEAD")"
    if [[ -n "$first" && "$second" == "$CI_PR_HEAD" && -z "$extra" ]]; then
      BASE="$first"
    fi
  fi
else
  BASE="${CI_BEFORE:-}"
fi
if [ -z "$BASE" ] || [ "$BASE" = "0000000000000000000000000000000000000000" ] \
   || ! git cat-file -e "${BASE}^{commit}" 2>/dev/null; then
  BASE="$(git rev-parse --verify "${HEAD}~1" 2>/dev/null || git rev-parse --verify "${HEAD}^{commit}")"
fi
echo "$BASE"
