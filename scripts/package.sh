#!/usr/bin/env bash
set -euo pipefail
version=${1:?provide a semantic version}
bash scripts/version.sh "$version"
mkdir -p dist
helm package charts/agent-factory --version "$version" --app-version "$version" -d dist
(
  cd dist
  sha256sum "agent-factory-$version.tgz" > checksums.txt
  sha256sum --check checksums.txt
)
