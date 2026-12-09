# Nano Banana 3 — execution ledger

Baseline: a33fa0ebdc8f6dd10e521906fa78ceaedb3785ed (main).
Source: https://api.xn--e1aikcel5c5a.online/models/nano-banana-3 (retrieved 2026-12-09).
Contract: 1k/2k/4k, 14 ratios, 1–4 results, <=14 references / 48 MiB total, JPEG, generations/edits.
Public supplier prices 2.42/2.42/3.02 RUB are not APIX customer prices or account-specific supplier rates.

Reuse: existing image generation/session/catalog, Neironych transport, frozen submission/reconciliation, DB-backed ModelCost, bot and shared site/Mini App.
Risk: existing synchronous transport returns only data[0]; current direct image charge uses one price, feed checkout multiplies count. Do not expose until all entry points quote and charge consistently, disabled quality cannot fall back to another price, and all results survive recovery. No fallback to a different paid model.
Acceptance: exact provider payload; persist one deterministic request before POST; validate input limits; retain all outputs; recover same original request; no duplicate billing; admin pricing and activation; parity in bot/site/miniapp/trends/feed/history/repeat. No paid live test without authorization.
Steps: 1. pure contract tests and adapter; 2. durable transport and persistence; 3. pricing, catalog, bot/site/Mini App/trends; 4. regression/CI/review; 5. protected delivery after checks.
Status: preflight complete, implementation in isolated checkout; no production writes.
Skills consulted: project TDD; Bambale0 engineering TDD; claw frontend QA; wondelai UX review; anthropic webapp-testing.
