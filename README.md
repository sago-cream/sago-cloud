# Sago Cloud

Infrastructure and deployment tooling for a shared Oracle ARM64 host.

MiniSago deploys commit-tagged core, worker and CCXP images through one host job with
health verification and queryable status. T3 coding sessions remain running.
Applications run as independent Docker Compose stacks behind Caddy and a
Cloudflare Tunnel.

## Services

| Stack | Role |
| --- | --- |
| `bot-core` | [MiniSago](https://github.com/sago-cream/mini-sago) Discord bot |
| `ccxp-collector` | [Meeting collector and sync queue](docs/ccxp.md) |
| `minisago-worker` | Always-on chat and media worker |
| `t3` | Persistent owner coding sessions, independent of bot releases |
| `sago-media-api` | [Sago Media](https://github.com/sago-cream/sago-media): Sago Drop uploads, processing, and storage |
| `obi` | CouchDB for Obsidian LiveSync |
| `edge` | Caddy routing and media serving |
| `cloudflared` | Outbound-only public ingress |

## Documentation

- [Architecture](docs/architecture.md) — host layout, stacks, networks, images,
  and worker boundaries
- [Deployment and operations](docs/operations.md) — deployment targets, setup,
  secrets, scheduled jobs, backups, and host access
- [Cloudflare ingress](docs/ingress.md) — Tunnel configuration, caching,
  verification, and proxy trust
- [Media deployment](docs/media.md) — image, storage, routing, secrets, and
  maintenance schedules
- [Migration and rollback](docs/migration.md) — legacy namespace migration,
  host rename, and post-rollback cleanup

The bot mail approval routes (`/mail` and `/mail/*`, including the `/bot` prefix)
use origin-only referrers so same-origin OAuth forms can validate their browser
origin. Edge access logging skips these routes to keep invitation tokens and
OAuth codes out of request logs. The mail pages also prohibit intermediary HTML
transforms so mailbox addresses stay visible without third-party scripts.

T3 coding setup and credential rotation are documented in [T3 operations](docs/t3.md).

### Holodori chapter reminders

Install the [signed schedule receiver](https://github.com/sago-cream/mini-sago/tree/main/scripts/holodori) before deploying the edge route and bot mount. Set `HOLODORI_REMINDER_MENTIONS` in the private bot-core.env file to the channel ID followed by the user IDs, separated by commas. Only the receiver writes the schedule.
