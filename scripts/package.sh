#!/usr/bin/env bash
# Create a chart with the same version as the release tag.
set -euo pipefail
version=${1:?provide a semantic version}
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[a-zA-Z0-9.-]+)?$ ]]
mkdir -p dist
helm package charts/agent-factory --version "$version" --app-version "$version" -d dist
sha256sum "dist/agent-factory-$version.tgz" > dist/checksums.txt
sha256sum --check dist/checksums.txt
