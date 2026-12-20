#!/usr/bin/env bash
# Forced command for the Vera release key. The SSH argument is a commit, never a command.
set -euo pipefail

valid_target() {
    [[ "$1" =~ ^[0-9a-f]{40}$ ]]
}

deploy_checkout() {
    local target="$1" deployed
    echo "--- git fetch ---"
    git fetch --quiet origin master
    if ! git merge-base --is-ancestor "$target" origin/master; then
        echo "Commit $target is not on origin/master." >&2
        return 13
    fi
    if ! git merge-base --is-ancestor HEAD "$target"; then
        echo "Commit $target does not contain the current checkout." >&2
        return 14
    fi
    git reset --hard --quiet "$target"
    VERA3_DEPLOY_LOCK_HELD=1 bash vera3/infra/deploy.sh || return $?
    deployed=$(git rev-parse HEAD)
    if [[ "$deployed" != "$target" ]]; then
        echo "Verified checkout differs from $target." >&2
        return 18
    fi
    echo "deployed-sha: $deployed"
}

main() {
    local target="${SSH_ORIGINAL_COMMAND:-}"
    if ! valid_target "$target"; then
        echo "Expected a full 40-hex release commit." >&2
        return 2
    fi
    exec 9>/var/lock/vera3-deploy.lock || return 17
    if ! flock -n 9; then
        echo "Another Vera release holds the deployment lock." >&2
        return 15
    fi
    cd /var/www/muai-checkout
    deploy_checkout "$target"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
    main
fi
