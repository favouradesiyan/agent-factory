#!/usr/bin/env bash
# Exercise actual packaging and the GitHub CLI arguments without external writes.
set -euo pipefail
tmp=$(mktemp -d "$PWD/.rehearse.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
ln -s "$PWD/scripts" "$PWD/charts" "$tmp/"
cd "$tmp"
export PATH="$tmp:$PATH" GITHUB_REPOSITORY_OWNER=Example GITHUB_REPOSITORY=Example/agent-factory
export MOCK_SHA=$(git rev-parse HEAD)
cat > gh <<'MOCK'
#!/usr/bin/env bash
set -eu
if [[ "$1" == api && "$2" == "repos/Example/agent-factory/commits/$GITHUB_REF" ]]; then
  echo "$MOCK_SHA"
  exit 0
fi
[[ "$1" == release && "$2" == create ]]
printf '%s\n' "$@" > ../args
MOCK
chmod +x gh
for bad in v1.0.0 1.2 01.0.1 1.02.3 0.1.00 1.0.0- 1.0.0-a..b 1.0.0-01 1.0.0+build '1.0.0/rc'; do
  if bash scripts/version.sh "$bad" 2>/dev/null; then exit 1; fi
done
digest=sha256:$(printf 'a%.0s' {1..64})
export BUNDLE="ghcr.io/example/agent-factory-release@$digest"
for version in 0.1.0 0.1.0-alpha.1; do
  export GITHUB_REF="refs/tags/v$version"
  bash scripts/package.sh "$version"
  chart="agent-factory-$version.tgz"
  helm show chart "dist/$chart" | grep -Fx "version: $version"
  jq -cn --arg v "$version" --arg sha "$MOCK_SHA" --arg digest "$digest" \
    --arg chart_sha "$(cut -d' ' -f1 dist/checksums.txt)" \
    '{version:$v,source:$sha,image:("ghcr.io/example/agent-factory@"+$digest),
      chart:("ghcr.io/example/charts/agent-factory@"+$digest),chart_sha256:$chart_sha}' > dist/release.json
  bash scripts/release-draft.sh
  (cd dist && sha256sum --check checksums.txt)
  for flag in --verify-tag --draft --generate-notes "v$version" "$chart" checksums.txt release.json; do
    grep -Fxq -- "$flag" args
  done
  if [[ "$version" == *-* ]]; then
    grep -Fxq -- --prerelease args
  elif grep -Fxq -- --prerelease args; then
    exit 1
  fi
  rm args
  if MOCK_SHA=moved bash scripts/release-draft.sh; then exit 1; fi
  echo changed >> "dist/$chart"
  if bash scripts/release-draft.sh >/dev/null 2>&1; then exit 1; fi
  test ! -e args
done
