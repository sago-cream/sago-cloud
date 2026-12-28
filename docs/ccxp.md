# Oracle CCXP collector

Mini-Sago publishes the collector alongside core and worker. The host waits
for all three images before replacement. After core and worker pass their
checks, the same locked job applies the matching collector SHA. A failed
collector fails the job and attempts to restore its previous local image.
This does not roll back core, worker or database contents.

## Collector only

From the operations checkout, use the full current Mini-Sago main SHA.
For example, while this revision is current, run

```bash
scripts/deploy-ccxp cd9bbb0024162919ac4b703cc01e6645a886cbf0
```

The helper takes the deployment lock, checks upstream main and pulls only
the collector. It leaves job records and other stacks alone. Compose requires
an explicit tag so a manual restart cannot silently select the old Oracle pin.
If the same tag is already running, Compose can keep it. No previous image is
available for rollback on a first install. Check the exit status and logs.

Readiness checks the expected image, credential and queue access, and either
a recent successful sync with a future schedule or a running status rewritten
since container startup within the last 15 minutes. A running sync can inherit
the last outcome. Startup readiness does not guarantee it finishes. Verify
completion separately. Never clear the status file to force a retry.

## Existing storage

Provision the private directory `/srv/sago-cloud/secrets/ccxp` with `ccxp.env`
and the external volumes before deployment. Use the existing Oracle volumes
`sago-cloud-ccxp_ccxp-session`, `minisago-ccxp-index` and `minisago-ccxp-control`.
Only the collector receives credentials and browser state. Core reads the
index and writes queue requests. Never remove volumes during recovery.
