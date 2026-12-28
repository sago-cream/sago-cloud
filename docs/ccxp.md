# Oracle CCXP collector

Mini-Sago publishes the collector image alongside core. Its continuous deployment
job does not replace this separate stack. The Oracle service uses the commit-tagged
release from Mini-Sago PR #235 and the volume layout from its CCXP template.

Before starting core on a new host, provision the private CCXP directory with
`ccxp.env` and start the reviewed collector stack separately so both named volumes
exist. Check that the collector can write the index and consume queue requests.
Core reads the index and writes requests. Only the collector receives the
credentials directory and session volume. Keep both out of Git and bot mounts.

Review image changes separately. Preserve volumes when rolling back. Removing
the integration requires removing the core mounts and path settings together.
