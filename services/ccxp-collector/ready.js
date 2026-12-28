// Executed inside the running collector. Never open the database for writing.
import { stat, access } from "node:fs/promises";
import { constants } from "node:fs";

const started = Date.parse(process.argv[1]);
const now = Date.now();
const file = "/index/meetings.sqlite.status.json";
try {
  await access("/run/secrets/ccxp.env", constants.R_OK);
  await access("/control/requests.sqlite", constants.R_OK | constants.W_OK);
  const modified = (await stat(file)).mtimeMs;
  const status = await Bun.file(file).json();
  const updated = Date.parse(status.updatedAt);
  // A new run inherits prior health and updatedAt until it finishes. An idle
  // collector can legitimately reuse a completed sync until the next poll.
  const ready = now - started >= 4000 && (status.running === true
    ? modified >= started && modified <= now && now - modified < 15 * 60_000
    : status.running === false && status.state === "healthy" &&
      updated <= now && now - updated <= 25 * 3600_000 && Date.parse(status.nextRunAt) > now);
  process.exit(ready ? 0 : 1);
} catch {
  process.exit(1);
}
