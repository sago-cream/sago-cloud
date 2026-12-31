# Private database backups

Obi stays on its hourly Mac Git job. MiniSago durable JSON/Markdown stays on its
hourly Oracle Git job, with monitor timestamp-only changes suppressed. Database
credentials use a separate recovery path and never enter Git.

## Schedule and destinations

| Data | Oracle snapshot | Off-host copy |
| --- | --- | --- |
| Sago Media authentication SQLite | `sago-cloud-media-backup.timer`, daily 00:00–00:30 UTC (08:00–08:30 Taipei) | Recovery Mac, `~/Library/Application Support/SagoCloud/backups/sago-media/` |
| MiniSago encrypted mail credentials | `sago-cloud-mail-backup.timer`, same daily window | Recovery Mac, `~/Library/Application Support/SagoCloud/backups/minisago-mail/` |

Oracle copies live databases without stopping services. Media uses SQLite
serialization and an integrity check. Mail reads the encrypted `credentials`
table into a new SQLite database; invitations, OAuth flows and browser receipts
are excluded. The mail encryption key and OAuth client secret remain separate in
Bitwarden/Vaultwarden. The backup does not decrypt credentials.

Oracle backups are root-owned, directories mode 700 and files mode 600. Each new
snapshot is published by rename after it is complete. The Mac uses the same
private modes and FileVault protection. Both destinations retain about 30 days;
Mac expiration uses the original snapshot date. Media files are still expendable.

## Install

On Oracle, run from the reviewed infrastructure checkout:

```bash
scripts/install-private-backup-timers
sudo systemctl start sago-cloud-mail-backup.service sago-cloud-media-backup.service
```

The installer refreshes the media backup executable, installs the mail timer and
a root-owned read-only export command. It does not recreate containers or change
the retired bot/CouchDB snapshot policy. Existing media storage provisioning owns
the media timer; verify it is enabled after a successful media deployment.

On the recovery Mac with Python 3, Tailscale, and the existing `sago-cloud` SSH
alias/key, run:

```bash
python3 scripts/private-backups.py pull --force
python3 scripts/private-backups.py install-mac
```

The LaunchAgent `dev.hsichen.sago-cloud-private-backups` checks hourly while the
Mac is awake and logged in, copying once per 24 hours after a successful transfer.
If the last success is in the future, the agent logs a clock warning and still
waits until 24 hours after the recorded time. Verify the Mac clock before using
`pull --force` to request an earlier transfer. Snapshot age checks still apply.
Scheduled failures retry on the next eligible check. A failed forced pull
leaves the previous success time in effect. If another pull holds the lock,
`pull --force` logs a skip and exits successfully. Wait for the active pull
and check its result before retrying.

Publication is atomic per file. An interruption can leave a mix of versions
when the producer reuses names. The success marker describes the last completed
pull and cannot certify that these files still match it. Before publishing changed
files the Mac writes `.publication-incomplete`. It clears this flag only after
recording a successful pull, including a retry with no files left to replace.
While the flag exists, `freshness` exits 1 even if all dates are current.
Retry with `pull --force`
to reconcile the set against the current producer manifest. Abrupt termination
can leave private staging files. Never sweep them by name, age or owner alone.

Network access uses the existing verified SSH
host key and requires noninteractive sudo for the export on Oracle. It briefly
selects the saved `sago-cream.github` Tailscale profile, clears that profile's exit
node, then restores the original profile and connected/disconnected state after
the copy, including on failure. The NTHUSA NAS exit-node setting is preserved.
The agent rechecks the selection before switching profiles, clearing the exit
node, connecting, starting the transfer and restoring the profile and connection.
A change after any check can still race the next command, including during SSH
retries. Avoid switching profiles or running another profile-changing job
during a copy.

Install the Oracle exporter before updating the Mac client. The original full
export remains available. The incremental client supplies local SHA-256 hashes
over SSH. Oracle sends a complete manifest and only new or changed files.
The Mac rechecks every retained file against that manifest before publishing.
A lost or corrupted copy is transferred again on the next successful pull.

The export refuses missing databases or a newest snapshot older than 48 hours.
An empty snapshot in either stream blocks the entire export even if a newer
copy is healthy. Check the producer promptly. Export skips the empty file only
once its UTC filename timestamp is strictly more than 30 days old. This cutoff
does not remove the source file. Mac expiry runs during import after publication.

The Mac verifies the manifest, SHA-256 hashes, SQLite integrity and mail table
allowlist before publishing any transferred files. It never extracts tar paths.
Checks and transfer errors log status only, without database contents or secrets.

## Check health

```bash
ssh sago-cloud systemctl status sago-cloud-media-backup.timer sago-cloud-mail-backup.timer
ssh sago-cloud journalctl -u sago-cloud-mail-backup.service --since yesterday
python3 scripts/private-backups.py freshness
tail -n 20 "$HOME/Library/Logs/SagoCloud/private-backups.log"
launchctl print "gui/$(id -u)/dev.hsichen.sago-cloud-private-backups"
```

Run the freshness command on the recovery Mac. It checks the time recorded in
`last-success.json` and the newest nonempty local snapshot filename for each
stream separately. A transfer can succeed with a snapshot already 48 hours old.
The command exits 1 for missing evidence, dates older than 48 hours, a future
transfer time or a snapshot more than five minutes ahead. Check both producer
timers and logs if either stream stalls. This local check does not validate
database contents or contact Oracle.

Neither this agent nor the hourly Git jobs provide
automated notifications. Restoring a missing Mac agent requires the install step
again; Oracle snapshots continue when the Mac is unavailable.

## Restore

If `freshness` reports incomplete publication, reconcile with `pull --force`
before relying on the set. If Oracle is unavailable, independently verify the
chosen snapshot against trusted recovery evidence. SQLite integrity alone
cannot identify which transfer published it.

Choose a snapshot before the incident, check `PRAGMA integrity_check`, and stop
the affected service. Preserve the current database and its `-wal`/`-shm` siblings
for rollback; move those siblings out of the restored database path while the
service is stopped. Copy the recovered SQLite file with mode 600 and the service
user's ownership, then restart and verify access.

- Media: restore to `/srv/sago-media/.service/media.sqlite`, owner `10001:10001`.
- Mail: restore to the configured `MINISAGO_MAIL_STORE_PATH` inside the bot-core
  state volume (normally `/app/state/mail/access.sqlite`), preserving its original
  service ownership. Restore the matching `MINISAGO_MAIL_ENCRYPTION_KEY` and OAuth
  client configuration from Bitwarden/Vaultwarden. Core recreates the empty
  invitation/session tables on startup. Verify the intended mailbox connection;
  if the grant was revoked, reconnect it instead of reusing the old grant.

Never place these files, the encryption key, or client secrets in the state Git
repository, worker volumes, or application logs.
