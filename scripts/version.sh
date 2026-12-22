#!/usr/bin/env bash
# The same value must be usable as a SemVer version and an OCI tag.
set -euo pipefail
version=${1:?provide a version without the v prefix}
number='(0|[1-9][0-9]*)'
part="($number|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
pattern="^$number\.$number\.$number(-$part(\.$part)*)?$"
if [[ ${#version} -gt 128 || ! "$version" =~ $pattern ]]; then
  echo 'Expected MAJOR.MINOR.PATCH with an optional prerelease suffix' >&2
  exit 1
fi
