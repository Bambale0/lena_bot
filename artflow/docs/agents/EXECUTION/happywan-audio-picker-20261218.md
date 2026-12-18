# HappyWan audio reference picker — 2026-12-18

Baseline: `cd4d525f299829b270b1c67d535a493cd2f73d92`. The shared website/Telegram Mini App composer rendered `accept="audio/*"` instead of the extensions accepted by the server, unlike the curated trend pickers. A rendered-component check failed on the baseline: MP3 was not explicitly selectable. Mobile file pickers can interpret the generic hint differently. The authenticated upload/payload already supports audio, and the text bot has native audio, voice and document handlers.

- Use the existing supported audio extensions across the shared composer and the curated/admin pickers. Keep the existing PRO modes, upload routes, account ownership, probing, tariff rules and provider payload.
- Rendered-component check passed after the change; the local frontend build passed. Extended the Playwright happy path with an M4A upload, the visible audio slot, and audio in the simulated final request without changing the quote. Protected CI is required; native picker behavior on a physical iPhone remains to be verified.
- No migrations, config, new production generation or payment. Rollback via ordinary PR revert.
