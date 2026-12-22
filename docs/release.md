# Release checklist

## Evidence before promotion

- [ ] Review the exact commit on main. Verify both Compose and Kind jobs on that commit. Require maintainer review of workflow changes.
- [ ] Inspect migration compatibility, dependency licenses, access controls, example configuration and logs. Keep private operator values out of the build context.
- [ ] Exercise the supported integrations on authorized isolated infrastructure before claiming live support. Record versions, scopes, costs and redacted results. The fixture suite does not authenticate to external services.
- [ ] Test restore, credential rotation, stopped-writer reconciliation and rollback in the target environment. Publish known limitations.
- [ ] Protect release tags and configure required reviewers on the GitHub `release` environment before enabling publication.

## Rehearse without publishing

Run `bash tests/release.sh` from a Git checkout with Bash, Helm, jq and sha256sum. It packages a stable version and a prerelease, uses synthetic registry digests and substitutes a local recorder for the GitHub CLI. It checks the draft arguments, tag movement, version format and tampered chart rejection. The rehearsal creates no tags, uploads or releases. Both PR and main CI run it with read-only permissions.

For just the chart, run `bash scripts/package.sh 0.1.0-alpha.1`. Verify it with `(cd dist && sha256sum --check checksums.txt)`. Use `MAJOR.MINOR.PATCH` with an optional prerelease suffix such as `-alpha.1`. Omit build metadata so the image and chart can use exactly the same OCI tag. Keep the version within 128 characters.

## Set up once

1. In repository settings, protect `v*` tags against unauthorized creation, deletion and updates. Restrict the `release` environment to release tags and configure required reviewers. Review the workflows and which principals can write the three GHCR packages. Leave the Actions repository variable `RELEASE_ENABLED` unset until those controls are ready. Set it to `true` when authorizing releases. Unset it to stop new runs at validation.
2. Confirm the repository token has access to publish its packages. The signing job requests package write access and OIDC. A separate job can write a draft GitHub release and read the published chart. No personal registry token is required.
3. Decide who will review and promote the draft. Public source does not set package visibility. Check all three package visibility settings on the first release.

## Cut a version after qualification

1. Choose an unused version. Select the reviewed main commit whose push CI passed. Create and push a protected tag such as `v0.1.0-alpha.1` at that commit only when ready to publish.
2. Open **Actions → Publish reviewed release → Run workflow** and select that tag. Confirm the source SHA in the environment review. The workflow checks the tag and main CI, serializes attempts for that tag and refuses existing package versions.
3. **Approving the environment uploads packages to GHCR.** The workflow builds the runtime image with SBOM and provenance, uploads a matching Helm chart and a JSON digest manifest, and signs and verifies all three OCI artifacts. The GitHub release remains a draft. The draft job fetches the published chart and verifies its checksum against the signed manifest before attaching the chart, `release.json` and `checksums.txt`.
4. Review the generated notes, migration guidance, known limitations, signed digest references and prerelease flag. On a clean host verify anonymous access to all three packages and run the checks below. Download the draft assets together for `sha256sum --check checksums.txt`. Publish the GitHub draft manually only after review.

## Failure and rollback

If a tag moved, stop and investigate. If the registry already contains part of the version, leave the existing artifacts intact, record the failed attempt and choose a fresh version after fixing the cause. If only the draft step failed, check for a partially created draft and reconcile its assets against the verified manifest. Rerun only the failed job if the draft does not exist. Never overwrite a tag to retry.

To roll back, retrieve the last approved bundle by digest and verify it below. Confirm schema compatibility and follow [database and deployment recovery](operations.md). Use the previous chart and image digest or the previously verified Helm revision. Check readiness and a test conversation before reopening intake.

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
