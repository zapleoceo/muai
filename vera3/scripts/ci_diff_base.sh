#!/usr/bin/env bash
# Печатает базу диффа для гейтов CI. Вход — переменные окружения воркфлоу:
# The PR payload can lag behind the actual target of the synthetic merge.
# Verify the PR head before using the merge commit's first parent.
set -euo pipefail

HEAD="${CI_HEAD:?CI_HEAD is required}"
if [ "${CI_EVENT:-}" = "pull_request" ]; then
  BASE="${CI_PR_BASE:-}"
  merge_base=
  if [[ -n "${CI_PR_HEAD:-}" && "${GITHUB_REF:-}" =~ ^refs/pull/[0-9]+/merge$ ]]; then
    read -r first second extra <<< "$(git show -s --format=%P "$HEAD")"
    if [[ -n "$first" && "$second" == "$CI_PR_HEAD" && -z "$extra" ]]; then
      BASE="$first"
      merge_base="$first"
    fi
  fi
  if [[ "${CI_PREMERGE:-}" == true && "${GITHUB_BASE_REF:-}" == master ]]; then
    if [ -z "$merge_base" ]; then
      echo '::error::Pre-merge CI requires a verified PR merge ref.' >&2
      exit 1
    fi
    if ! upstream="$(git ls-remote --exit-code origin refs/heads/master)"; then
      echo '::error::Could not verify current master for pre-merge CI.' >&2
      exit 1
    fi
    read -r current _ <<< "$upstream"
    if [ "$merge_base" != "$current" ]; then
      echo "::error::Pre-merge tree is based on $merge_base, but current master is $current. Start a fresh run when the PR is next to merge." >&2
      exit 1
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
