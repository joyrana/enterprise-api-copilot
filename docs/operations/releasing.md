# Releasing

1. Merge to `main` and wait for its checks.
2. Tag that commit and push the tag:

   ```bash
   git tag -a v1.2.0 -m "v1.2.0" && git push origin v1.2.0
   ```

The `Release` workflow refuses a tag that is not on `main` or whose checks did not pass. Then it
publishes images (amd64 and arm64), the Helm chart and CLI binaries, and creates the GitHub
release. The version comes from the tag only; nothing in the repository has to be edited.

The first time, make the three image packages and the chart package visible to whoever installs
them (GitHub, Packages, Package settings): new packages are private.

## Install a release

```bash
helm install copilot oci://ghcr.io/joyrana/enterprise-api-copilot/charts/enterprise-api-copilot \
  --version 1.2.0 -f values-prod.yaml
```

## Verify a release

```bash
cosign verify ghcr.io/joyrana/enterprise-api-copilot/agent:1.2.0 \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity-regexp '^https://github.com/joyrana/enterprise-api-copilot/\.github/workflows/release\.yml@refs/tags/v'
gh attestation verify copilot-linux-amd64 --repo joyrana/enterprise-api-copilot
```

## Roll back

`helm rollback copilot`. Database migrations are not undone, so each has to leave the previous
version working; all of them so far do.
