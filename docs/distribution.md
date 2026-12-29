# Signed releases

## Install version 0.1.2

For a prebuilt Python package, use Python 3.12 or later on Linux or macOS. [Download the release](https://github.com/the-peretz/PR-History-Collector/releases/tag/v0.1.2) and [verify the files](#verify-a-release). In the download directory, create an isolated environment and install the wheel with the portal extra.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install './pr_collector-0.1.2-py3-none-any.whl[portal]'
portal-api
```

The console listens on [loopback](http://127.0.0.1:8080/). Use a private working directory and read the one-time secret from `.portal/bootstrap.secret` in a second terminal. For the collector alone, omit `[portal]`. Additional extras are `mcp` and `pgvector`. The [PyPI release](https://pypi.org/project/pr-collector/0.1.2/) has the same wheel and source hashes. Install it with `python -m pip install 'pr-collector[portal]==0.1.2'`.

Before upgrading S3 deployments, [update index permissions](performance.md). The 0.1.2 image uses Alpine with musl. Rebuild any custom native extensions against musl and use `/bin/sh` for shell commands. The service retains UID and GID 10001 and the same volume paths.

For a prebuilt container, use Docker on Linux or Docker Desktop. The [published image](https://github.com/users/the-peretz/packages/container/package/pr-history-collector) supports anonymous pulls on Linux AMD64 and ARM64. Run this in a terminal and leave it open while exploring.

```sh
docker run --rm --name pr-history-portal -p 127.0.0.1:8080:8080 \
  -e PORTAL_HOST=0.0.0.0 -e PORTAL_STATE_DIR=/state/private -e DATA_DIR=/history/private \
  -v prhc-state:/state -v prhc-history:/history \
  ghcr.io/the-peretz/pr-history-collector:0.1.2
```

In a second private terminal, run `docker exec pr-history-portal cat /state/private/bootstrap.secret` to get the one-time secret. Create the administrator at [the console](http://127.0.0.1:8080/). Stop the container with Ctrl+C. The two named volumes retain the account and collected history. [Docker Compose](../deploy/docker/README.md) also supports building from the checkout.

## Publish from main

Set a new three-part numeric version in `pyproject.toml`, update `uv.lock` and the changelog, and merge to main. Wait for **Collector checks** on the push commit. From a checkout with an authenticated GitHub CLI, run

```sh
gh workflow run release.yml --ref main
```

**Signed release** checks the current main commit against successful push runs of `ci.yml`. It creates a lightweight tag with a leading `v`, attaches the wheel, sdist, full source ZIP, Python inventory and SHA256SUMS, and signs their provenance. A separate job pushes Linux amd64 and arm64 images to GHCR with the numeric version and `latest` tags and signs the multi-platform index digest. The runtime includes `/app/LICENSE` and dependency license files installed under `/app/.venv`.

Allow the workflow to write releases, GHCR packages and attestations and obtain an OIDC token. For an existing package, grant this repository Actions write access to that package. After first publication, check package visibility and enable public access for anonymous pulls.

## Verify a release

Use a fresh directory, a recent authenticated GitHub CLI, Docker with Buildx, and Bash. Choose the version and compare the displayed commit to the reviewed main commit before continuing.

```bash
set -euo pipefail
repo=the-peretz/PR-History-Collector
version=0.1.2
sha=$(gh api "repos/$repo/git/ref/tags/v$version" --jq .object.sha)
echo "$sha"
```

Verify the signed checksum file before reading it. On macOS, use `shasum -a 256 -c SHA256SUMS` for the checksum step.

```bash
gh release download "v$version" --repo "$repo"
verify() {
  gh attestation verify "$1" --repo "$repo" \
    --signer-workflow "$repo/.github/workflows/release.yml" \
    --source-ref refs/heads/main --source-digest "$sha"
}
verify SHA256SUMS
sha256sum -c SHA256SUMS
for file in *.whl *.tar.gz *.zip python.cdx.json; do verify "$file"; done
image=ghcr.io/the-peretz/pr-history-collector
docker buildx imagetools inspect "$image:$version"
digest=$(docker buildx imagetools inspect "$image:$version" | awk '$1 == "Digest:" {print $2}')
verify "oci://$image@$digest"
```

Confirm both Linux architectures are listed. Pin deployments to the verified digest.

### Verify software inventories

Releases from 0.1.2 onward include `python.cdx.json` in the signed checksum list. This CycloneDX 1.5 inventory covers locked Python dependencies with all extras and excludes the development group. Your installer may resolve different versions. Each Linux architecture also has an SPDX inventory signed against the same image index digest. Continue in the verification shell above.

```bash
verify python.cdx.json
gh attestation verify "oci://$image@$digest" --repo "$repo" \
  --signer-workflow "$repo/.github/workflows/release.yml" \
  --source-ref refs/heads/main --source-digest "$sha" \
  --predicate-type https://spdx.dev/Document --format json > inventories.json
jq -r '.[].verificationResult.statement.predicate.name' inventories.json
```

Check for both `linux/amd64` and `linux/arm64` in the names. Stop deployment if either inventory is missing or verification fails.

## Security checks

Every Monday at 05:17 UTC, **Security checks** scans Git history with Gitleaks, audits locked dependencies including development tools on Linux with pip-audit, and resolves the published `latest` tag once to scan both platforms by digest. Run `gh workflow run security.yml --ref main` to repeat these read-only checks.

The run summary lists HIGH and CRITICAL counts per platform and how many findings have a listed fix. Either severity blocks image tagging, even without a fix or on retry. The release files may already be public because the asset job runs independently. Update the affected lock or base image, retest and issue a new version if files were published. For exposed credentials, revoke and rotate them immediately and follow the private reporting process in [SECURITY.md](../SECURITY.md). For scanner or registry outages, rerun the failed checks after recovery.

### Private triage

Use a private terminal at the failed run's commit. Keep scanner reports out of public logs, issues and pull requests. Follow [SECURITY.md](../SECURITY.md) to report findings privately.

- For Trivy, copy the image reference including its digest from the summary. Run `trivy image --image-src remote --platform linux/amd64 --scanners vuln --severity HIGH,CRITICAL IMAGE@sha256:DIGEST` with that reference and repeat for `linux/arm64`.
- For Gitleaks, use a full clone and run `gitleaks git --redact --no-banner .`.
- For pip-audit, set `RUNNER_TEMP` to a private temporary directory and repeat the failed workflow's `uv export` and `uvx` commands on Linux. Keep the requirements file redirection and omit the output suppression and failure handler from the audit command. CI checks runtime dependencies and the scheduled workflow includes development tools.

## Enable PyPI

1. Create the GitHub environment `pypi`, restrict deployments to main and configure any required reviewers.
2. In PyPI Trusted Publishing, register the publisher for `pr-collector` (pending publisher for a new project). Use owner `the-peretz`, repository `PR-History-Collector`, workflow filename `pypi.yml` and environment `pypi`. The workflow uses OIDC without a stored API token.
3. After the signed release succeeds, run the following from the checkout with the version variable set as above.

```bash
gh workflow run pypi.yml --ref main -f version="$version"
```

The workflow verifies the exact wheel and sdist against the release workflow, main ref and tag commit before uploading with PyPI attestations. From the verified downloads directory, compare both published hashes with the release.

```bash
curl -fsS "https://pypi.org/pypi/pr-collector/$version/json" |
  jq -er '.urls[] | "\(.digests.sha256)  \(.filename)"' | sort > pypi-hashes
grep -E '\.(whl|tar\.gz)$' SHA256SUMS | sort | diff - pypi-hashes
```

After the first successful verification, set the GitHub repository Actions variable `PYPI_AUTO_PUBLISH` to `true` to publish after future successful **Signed release** runs. Automatic publication also checks the tag against the triggering run's commit. Remove the variable to return to manual dispatch.

## Retry safely

Use **Re-run failed jobs** on the original run before advancing main or releasing another version. The image job pushes by digest and signs the index before tagging it. On retry it verifies the existing version against the same commit and resumes updating latest without replacing the version. If verification fails, investigate provenance and use a new version. The asset job checks existing hashes and fills missing files only on a draft for the same commit. A different tag commit, mismatched file or incomplete published release requires investigation. Preserve published versions and issue a corrected version if necessary.

If PyPI setup failed before upload, fix the environment or publisher and dispatch `pypi.yml` again for the same version. If any file reached PyPI, check both hashes first. PyPI filenames cannot be reused. For a partial or incorrect publication, publish a corrected version.
