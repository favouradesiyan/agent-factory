#!/usr/bin/env bash
# Run after signing. Consume the exact manifest and chart from the publishing job.
set -euo pipefail
[[ "$GITHUB_REF" == refs/tags/v* ]] || exit 1
version=${GITHUB_REF#refs/tags/v}
bash scripts/version.sh "$version"
owner=$(printf '%s' "$GITHUB_REPOSITORY_OWNER" | tr '[:upper:]' '[:lower:]')
root="ghcr.io/$owner"
source_sha=$(git rev-parse HEAD)
bundle_repo="$root/agent-factory-release"
[[ "$BUNDLE" =~ ^ghcr\.io/[a-z0-9-]+/agent-factory-release@sha256:[a-f0-9]{64}$ ]] || exit 1
[[ "${BUNDLE%@*}" == "$bundle_repo" ]] || exit 1
cd dist
jq -e --arg v "$version" --arg sha "$source_sha" --arg root "$root" '
  def pinned($repo): startswith($repo + "@") and
    (ltrimstr($repo + "@") | test("^sha256:[a-f0-9]{64}$"));
  .version == $v and .source == $sha and
  (.image | pinned($root + "/agent-factory")) and
  (.chart | pinned($root + "/charts/agent-factory")) and
  (.chart_sha256 | test("^[a-f0-9]{64}$"))
' release.json >/dev/null
chart="agent-factory-$version.tgz"
printf '%s  %s\n' "$(jq -r .chart_sha256 release.json)" "$chart" > checksums.txt
sha256sum --check checksums.txt
sha256sum release.json >> checksums.txt
args=(--draft --verify-tag --generate-notes --title "Agent Factory v$version")
if [[ "$version" == *-* ]]; then args+=(--prerelease); fi
notes=$(printf 'Source commit %s\n\nSigned bundle %s\n\nImage %s\n\nChart %s' \
  "$source_sha" "$BUNDLE" "$(jq -r .image release.json)" "$(jq -r .chart release.json)")
[[ "$(gh api "repos/$GITHUB_REPOSITORY/commits/$GITHUB_REF" --jq .sha)" == "$source_sha" ]] || exit 1
gh release create "v$version" "${args[@]}" --notes "$notes" "$chart" checksums.txt release.json
