# Container publishing

The publishing workflow builds the root Dockerfile.
See the [deployment README](../README.md#containerized-deployment) for image
configuration and authentication.

## Publish a release

Manually publish a GitHub release whose tag includes the Dockerfile and workflow.
`.github/workflows/ci_build-push-container.yaml` builds a multi-platform image
for Linux AMD64 and ARM64 and pushes it to `ghcr.io/<owner>/<repository>` for
the repository running the workflow.
It uses the built-in `GITHUB_TOKEN` with `packages: write`; no separate registry
secret is required.

Images receive the release tag (for example, `v1.2.3`) and `sha-<short-commit>`.
Stable releases also update `latest`; prereleases do not. Draft releases do not
trigger a build until published.

For both releases and manual builds, the selected commit must be in the default
branch's history. A branch or tag pointing to an unmerged commit fails the
publishing check.

## Build manually

Open **Actions → Build and Push Container → Run workflow** and select a branch.
To build a tag with the GitHub CLI:

```bash
gh workflow run ci_build-push-container.yaml --ref v1.2.3
```

The workflow must exist on the default branch for manual dispatch. The selected
ref must contain the Dockerfile and workflow. Manual runs publish the selected
branch/tag and commit tags without updating `latest`.

## Verify and pull a release

Use Docker with Buildx and an authenticated GitHub CLI. For a package that
requires authentication, sign in to GHCR with `docker login ghcr.io` first.
Replace the example release tag with the version you want. When using a fork's
image, set `repo` to the repository that published it.

```bash
repo=robcerda/monarch-mcp-server
image="ghcr.io/$repo"
tag=v1.2.3

digest=$(docker buildx imagetools inspect "$image:$tag" --format '{{.Manifest.Digest}}') &&
  gh attestation verify "oci://$image@$digest" \
    --repo "$repo" \
    --signer-workflow "$repo/.github/workflows/ci_build-push-container.yaml" &&
  docker pull "$image@$digest"
```

The workflow attests the image index digest. Docker uses that same index to
select the image for your platform.
