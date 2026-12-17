# Public HappyWan repeat chains — 2026-12-17

Baseline: 5c86b9d11ee925e70ba7ffae52341304ba17f413.
Production read-only reproduction: four public completed derivatives return 404 from load_feed, while their public original source returns a valid recipe. All four have matching stored feed provenance and canonical recipe. Telegram hides the repeat button on this failure; web and Mini App share the same checkout loader.

Decision: a published feed derivative can be repeated at any depth using its own stored server-only recipe. Keep original input URLs and fixed grants out of the projected replacement layout. Validate the existing lineage and current publication rights; withdrawn/opted-out ancestors and malformed or private/canary recipes remain unavailable. No migrations, prices, provider changes, or paid smoke.

- Added regression coverage for repeated derivatives, server-only prompt, fresh replacement media, withdrawal, opt-out and invalid provenance before implementation.
- Removed blanket derivative rejection in shared feed loader. Telegram callback and web/Mini App prepare, quote, admission and dispatch reuse it. Preserve royalty attribution to the immediate source and existing confirmation checks.
- Production baseline reproduced before code change; candidate CI and protected delivery must pass for the exact revision. An in-memory production candidate smoke was blocked by the execution boundary; do not bypass it. Verify via normal CI and deployed runtime after protected merge.
