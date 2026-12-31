# Sago Media image CD

After publishing a stable Sago Media release, branch from current Sago Cloud
main. Change only the image line in `services/sago-media-api/compose.yaml`.
Use the version and immutable digest from the release's `image.json`. Review
the exact head, wait for deployment-socket, health-watch and regression to pass,
then squash merge as the repository owner. Keep the head to one commit directly
on the merge parent. Rebase and repeat review if main moves before merge.

The host checks public main every 15 minutes. It resolves the latest commit
affecting Compose even if unrelated changes land later. It requires a verified
single-file squash, matching owner merge, identical reviewed tree and parent,
successful GitHub Actions checks by merge time, and the Actions bot's published
asset matching GitHub's checksum, source tag commit and pin. The owner merge
records authorization. Independent review happens before merge and is not
inferred from a GitHub comment. A tag alone does nothing. No SSH receiver,
CI credential, checkout update or execution of fetched code is involved.
An unchanged main uses only git ls-remote. A changed pin needs up to eleven public
REST requests. Missing evidence or rate limiting stops the run.

## One-time installation

Use a clean, reviewed main on the existing Ubuntu host **before** merging the
first pin. Confirm the installed baseline matches the healthy running API,
the exact loop mount and backup timer are healthy, and root can pull GHCR.
Coordinate with MiniSago and manual operators. The existing MiniSago deploy
and cleanup lock must already exist. Keep the timer stopped and the service
idle during installation or upgrades. Never replace the template while a
pin is pending. Check for local changes first.

```bash
set -eu
cd /srv/sago-cloud/operations
test -z "$(git status --porcelain)"
test "$(git rev-parse HEAD)" = "$(git ls-remote origin refs/heads/main | cut -f1)"
dest=/usr/local/libexec/sago-cloud-media-cd
sudo install -d -o root -g root -m 0755 "$dest" "$dest/scripts" "$dest/scripts/lib" \
  "$dest/services" "$dest/services/sago-media-api"
sudo install -o root -g root -m 0755 scripts/deploy-sago-media-api "$dest/scripts/"
for file in scripts/media-cd.py scripts/lib/common.sh services/sago-media-api/compose.yaml; do
  sudo install -o root -g root -m 0644 "$file" "$dest/$file"
done
sudo install -o root -g root -m 0644 systemd/sago-cloud-media-cd.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now sago-cloud-media-cd.timer
```

## Verification and recovery

Check `systemctl status sago-cloud-media-cd.timer` and
`sudo journalctl -u sago-cloud-media-cd.service`. The service uses a clean
environment, the installed Compose template and the existing secrets path.
It serializes with MiniSago and cleanup, checks for a recent nonempty backup,
pulls only the digest, checks the old healthy image and rechecks main.
It only replaces the API, waits for health, compares the local image ID for
the digest with the running container and probes /health. No storage setup,
cleanup or timer changes run during deployment. A change after the last
main check can still race Compose. Keep manual work outside this window.

The root-only directory `/var/lib/sago-cloud-media-cd` contains the last
`verified` record once a pin succeeds and a disposable `seen` cache. A busy
lock or preflight failure retries on a later tick. An `attempt` without a
verified transition freezes all automatic deployments, including after an
interruption. Stop the timer, wait for the service to exit and inspect the
record, mount, latest backup, Docker image IDs, container health and live API.
If the previous image remains healthy, archive the attempt outside this
directory after correcting the fault and resume the timer. If the new image
is independently verified healthy and still approved, atomically rename
`attempt` to `verified` before resuming. Otherwise keep CD stopped and
escalate for reviewed recovery. Never blindly remove state or replace data.
Rollback from a verified deployment uses another reviewed pin to a compatible
published release. Skipped transitions or config drift need operator review.
Manual deployments must first synchronize the operations checkout to avoid
reverting the image. The timer never updates this checkout.
