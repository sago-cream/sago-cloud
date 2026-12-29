# Oracle FX release hook

Mini-Sago PR #316 owns `deploy/release-fx-cli`. Its image workflow builds
the ARM64 FX CLI and calls `scripts/deploy-ci.ts`. The SSH request reaches
`request-minisago-deploy` and the bounded host handler, which checks main,
locks the release, waits for core and worker images and calls `deploy-minisago`.
CD does not update this checkout or install the helper.

## Version sync

Use an independently reviewed Mini-Sago checkout. From the operations root,
with `MINISAGO_ROOT` pointing at that checkout, verify the upstream file before
installing it alongside the deployment script during a maintenance window.
Preserve any differing host copy for reconciliation first.

```bash
(
  set -eu
  source_file="${MINISAGO_ROOT:?}/deploy/release-fx-cli"
  test "$(git hash-object -- "$source_file")" = b6cb47c788e1f8696f80df6aad9ba68609dd272e
  install -m 0755 -- "$source_file" scripts/release-fx-cli
)
```

Keep this host-only executable outside version control. Review upstream
changes and update the blob ID here and the SHA-256 in `deploy-minisago`
together. The deployment account must have access to the private FX environment,
the existing Compose project under `state/minisago-fx-cli/deploy`, its previous
release override and Docker. Preserve the socket directory and receipts.

With a nonempty `minisago-fx.env` and a full SHA tag, a missing or mismatched
helper stops deployment before core changes. The helper pulls the matching
image, checks protocol health and tries the previous override on failure.
If core or worker later fails, check FX separately. There is no cross-stack
rollback. Without the environment or on an untagged deployment the hook skips FX.
