# Release checklist

## Evidence before promotion

- [ ] Review the exact commit on main. Verify both Compose and Kind jobs on that commit. Require maintainer review of workflow changes.
- [ ] Inspect migration compatibility, dependency licenses, access controls, example configuration and logs. Keep private operator values out of the build context.
- [ ] Exercise the supported integrations on authorized isolated infrastructure before claiming live support. Record versions, scopes, costs and redacted results. The fixture suite does not authenticate to external services.
- [ ] Test restore, credential rotation, stopped-writer reconciliation and rollback in the target environment. Publish known limitations.
- [ ] Protect release tags and configure required reviewers on the GitHub `release` environment before enabling publication.

## Packaging

Run `bash scripts/package.sh 0.1.0-ci` to package the chart and verify its checksum locally. The automated tests never publish packages. The intended publication process uses a maintainer-reviewed semantic version tag on a passing commit reachable from main. Select that tag for the manual **Publish reviewed release** workflow. Reviewers approve the release environment separately. Use a fresh version for each release.

The workflow builds the runtime image with SBOM and provenance attestations, uploads a matching Helm chart and publishes a JSON bundle with the source SHA, artifact digests and chart checksum. It signs each OCI digest using GitHub Actions OIDC and verifies the signer. Check package permissions for the first release. Public source code does not set package visibility. Set each intended GHCR package to public and confirm anonymous access from a clean host.

## Verify before use

Start with the signed bundle digest published by the maintainer. Substitute actual release values. Do not rely on a mutable tag alone.

```bash
set -euo pipefail
owner=favouradesiyan
tag=v0.1.0
bundle="ghcr.io/$owner/agent-factory-release@sha256:REPLACE"
identity="https://github.com/$owner/agent-factory/.github/workflows/release.yml@refs/tags/$tag"
verify() {
  cosign verify --certificate-identity "$identity" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com "$1"
}
verify "$bundle"
oras pull "$bundle"
verify "$(jq -r .image release.json)"
verify "$(jq -r .chart release.json)"
test "$(jq -r .version release.json)" = "${tag#v}"
helm pull "oci://ghcr.io/$owner/charts/agent-factory" --version "${tag#v}"
printf '%s  %s\n' "$(jq -r .chart_sha256 release.json)" "agent-factory-${tag#v}.tgz" | sha256sum --check -
```

Confirm the source SHA and expected repository prefixes. Inspect the SBOM and provenance attached to the image, review the rendered chart, and mirror only approved digests. Test a new pull without GitHub credentials. Record the destination manifest digest after any registry copy. A release is ready only when these checks pass.
