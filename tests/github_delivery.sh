#!/usr/bin/env bash
# Use a throwaway local repository and a Python interpreter with the project dependencies.
set -euo pipefail
repo=$(mktemp -d)
trap 'rm -rf "$repo"' EXIT
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
git init -q -b main "$repo"
git -C "$repo" config user.name "CI Fixture"
git -C "$repo" config user.email "fixture@example.invalid"
echo 'ready = False' > "$repo/service.py"
git -C "$repo" add service.py
git -C "$repo" commit -qm 'Base service'
base=$(git -C "$repo" rev-parse main)
git -C "$repo" switch -qc factory/readiness
echo 'ready = True' > "$repo/service.py"
git -C "$repo" commit -qam 'Enable readiness'
head=$(git -C "$repo" rev-parse factory/readiness)
git -C "$repo" merge-base --is-ancestor "$base" "$head"
test "$(git -C "$repo" diff --name-only main..factory/readiness)" = service.py
"$@" - "$base" "$head" < tests/github_delivery.py
test "$(git -C "$repo" rev-parse main)" = "$base"
test "$(git -C "$repo" branch --merged main --list factory/readiness)" = ""
